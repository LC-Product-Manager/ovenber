"""工具注册表与执行器（Step 4）。"""
from __future__ import annotations

import json
import re
import threading
import time

from src.brain import db

_lock = threading.Lock()
_registry: dict[str, dict] = {}          # name -> {desc, args, func, dangerous}
_last_confirms: dict[str, dict] = {}      # tool -> {token, expires, digest}
_pending: dict[int, dict] = {}            # 代确认操作（前端展示用）

# 兼容占位（__init__ 导出的 TOOLS 名称）
TOOLS = _registry


def register(name: str, desc: str, args: dict, func, dangerous: bool = False) -> None:
    _registry[name] = {"desc": desc, "args": args, "func": func, "dangerous": dangerous}


def tool_specs() -> list[dict]:
    return [
        {"tool": n, "desc": t["desc"], "args": t["args"], "dangerous": t["dangerous"]}
        for n, t in _registry.items()
    ]


ALIAS = {
    "check_weather": "weather", "查天气": "weather", "天气": "weather",
    "play": "play_music", "音乐": "play_music", "播放音乐": "play_music",
    "story": "tell_story", "讲故事": "tell_story",
    "see": "find_person", "看看谁在": "find_person", "who_is_here": "find_person",
    "organize": "organize_desktop", "整理": "organize_desktop",
    "clean": "clean_disk", "清理": "clean_disk", "cleanup": "clean_disk",
    "undo": "undo_organize",
    "code": "code_edit", "modify_code": "code_edit", "self_edit": "code_edit",
    "self_modify": "code_edit", "modify_self": "code_edit", "edit_code": "code_edit",
    "查历史": "guard_history", "陌生人历史": "guard_history",
    "看镜头": "check_stranger", "现在有谁": "check_stranger",
}


def call_tool(name: str, args: dict) -> dict:
    n0 = name
    name = ALIAS.get(name.strip(), name.strip())
    t = _registry.get(name)
    if not t:
        return {"ok": False, "error": f"未知工具 {name}"}
    try:
        res = t["func"](**(args or {}))
        ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
        out = res if isinstance(res, dict) else {"ok": True, "result": str(res)}
        _audit(name, args, out, ok)
        return {**out, "_ok": ok}
    except TypeError as e:
        out = {"ok": False, "error": f"参数不匹配: {e}"}
        _audit(name, args, out, False)
        return {**out, "_ok": False}
    except Exception as e:
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        _audit(name, args, out, False)
        return {**out, "_ok": False}


def _audit(name: str, args: dict, out: dict, ok: bool) -> None:
    db.log_event("tool_call", {
        "tool": name, "args": _short(args),
        "ok": ok, "summary": _short(out.get("result") or out.get("error") or ""),
    })


def _short(x, n=160):
    try:
        s = json.dumps(x, ensure_ascii=False) if not isinstance(x, str) else x
    except Exception:
        s = str(x)
    return s[:n]


# ---------- 消息中的 [[TOOL]] 块提取 ----------

def extract_blocks(text: str) -> tuple[list[dict], str]:
    """从 LLM 回复中抽取工具调用块。返回 (calls, cleaned_text)。
    用 JSONDecoder.raw_decode 平衡解析：ops 嵌套花括号（Python 代码）也能整段吃下。"""
    dec = json.JSONDecoder()
    calls: list[dict] = []
    parts: list[str] = []
    idx, OPEN, CLOSE = 0, "[[TOOL]]", "[[/TOOL]]"
    while True:
        s = text.find(OPEN, idx)
        if s < 0:
            parts.append(text[idx:])
            break
        parts.append(text[idx:s])
        e = text.find(CLOSE, s)
        inner = text[s + len(OPEN):] if e < 0 else text[s + len(OPEN):e]
        j = inner.find("{")
        if j >= 0:
            try:
                obj, _ = dec.raw_decode(inner[j:])
                if isinstance(obj, dict):
                    calls.append({"tool": str(obj.get("tool", "")), "args": obj.get("args") or {}})
            except Exception:
                pass
        idx = len(text) if e < 0 else e + len(CLOSE)
    cleaned = "".join(parts).strip()
    return calls, cleaned


__all__ = [
    "register", "tool_specs", "call_tool", "extract_blocks",
    "issue_token", "spend_token", "tool_manifest", "pending", "TOOLS",
    "execute",
]


# ---------- 危险操作的两段式令牌 ----------

def issue_token(tool: str, arg_digest: str, ttl=180) -> str:
    import secrets

    tok = "cx-" + secrets.token_hex(8)
    with _lock:
        _last_confirms[tool] = {"token": tok, "digest": arg_digest, "expires": time.time() + ttl}
    _pending[int(time.time() * 1000) % 100000] = {
        "tool": tool, "digest": arg_digest, "token": tok, "ts": time.time(),
    }
    db.log_event("tool_confirm_issued", {"tool": tool, "digest": arg_digest, "ttl": ttl})
    return tok


def spend_token(tool: str, arg_digest: str, token: str) -> tuple[bool, str]:
    with _lock:
        c = _last_confirms.get(tool)
        if not c:
            return False, "需要先执行 dry-run 预览（phase=preview）获得确认令牌"
        if time.time() > c["expires"]:
            _last_confirms.pop(tool, None)
            return False, "确认令牌已过期，请重新预览"
        if c["digest"] != arg_digest:
            return False, "预览与执行参数不一致，请重新预览"
        if token != c["token"]:
            return False, "确认令牌不匹配"
        _last_confirms.pop(tool, None)   # 一次性
    return True, "ok"


def tool_manifest() -> list[dict]:
    return [
        {"tool": n, "desc": t["desc"], "dangerous": t["dangerous"]}
        for n, t in _registry.items()
    ]


def pending() -> list[dict]:
    now = time.time()
    return [v for v in _pending.values() if now - v["ts"] < 300]


def execute(name: str, args: dict) -> dict:
    return call_tool(name, args)
