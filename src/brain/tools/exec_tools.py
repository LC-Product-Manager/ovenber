# -*- coding: utf-8 -*-
"""执行类工具（2026-12-10 缺口补齐）：
run_python   沙箱执行 Python 片段（子进程隔离+超时+stdout/stderr 全量回报）
shell_exec   白名单命令执行（超时+工作目录约束；危险命令两段式确认）
file_search  全盘/限定目录找文件（名字/后缀/大小/新旧过滤）

设计纪律：
- 一切执行都走子进程（subprocess），与大脑进程隔离——片段里写死循环也只烧满一个核心到超时被杀
- run_python 的沙箱白名单放行科学计算/办公常用库；os/system 函数类调用硬拦截第一版先不搞
  细粒度 AST 审计（保持简单），靠路径纪律+超时+产物目录约束兜底
- shell_exec 白名单按"安全只读命令优先"，危险命令（写盘/网络/进程）必须 preview→token→execute
- file_search 用 os.walk + 名字匹配，目录黑名单（Windows/AppData/系统缓存）避免盘死
"""
from __future__ import annotations

import json
import os
import subprocess
import time

from src.brain import db
from src.brain.tools.registry import register
from src.common.paths import PROJECT_ROOT

SANDBOX_DIR = PROJECT_ROOT / ".temp" / "sandbox"       # run_python 工作目录（产物落这）


# ============================================================
# run_python：沙箱执行 Python 片段
# ============================================================

def _py_exe() -> str:
    return os.path.join(str(PROJECT_ROOT), ".venv", "Scripts", "python.exe")


def _tool_run_python(code: str = "", timeout: float = 30.0) -> dict:
    """子进程跑 python -c，工作目录固定沙箱；stdout/stderr/退出码全量回报。"""
    code = (code or "").strip()
    if not code:
        return {"ok": False, "error": "code 不能为空"}
    if len(code) > 60000:
        return {"ok": False, "error": "代码太长（>60k 字符），拆小任务"}
    timeout = max(3.0, min(float(timeout or 30.0), 120.0))     # 3~120s
    SANDBOX_DIR.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    try:
        p = subprocess.run(
            [_py_exe(), "-X", "utf8", "-c", code],
            cwd=str(SANDBOX_DIR),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False, "error": (
                f"执行超 {timeout:g} 秒被终止（死循环或太慢）。"
                "换思路：减少计算量、加打印分段验证、或把活拆小。"),
        }
    cost = time.time() - t0
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    body = [f"退出码 {p.returncode} · 耗时 {cost:.1f}s"]
    if out:
        body.append(f"【stdout】\n{out[:3800]}")
    if err:
        body.append(f"【stderr】\n{err[:1500]}")
    if not out and not err:
        body.append("（无输出——代码里加 print 才能看到结果）")
    db.log_event("run_python", {"rc": p.returncode, "cost": round(cost, 1),
                                "out_len": len(out), "err_len": len(err)})
    ok = p.returncode == 0
    return {"ok": ok, "result": "\n".join(body),
            "error": None if ok else f"运行报错（退出码 {p.returncode}），stderr 见 result"}


register(
    "run_python", "在沙箱里执行 Python 代码片段并拿回 stdout/stderr（算数、验证逻辑、处理数据、读文件小工具都靠它）。"
    "工作目录固定 .temp/sandbox/（产物写这里）；每次改动后重跑验证，别凭感觉说对",
    {"code": "Python 代码（utf-8，可多行）", "timeout": "秒，默认30，上限120"},
    _tool_run_python, timeout=150.0,   # 外层兜底（内层已限）
)


# ============================================================
# shell_exec：白名单命令执行（两段式）
# ============================================================

# 只读/低危命令白名单（执行免确认）
_SHELL_SAFE = {
    "dir", "type", "where", "whoami", "hostname", "ipconfig", "systeminfo",
    "tasklist", "ping", "tracert", "nslookup", "netstat", "getmac", "ver",
    "tree", "findstr", "fc", "more", "attrib", "chdir", "cd", "echo", "set",
    "python", "python3", "pip", "pip3", "git", "node", "npm",
}
# 危险命令（写盘/装/删/进程/网络改配置）：必须 preview→确认→execute
_SHELL_DANGER = {
    "del", "erase", "rd", "rmdir", "move", "ren", "copy", "xcopy", "robocopy",
    "mklink", "format", "shutdown", "logoff", "taskkill", "kill", "stop",
    "netsh", "reg", "regedit", "sc", "powercfg", "bcdedit", "schtasks",
    "curl", "wget", "touch", "md",
}
_DENIED = {
    "format": "格式化磁盘绝不容许",
    "regedit": "注册表编辑器窗口类交互命令不可用",
    "shutdown": "关机/重启请走系统自己的入口，我不代执行",
}

