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


def register(name: str, desc: str, args: dict, func, dangerous: bool = False, timeout: float = 45.0) -> None:
    """timeout：工具执行硬超时（秒）。默认 45s；重活（下载/搜索）自行声明更长。"""
    _registry[name] = {"desc": desc, "args": args, "func": func, "dangerous": dangerous,
                       "timeout": float(timeout)}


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


def _run_with_timeout(func, kwargs: dict, timeout: float):
    """守护线程跑工具 + 超时返回（线程 daemon=True：挂死不拖累进程退出）。
    返回 (done, payload)：done=False=超时；payload=结果或异常。"""
    import threading

    box: dict = {"done": False}

    def _work():
        try:
            box["res"] = func(**kwargs)
        except Exception as e:
            box["exc"] = e
        finally:
            box["done"] = True

    th = threading.Thread(target=_work, daemon=True)
    th.start()
    th.join(timeout)
    if not box.get("done"):
        return False, None       # 超时（线程已弃，自然消亡）
    if "exc" in box:
        raise box["exc"]
    return True, box.get("res")


# 决不超时限制的工具（自身已带限流/重试语义，长任务自管理；目前为空集，预留）
_NO_TIMEOUT: set[str] = set()


# ---------- T5 资源仲裁锁（2026-12-10 第三晚）----------
# 多智能体并行（T6' team fan-out）后，对话通道与后台 worker 可能同时调工具：
# 同资源并发会互踩（双路 web_search 连坐风控、双 browser 抢会话、双 code_edit 互覆）。
# 代码级兜底：同资源串行、跨资源并行——不靠 LLM 自觉。
# 只锁“会互踩”的；本地 db/记忆类工具不锁（sqlite 自带锁）。
_RESOURCE_OF: dict[str, str] = {
    # net：联网查询/下载（串行防风控；你的例子：查歌手资料+查政府工作报告按先后跑）
    "web_search": "net", "fetch_url": "net", "extract_links": "net",
    "download_file": "net", "netease_music": "net", "weather": "net",
    # browser：单会话单例
    "browser": "browser",
    # editor：代码写入独占（叠加已有 git 快照还原点）
    "code_edit": "editor",
    # fs：文件搬运/清理独占（危险工具，叠加两段式令牌）
    "organize_desktop": "fs", "clean_disk": "fs",
    # player：本地播放独占（在线播走 netease_music 已归 net；切换语义另有 seq=900 顶掉兼容）
    "play_music": "player",
}
_res_locks: dict[str, threading.Lock] = {}
_res_locks_guard = threading.Lock()


def _res_lock(name: str):
    """取工具对应的资源锁（懒创建）；无资源声明返回 None。"""
    res = _RESOURCE_OF.get(name)
    if not res:
        return None
    with _res_locks_guard:
        lk = _res_locks.get(res)
        if lk is None:
            lk = threading.Lock()
            _res_locks[res] = lk
        return lk


# ---------- DSML 原生语法兼容（2026-12-10 真机捕获 deepseek 系输出）----------
# 模型偶发弃用 [[TOOL]] 约定改吐自家 function-calling DSL：
#   <｜｜DSML｜｜ calls> <｜｜DSML｜｜ invoke name="工具名">
#   <｜｜DSML｜｜ parameter name="args" string="false">{"…": …}</｜｜DSML｜｜ parameter>
#   </｜｜DSML｜｜ invoke> </｜｜DSML｜｜ calls>
# 严格通道吃不到 → 该轮工具全部静默丢失（实测：歌下好了没人播）。此处统一转成内部调用。
_DSML_BLOCK = re.compile(r"<｜｜DSML｜｜\s*calls>(.*?)</｜｜DSML｜｜\s*calls>", re.S)
_DSML_INVOKE = re.compile(r"<｜｜DSML｜｜\s*invoke\s+name=\"([^\"]+)\"(.*?)</｜｜DSML｜｜\s*invoke>", re.S)
_DSML_PARAM = re.compile(r"<｜｜DSML｜｜\s*parameter\s+name=\"([^\"]+)\"[^>]*>(.*?)</｜｜DSML｜｜\s*parameter>", re.S)


