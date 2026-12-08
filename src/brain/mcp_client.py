"""MCP 客户端管理器（Phase 1 · Step 8）：把 MCP 服务器的工具桥接进小桌工具表。

设计：
    · 配置：config/mcp.json（个人配置，不进 git）——与主流 mcpServers 格式兼容
      {"mcpServers": {"名字": {"enabled": true, "command": "...", "args": [...], "env": {...}}}}
    · 传输：仅 stdio（JSON-RPC 逐行读写，覆盖 npx/uvx/命令行启动的绝大多数服务器）
    · 桥接：每个远端工具注册为 mcp_<服务器>_<工具名>，LLM 用 [[TOOL]] 协议直接调
    · 稳健：进程死亡下次调用自动重启；调用串行锁；25s 超时；异常如实返回不装死

协议：MCP 2024-11-05（initialize → notifications/initialized → tools/list / tools/call）。
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

from src.brain import db
from src.common.paths import PROJECT_ROOT

CONFIG_PATH = PROJECT_ROOT / "config" / "mcp.json"
_RPC_TIMEOUT = 25.0
_lock = threading.Lock()


class _Server:
    """一个 stdio MCP 服务器进程 + 其工具清单。"""

    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg or {}
        self.proc: subprocess.Popen | None = None
        self.tools: list[dict] = []
        self.error = ""
        self.connected_at = 0.0
        self._q: "queue.Queue[bytes | None]" = queue.Queue()
        self._reader: threading.Thread | None = None

    # ---------- 进程 ----------

    def _ensure_proc(self) -> subprocess.Popen:
        if self.proc and self.proc.poll() is None:
            return self.proc
        cmd = str(self.cfg.get("command") or "").strip()
        if not cmd:
            raise RuntimeError("配置里没有 command")
        exe = shutil.which(cmd) or cmd          # npx/uvx 等靠 PATH
        env = {**os.environ, **{str(k): str(v) for k, v in (self.cfg.get("env") or {}).items()}}
        args = [str(a) for a in (self.cfg.get("args") or [])]
        self.proc = subprocess.Popen(
            [exe, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=env, cwd=str(PROJECT_ROOT),
        )
        self._q = queue.Queue()          # 新进程新队列

        def _pump():
            try:
                for raw in self.proc.stdout:      # 逐行泵入队列；流尽时放入哨兵
                    self._q.put(raw)
            except Exception:
                pass
            finally:
                self._q.put(None)

        self._reader = threading.Thread(target=_pump, daemon=True)
        self._reader.start()
        self.connected_at = time.time()
        return self.proc

    def _rpc(self, payload: dict) -> dict:
        """写一行 → 读到匹配 id 的响应（跳过服务端主动推送）。"""
        p = self._ensure_proc()
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        p.stdin.write(line)
        p.stdin.flush()
        deadline = time.time() + _RPC_TIMEOUT
        want = payload.get("id")
        while time.time() < deadline:
            try:
                raw = self._q.get(timeout=min(0.5, deadline - time.time()))
            except queue.Empty:
                if p.poll() is not None and self._q.empty():
                    raise RuntimeError("MCP 服务器进程已退出")
                continue
            if raw is None:                      # 流尽 = 进程退出
                raise RuntimeError("MCP 服务器进程已退出（流关闭）")
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") == want and ("result" in msg or "error" in msg):
                return msg
            # 其它（notification / 服务器主动请求）忽略
        raise TimeoutError("MCP 响应超时")

    # ---------- 生命周期 ----------

    def connect(self) -> list[dict]:
        self.error = ""
        try:
            with _lock:
                r = self._rpc({
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "xiaozhuo-agent", "version": "0.1"},
                    },
                })
                if "error" in r:
                    raise RuntimeError(f"握手失败: {r['error']}")
                # initialized 通知（无 id，无需等回包）
                p = self._ensure_proc()
                p.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8"))
                p.stdin.flush()
                r2 = self._rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                tools = (r2.get("result") or {}).get("tools") or []
                self.tools = tools
                return tools
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"[:160]
            self.tools = []
            raise

    def call(self, tool: str, arguments: dict) -> dict:
        with _lock:
            r = self._rpc({"jsonrpc": "2.0", "id": int(time.time() * 1000) % 10 ** 9,
                           "method": "tools/call", "params": {"name": tool, "arguments": arguments or {}}})
        if "error" in r:
            return {"ok": False, "error": f"MCP 错误: {json.dumps(r['error'], ensure_ascii=False)[:200]}"}
        result = r.get("result") or {}
        if result.get("isError"):
            texts = "".join(c.get("text", "") for c in (result.get("content") or []) if c.get("type") == "text")
            return {"ok": False, "error": f"MCP 工具报错: {texts[:200]}"}
        # content 抽平：文本拼接，非文本以占位符标注
        out = []
        for c in result.get("content") or []:
            if c.get("type") == "text":
                out.append(c.get("text", ""))
            elif c.get("type") == "image":
                out.append(f"（MCP 返回了一张图，{len(c.get('data') or '') // 1024}KB，小桌暂不看图）")
            else:
                out.append(f"（{c.get('type')} 类型结果）")
        return {"ok": True, "result": "\n".join(out)[:4000] or "（空结果）"}

    def stop(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None


# ---------- 管理器 ----------

_servers: dict[str, _Server] = {}


def _load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text("utf-8-sig"))   # utf-8-sig：容错吃掉可能存在的 BOM
    except FileNotFoundError:
        return {"mcpServers": {}}
    except Exception:
        return {"mcpServers": {}}


def _save_config(cfg: dict) -> None:
    """写回 config/mcp.json（无 BOM；PowerShell 直读也能 json.loads）。"""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")


def _connect_one(name: str) -> dict:
    """连接单个服务器并注册其工具（startup / 添加 / 启用时共用）。"""
    from src.brain.tools.registry import register

    cfg = _load_config().get("mcpServers") or {}
    c = cfg.get(name)
    if not isinstance(c, dict) or not c.get("enabled"):
        return {"ok": False, "error": f"服务器 {name} 未启用或配置缺失"}
    if name in _servers and _servers[name].proc and _servers[name].proc.poll() is None:
        s = _servers[name]
    else:
        s = _Server(name, c)
        _servers[name] = s
    try:
        tools = s.connect()
    except Exception as e:
        db.log_event("mcp_connect_failed", {"server": name, "e": str(e)[:120]})
        return {"ok": False, "error": str(e)[:160], "tools": 0}
    for t in tools:
        tname = f"mcp_{name}_{t.get('name', 'tool')}"
        desc = (t.get("description") or f"MCP 服务器 {name} 的工具")[:200]
        schema = (t.get("inputSchema") or {}).get("properties") or {}
        args_hint = {k: str(v.get("description") or v.get("type", "参数")) for k, v in schema.items()}
        register(tname, desc, args_hint, _make_caller(name, t.get("name", "")), dangerous=False)
    db.log_event("mcp_connected", {"server": name, "tools": len(tools)})
    return {"ok": True, "tools": len(tools)}


def add_server(name: str, command: str, args, env) -> dict:
    """表单/对话添加一个 MCP 服务器：写配置 → 立即连接注册。"""
    import re as _re

    n = _re.sub(r"[^\w\u4e00-\u9fff-]+", "-", (name or "").strip()).strip("-")[:40]
    cmd = (command or "").strip()
    if not n:
        return {"ok": False, "error": "服务器名不能为空"}
    if not cmd:
        return {"ok": False, "error": "command 不能为空（如 npx / uvx / python 的启动命令）"}
    cfg = _load_config()
    servers = cfg.setdefault("mcpServers", {})
    if n in servers:
        return {"ok": False, "error": f"已存在同名服务器 {n}（要改先删掉旧的）"}
    servers[n] = {
        "enabled": True,
        "command": cmd,
        "args": [str(a).strip() for a in (args or []) if str(a).strip()],
        "env": {str(k): str(v) for k, v in (env or {}).items()},
    }
    _save_config(cfg)
    db.log_event("mcp_added", {"server": n, "command": cmd[:60]})
    r = _connect_one(n)
    if r.get("ok"):
        return {"ok": True, "result": f"MCP 服务器「{n}」已添加并连接成功，桥接 {r['tools']} 个工具（工具名 mcp_{n}_<工具>）。"}
    return {"ok": True, "result": (
        f"MCP 服务器「{n}」配置已保存，但连接没成：{r.get('error', '')}。"
        f"常见原因：命令不在 PATH / 需要下载依赖（npx/uvx 首跑慢）/ 参数写错。配置已留底，修好后去管理页重启它。")}


def remove_server(name: str) -> dict:
    n = (name or "").strip()
    cfg = _load_config()
    servers = cfg.get("mcpServers") or {}
    if n not in servers:
        return {"ok": False, "error": f"没有服务器 {n}"}
    s = _servers.get(n)
    if s:
        s.stop()
        _servers.pop(n, None)
    servers.pop(n)
    cfg["mcpServers"] = servers
    _save_config(cfg)
    db.log_event("mcp_removed", {"server": n})
    return {"ok": True, "result": f"MCP 服务器「{n}」已删除（已连接的话也停了）。"}


def set_server_enabled(name: str, enabled: bool) -> dict:
    n = (name or "").strip()
    cfg = _load_config()
    servers = cfg.get("mcpServers") or {}
    if n not in servers:
        return {"ok": False, "error": f"没有服务器 {n}"}
    servers[n]["enabled"] = bool(enabled)
    cfg["mcpServers"] = servers
    _save_config(cfg)
    db.log_event("mcp_toggled", {"server": n, "enabled": bool(enabled)})
    if not enabled:
        s = _servers.get(n)
        if s:
            s.stop()
            _servers.pop(n, None)
        return {"ok": True, "result": f"MCP 服务器「{n}」已停用（工具调用会如实报未加载）"}
    r = _connect_one(n)
    if r.get("ok"):
        return {"ok": True, "result": f"MCP 服务器「{n}」已启用并连接成功，桥接 {r['tools']} 个工具"}
    return {"ok": True, "result": f"MCP 服务器「{n}」已启用但连接失败：{r.get('error', '')}（可稍后重试）"}


def startup() -> dict:
    """扫描配置，把 enabled 的服务器连上并桥接注册。返回状态摘要。"""
    from src.brain.tools.registry import register

    cfg = _load_config().get("mcpServers") or {}
    summary = {}
    for name, c in cfg.items():
        if not isinstance(c, dict) or not c.get("enabled"):
            continue
        s = _Server(name, c)
        _servers[name] = s
        try:
            tools = s.connect()
        except Exception as e:
            db.log_event("mcp_connect_failed", {"server": name, "e": str(e)[:120]})
            summary[name] = {"ok": False, "error": str(e)[:120], "tools": 0}
            continue
        for t in tools:
            tname = f"mcp_{name}_{t.get('name', 'tool')}"
            desc = (t.get("description") or f"MCP 服务器 {name} 的工具")[:200]
            schema = (t.get("inputSchema") or {}).get("properties") or {}
            args_hint = {k: str(v.get("description") or v.get("type", "参数")) for k, v in schema.items()}
            register(tname, desc, args_hint, _make_caller(name, t.get("name", "")), dangerous=False)
        db.log_event("mcp_connected", {"server": name, "tools": len(tools)})
        summary[name] = {"ok": True, "tools": len(tools)}
    return summary


def _make_caller(server: str, remote_tool: str):
    def _call(**kwargs) -> dict:
        s = _servers.get(server)
        if not s:
            return {"ok": False, "error": f"MCP 服务器 {server} 未加载（去管理页外部能力页看状态）"}
        try:
            return s.call(remote_tool, kwargs)
        except Exception as e:
            s.error = f"{type(e).__name__}: {e}"[:160]
            return {"ok": False, "error": f"MCP 调用失败：{s.error}（已记录，可稍后再试）"}
    return _call


def state() -> dict:
    cfg = _load_config().get("mcpServers") or {}
    servers = {}
    for name, c in cfg.items():
        s = _servers.get(name)
        alive = bool(s and s.proc and s.proc.poll() is None)
        servers[name] = {
            "enabled": bool(c.get("enabled")),
            "command": f"{c.get('command', '')} {' '.join(str(x) for x in (c.get('args') or [])[:3])}".strip()[:80],
            "alive": alive,
            "tools": [{"name": t.get("name"), "desc": (t.get("description") or "")[:60]} for t in (s.tools if s else [])],
            "error": (s.error if s else "") or "",
        }
    return {"servers": servers}


def shutdown() -> None:
    for s in _servers.values():
        s.stop()
    _servers.clear()