_pend_shell: dict = {}      # token -> {"cmd": str, "ts": float}


def _run_ps(cmd: str, cwd: str, timeout: float) -> dict:
    """命令执行 + 进程树强杀超时控制。
    实测坑（2026-12-10，血泪二连）：
    ① subprocess.run(timeout=) 在 powershell→ping 孙进程场景管道死锁；
    ② PowerShell 5.1 在管道重定向下遇某些「-参数 数字」组合（如 ping -w 1000）
       本体秒崩（rc=-1 零输出），与 flags/text 模式无关。
    → 底层用 cmd /c（稳定、快、原生命令语境）；bytes 管道 + 手动解码。"""
def _run_ps(cmd: str, cwd: str, timeout: float) -> dict:
    """命令执行 + 进程树强杀超时控制（底层 cmd /c）。
    实测坑（2026-12-10，血泪三连）：
    ① subprocess.run(timeout=) 在 powershell→ping 孙进程场景管道死锁；
    ② PowerShell 5.1 管道重定向下遇「-参数 数字」组合（如 ping -w 1000）本体秒崩；
    ③ cmd /c + 整串带内嵌引号（tasklist /FI "xx yy"）会被 list2cmdline 转义剥坏。
    → 纯命令（无管道重定向）shlex 拆 argv 让 subprocess 自加引号；含 shell 元字符整串传；
      bytes 管道 + 手动解码；taskkill /T 杀树。"""
    t0 = time.time()
    # 整条命令行字符串直传（Popen(str) 不做 list2cmdline 转义——实测引号/反斜杠/
    # 中文路径/管道全兼容；曾试 Popen(["cmd","/c",cmd]) 被 \" 转义剥坏、shlex 被吃杠）
    p = subprocess.Popen(
        f"cmd /c {cmd}",
        cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    try:
        out_b, err_b = p.communicate(timeout=timeout)
        rc = p.returncode

        def _dec(b) -> str:
            if not b:
                return ""
            try:
                return b.decode("utf-8")
            except UnicodeDecodeError:
                return b.decode("gb18030", "replace")

        return {"ok": rc == 0, "rc": rc, "out": _dec(out_b), "err": _dec(err_b),
                "cost": time.time() - t0}
    except subprocess.TimeoutExpired:
        # 杀整棵进程树（/T：cmd + 它拉起的 ping 等孙进程）
        try:
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"],
                           capture_output=True, timeout=10)
        except Exception:
            pass
        try:
            p.kill()
        except Exception:
            pass
        return {"ok": False, "error": (
            f"命令超 {timeout:g} 秒已被强制终止（含子进程）。"
            "换思路：命令本身的超时参数调小、任务拆小、或这个命令不适合同步等待。")}