def _parse_dsml(text: str) -> tuple[str, list[dict]]:
    """DSML → (清理后正文, 调用列表)。args 体按 JSON 解析；解析失败保持空参交 call_tool 校验。"""
    calls: list[dict] = []

    def _invoke(m) -> str:
        tool = m.group(1).strip()
        args: dict = {}
        for pm in _DSML_PARAM.finditer(m.group(2)):
            if pm.group(1) == "args":
                try:
                    v = json.loads(pm.group(2).strip())
                    if isinstance(v, dict):
                        args = v
                except Exception:
                    args = {}
        if tool:
            calls.append({"tool": tool, "args": args})
        return ""

    def _block(m) -> str:
        _DSML_INVOKE.sub(_invoke, m.group(1))
        return ""

    cleaned = _DSML_BLOCK.sub(_block, text)
    cleaned = _DSML_INVOKE.sub(_invoke, cleaned)   # 无外层 calls 包裹的孤立 invoke
    return cleaned.strip(), calls


def call_tool(name: str, args: dict) -> dict:
    n0 = name
    name = ALIAS.get(name.strip(), name.strip())
    t = _registry.get(name)
    if not t:
        return {"ok": False, "error": f"未知工具 {name}"}
    tmo = t.get("timeout", 45.0)
    if name in _NO_TIMEOUT:
        tmo = None
    # T5：同资源工具串行（排队等待计入本调用自己的超时，外层 _run_with_timeout 兑底）
    _lk = _res_lock(name)
    if _lk is not None:
        _lk.acquire()
    try:
        if tmo:
            # 2026-12-09 失败链路①：执行动作必须带超时（挂死工具不再拖死整轮对话/进程）
            done, res = _run_with_timeout(t["func"], args or {}, tmo)
            if not done:
                out = {"ok": False, "error": (
                    f"工具 {name} 执行超 {tmo:g} 秒未返回，已放弃（本次不计重试额度）。"
                    "这个工具刚才挂死了，换策略：换一个等价工具、或把任务拆小、或如实告知用户此路不通。")}
                _audit(name, args, out, False)
                db.log_event("tool_timeout", {"tool": name, "timeout": tmo,
                                              "args": _short(args, 80)})
                return {**out, "_ok": False}
        else:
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
    finally:
        if _lk is not None:
            _lk.release()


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
    用 JSONDecoder.raw_decode 平衡解析：ops 嵌套花括号（Python 代码）也能整段吃下。
    2026-12-09 模糊修复：模型偶发把 [[TOOL]] 开标记 glitch 成乱码符（实测 ⚞），
    严格解析落空但正文含 {"tool": JSON → 直接解析执行（false positive 由 call_tool 校验兜底）。"""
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

    # ---- 通道2：DSML 原生语法兼容（2026-12-10 真机捕获）----
    # deepseek 系模型偶发弃用 [[TOOL]] 约定，输出自家 function-calling 语法：
    #   <｜｜DSML｜｜ calls>
    #   <｜｜DSML｜｜ invoke name="play_music">
    #   <｜｜DSML｜｜ parameter name="args" string="false">{"query": ...}</｜｜DSML｜｜ parameter>
    #   </｜｜DSML｜｜ invoke>
    #   </｜｜DSML｜｜ calls>
    # 不支持则该轮工具全部丢失（实测：歌下载成功却无人播放）。此处转成统一调用。
    if not calls and "DSML" in cleaned:
        cleaned2, dsml_calls = _parse_dsml(cleaned)
        if dsml_calls:
            calls, cleaned = dsml_calls, cleaned2

    if not calls and '"tool"' in cleaned:
        # 修复通道：从剩余文本里逐个解析 {"tool": ..., "args": {...}} JSON 对象
        # 门槛：必须同时含 tool+args 键（散文里裸谈 {"tool": x} 不误触发；严格通道不受影响）
        body = cleaned
        out_text = []
        pos = 0
        while True:
            j = body.find("{", pos)
            if j < 0:
                out_text.append(body[pos:])
                break
            try:
                obj, end = dec.raw_decode(body[j:])
            except Exception:
                out_text.append(body[pos:j + 1])
                pos = j + 1
                continue
            if (isinstance(obj, dict) and obj.get("tool") and "args" in obj
                    and isinstance(obj.get("args"), dict)):
                calls.append({"tool": str(obj["tool"]), "args": obj.get("args") or {}})
                # 前缀若无字词（纯符号/空白，如 glitch 残留 ⊚）一并丢弃，正常叙述保留
                lead = body[pos:j]
                if lead.strip() and not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in lead):
                    lead = ""
                out_text.append(lead)
                pos = end
            else:
                out_text.append(body[pos:j + 1])
                pos = j + 1
        cleaned = "".join(out_text).strip()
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