def _tool_shell_exec(cmd: str = "", cwd: str = "", timeout: float = 30.0,
                     phase: str = "run", token: str = "") -> dict:
    cmd = (cmd or "").strip()
    ph = (phase or "run").strip().lower()
    if ph == "status":
        if not _pend_shell:
            return {"ok": True, "result": "没有等待确认的命令"}
        toks = [f"{k[:8]}… → {v['cmd'][:60]}" for k, v in _pend_shell.items()]
        return {"ok": True, "result": "待确认命令：" + "；".join(toks[-3:])}

    if not cmd:
        return {"ok": False, "error": "cmd 不能为空"}
    timeout = max(3.0, min(float(timeout or 30.0), 300.0))       # 3~300s
    # 工作目录约束：空=项目根；允许项目内相对路径；禁止出项目的绝对路径
    if cwd:
        cp = (PROJECT_ROOT / cwd).resolve() if not os.path.isabs(cwd) else Path_safe(cwd)
        if not str(cp).startswith(str(PROJECT_ROOT)):
            return {"ok": False, "error": "cwd 必须在项目目录内（相对路径写，如 src/brain）"}
    else:
        cp = PROJECT_ROOT

    prog = cmd.split()[0].lower()
    if prog.endswith(".exe"):
        prog = prog[:-4]
    if prog in _DENIED:
        return {"ok": False, "error": f"不执行：{prog}——{_DENIED[prog]}"}
    danger = prog in _SHELL_DANGER or prog not in _SHELL_SAFE

    if danger:
        import hashlib
        import secrets as _sec

        if ph == "run":
            # 两段式第一步：预览+发令牌
            tok = "sh-" + _sec.token_hex(6)
            _pend_shell[tok] = {"cmd": cmd, "ts": time.time()}
            if len(_pend_shell) > 10:
                oldest = min(_pend_shell, key=lambda k: _pend_shell[k]["ts"])
                _pend_shell.pop(oldest)
            return {"ok": True, "result": (
                f"「{prog}」属于危险/未白名单命令，需用户确认。预览：{cmd[:120]}\n"
                f"确认令牌：{tok}。用户明确同意后 phase=execute + token 重发；"
                f"用户拒绝就放弃并告知。令牌 3 分钟内有效。")}
        if ph == "execute":
            rec = _pend_shell.get(token or "")
            if not rec or rec["cmd"] != cmd:
                return {"ok": False, "error": "令牌无效或命令与预览不一致（重新 preview）"}
            if time.time() - rec["ts"] > 180:
                _pend_shell.pop(token, None)
                return {"ok": False, "error": "令牌已过期（>3分钟），重新 preview"}
            _pend_shell.pop(token, None)
            # fallthrough 执行
        else:
            return {"ok": False, "error": "phase 取值 run|execute|status"}

    # 执行（进程树超时控制：Popen + taskkill /T，防 powershell→ping 孙进程管道死锁）
    r = _run_ps(cmd, str(cp), timeout)
    if not r.get("ok") and "rc" not in r:
        # 超时路径
        db.log_event("shell_timeout", {"prog": prog, "timeout": timeout, "args": cmd[:80]})
        return r
    out = (r.get("out") or "").strip()
    err = (r.get("err") or "").strip()
    body = [f"退出码 {r['rc']} · 耗时 {r['cost']:.1f}s · cwd={cp}"]
    if out:
        body.append(f"【stdout】\n{out[:3800]}")
    if err:
        body.append(f"【stderr】\n{err[:1000]}")
    if not out and not err:
        body.append("（无输出）")
    db.log_event("shell_exec", {"prog": prog, "rc": r["rc"], "cost": round(r["cost"], 1),
                                "danger": danger})
    ok = r["rc"] == 0
    return {"ok": ok, "result": "\n".join(body),
            "error": None if ok else f"命令失败（退出码 {r['rc']}），详情见 result"}


def Path_safe(p: str):
    from pathlib import Path

    return Path(p).resolve()


register(
    "shell_exec", "执行白名单 shell 命令（跑构建/装依赖/启停本地服务/看进程网络）。"
    "安全命令（dir/tasklist/ipconfig/ping/git/python 等）直接跑；危险命令（del/move/taskkill/curl等）"
    "自动两段式：先 preview 拿令牌给用户确认，同意后 phase=execute + token 执行。工作目录限项目内",
    {"cmd": "命令行", "cwd": "工作目录（相对项目根，可空）", "timeout": "秒，默认30上限300",
     "phase": "run|execute|status（危险命令确认流程用）", "token": "execute 时的确认令牌"},
    _tool_shell_exec, timeout=320.0,
)


# ============================================================
# file_search：全盘/限定目录找文件
# ============================================================

_SKIP_DIRS = {
    "windows", "program files", "program files (x86)", "programdata",
    "appdata", "$recycle.bin", "system volume information", "recovery",
    "node_modules", "__pycache__", ".git", ".venv", "site-packages",
    ".cache", "tmp", "temp", "dist-packages",
}


def _tool_file_search(pattern: str = "", root: str = "", ext: str = "",
                      limit: int = 30, newer_than_days: float = 0) -> dict:
    """按文件名模糊找文件（大小写不敏感）。root 空=全盘常用根；ext 后缀过滤；limit 结果上限。"""
    import re as _re

    pat = (pattern or "").strip()
    if not pat:
        return {"ok": False, "error": "pattern（文件名关键词）必填"}
    limit = max(1, min(int(limit or 30), 100))
    ext_l = (ext or "").strip().lstrip(".").lower()

    # 根目录：显式根 > 用户目录+桌面+下载+文档+项目根+常用盘根
    roots = []
    if root:
        rp = os.path.expanduser(root) if root.startswith("~") else (
            str(PROJECT_ROOT / root) if not os.path.isabs(root) else root)
        if not os.path.isdir(rp):
            return {"ok": False, "error": f"目录不存在：{rp}"}
        roots = [rp]
        SKIP = set()          # 显式指定目录时不跳（用户就是要钻这里）
    else:
        home = os.path.expanduser("~")
        roots = [str(PROJECT_ROOT)]
        for sub in ("Desktop", "Downloads", "Documents", "Pictures", "Music", "Videos"):
            p = os.path.join(home, sub)
            if os.path.isdir(p):
                roots.append(p)
        SKIP = _SKIP_DIRS
    rx = _re.compile(_re.escape(pat.lower()))
    # newer_than_days>0 才启用时间过滤（否则 0=不过滤——曾经写错成 cutoff=now 把全部文件滤掉）
    n_days = max(0.0, float(newer_than_days or 0))
    cutoff = time.time() - n_days * 86400 if n_days > 0 else 0
    hits, scanned, t0 = [], 0, time.time()
    try:
        for r0 in roots:
            for dirpath, dirnames, filenames in os.walk(r0):
                # 剪枝：黑名单目录不进
                dirnames[:] = [d for d in dirnames if d.lower() not in SKIP]
                scanned += len(filenames)
                for fn in filenames:
                    if ext_l and not fn.lower().endswith("." + ext_l):
                        continue
                    if not rx.search(fn.lower()):
                        continue
                    fp = os.path.join(dirpath, fn)
                    try:
                        st = os.stat(fp)
                        if cutoff and st.st_mtime < cutoff:
                            continue
                        size = st.st_size
                    except Exception:
                        size = -1
                    hits.append((fp, size, st.st_mtime if size >= 0 else 0))
                    if len(hits) >= limit:
                        raise StopIteration
    except StopIteration:
        pass
    if time.time() - t0 > 25:
        # 超时还没搜完：给已有结果+如实说明
        pass
    if not hits:
        return {"ok": True, "result": (
            f"没找到含「{pat}」的文件（扫了 {scanned} 个名字，根={roots[0] if len(roots)==1 else '常用目录集'}）。"
            "试更短的关键词、换 root 目录、或去掉 ext 过滤。")}
    lines = []
    for fp, size, mt in sorted(hits, key=lambda x: -x[2]):
        sz = f"{size/1048576:.1f}MB" if size >= 1048576 else f"{size/1024:.0f}KB"
        ts = time.strftime("%m-%d", time.localtime(mt)) if mt else "?"
        lines.append(f"· {fp}（{sz}，{ts}）")
    db.log_event("file_search", {"pat": pat[:40], "n": len(hits), "scanned": scanned})
    return {"ok": True, "result": f"找到 {len(hits)} 个（共扫 {scanned} 个名字）：\n" + "\n".join(lines)}


register(
    "file_search", "找本机文件：按文件名关键词模糊搜索（比如找个报告文档/找首歌在哪/找安装包）。"
    "默认搜常用目录（桌面/下载/文档/图片/项目），可 root 指定目录；ext 按后缀过滤（如 pdf/mp3）",
    {"pattern": "文件名关键词（必填，大小写不敏感）", "root": "搜索根目录（绝对路径或相对项目根，空=常用目录集）",
     "ext": "后缀过滤如 pdf mp3（可空）", "limit": "结果上限默认30", "newer_than_days": "只看最近N天的（可空=不限）"},
    _tool_file_search, timeout=60.0,
)


# ============================================================
# browser：Playwright 自动化（截图/点击/填表/读DOM/回读文本）
# ============================================================

_bw_lock = __import__("threading").Lock()
_bw_state: dict = {"pw": None, "browser": None, "ctx": None, "page": None}


def _bw_page():
    """取当前页（复用单例：playwright → browser → context → page）"""
    from playwright.sync_api import sync_playwright

    if not _bw_state["pw"]:
        _bw_state["pw"] = sync_playwright().start()
        _bw_state["browser"] = _bw_state["pw"].chromium.launch(headless=True)
        _bw_state["ctx"] = _bw_state["browser"].new_context()
        _bw_state["page"] = _bw_state["ctx"].new_page()
    elif _bw_state["page"].is_closed():
        _bw_state["page"] = _bw_state["ctx"].new_page()
    return _bw_state["page"]


def _bw_close() -> None:
    global _bw_state
    for k in ("page", "ctx", "browser", "pw"):
        try:
            v = _bw_state.get(k)
            if v:
                v.close()
        except Exception:
            pass
    _bw_state = {"pw": None, "browser": None, "ctx": None, "page": None}


def _tool_browser(action: str = "", url: str = "", selector: str = "",
                  text: str = "", wait_ms: int = 2500, max_chars: int = 1500) -> dict:
    """浏览器自动化：open导航 / shot截图 / click点击 / fill填表 / text读正文 / dom读节点 / title看页题 / close关闭"""
    action = (action or "").strip().lower()
    if action == "close":
        with _bw_lock:
            _bw_close()
        return {"ok": True, "result": "浏览器已关闭（会话资源已释放）"}
    if not action:
        return {"ok": False, "error": (
            "action 取值：open打开网址|shot整页截图|click点(selector)|fill填输入框|"
            "text读正文|dom读节点文本|title看标题|close关闭。常用组合：open→shot 看页面长相")}

    SNAP = PROJECT_ROOT / ".temp" / "browser"
    try:
        with _bw_lock:
            page = _bw_page()
            if action in ("open", "goto"):
                if not url:
                    return {"ok": False, "error": "url 必填"}
                u = url if url.startswith(("http://", "https://")) else "https://" + url
                page.goto(u, wait_until="domcontentloaded", timeout=int(wait_ms * 6))
                page.wait_for_timeout(int(wait_ms))
                ttl = page.title()
                db.log_event("browser", {"act": "open", "url": u[:100], "title": ttl[:60]})
                return {"ok": True, "result": f"已打开「{ttl}」（{u}）。接着可 shot 截图看页面、text 读正文、click 点击。"}
            if action == "title":
                return {"ok": True, "result": f"当前页面标题：「{page.title()}」；URL：{page.url}"}
            if action in ("shot", "screenshot"):
                SNAP.mkdir(parents=True, exist_ok=True)
                fp = SNAP / f"shot_{int(time.time() * 1000) % 10_000_000_0}.png"
                page.screenshot(path=str(fp), full_page=True)
                return {"ok": True, "result": f"整页截图已存：{fp}（控制台-目录区可看；或让我描述页面元素）"}
            if action == "text":
                txt = page.inner_text("body")[: int(max_chars)]
                return {"ok": True, "result": f"页面正文（{len(txt)}字符，截取）：{txt}"}
            if action == "dom":
                if not selector:
                    return {"ok": False, "error": "selector 必填（CSS 选择器，如 #kw、.title、a[href*=xxx]）"}
                try:
                    txt = page.inner_text(selector)[: int(max_chars)]
                    return {"ok": True, "result": f"「{selector}」文本：{txt}"}
                except Exception as e:
                    return {"ok": False, "error": f"选择器没命中或读取失败: {e}"}
            if action == "click":
                if not selector:
                    return {"ok": False, "error": "selector 必填"}
                page.click(selector, timeout=int(wait_ms * 4))
                page.wait_for_timeout(int(wait_ms))
                return {"ok": True, "result": f"已点击「{selector}」，当前页面「{page.title()}」"}
            if action == "fill":
                if not (selector and text):
                    return {"ok": False, "error": "selector 和 text 都必填"}
                page.fill(selector, text)
                return {"ok": True, "result": f"已把「{text[:40]}」填进 {selector}。接着可 click 提交按钮或 shot 看效果。"}
            return {"ok": False, "error": "action 取值：open|shot|click|fill|text|dom|title|close"}
    except Exception as e:
        return {"ok": False, "error": (
            f"浏览器操作失败: {type(e).__name__}: {str(e)[:160]}。"
            "常见原因：网址打不开（网络/被墙）、页面加载慢（wait_ms 加大）、"
            "选择器不命中（先 shot 或 dom 看结构）。")}


register(
    "browser", "浏览器自动化（验证网页真的能打开、弹窗真的出现了）：open 打开网址、shot 整页截图、"
    "click 点击元素、fill 往输入框填内容、text 读页面正文、dom 按选择器读节点、title 看标题、close 关闭释放。"
    "改完前端代码用它实测，别靠猜",
    {"action": "open|shot|click|fill|text|dom|title|close", "url": "网址（open 用）",
     "selector": "CSS 选择器（click/fill/dom 用，如 #kw .btn a[title=xx]）",
     "text": "填写内容（fill 用）", "wait_ms": "操作后等待毫秒，默认2500", "max_chars": "正文返回长度默认1500"},
    _tool_browser, timeout=120.0,
)
