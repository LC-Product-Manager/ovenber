# -*- coding: utf-8 -*-
"""git_ops 工具：小桌的版本保险丝（Phase 1 · Step 9）。

动作：
    snapshot   全量快照（git add -A + commit；.gitignore 挡隐私目录）
    log        最近提交史
    diff       工作区改动概览（status --porcelain + diff --stat）
    rollback   回退到某次快照——两段式（preview 拿令牌 → 确认 → execute）；
               执行时先自动 snapshot 当前状态（保底），回退本身永远可逆
    push       同步云端（跑 push_to_cloud.ps1，需用户明确要求才调）

安全：
    · rollback 只吃本地已有 commit 短哈希（来自 log），参数化传递不走 shell
    · add -A 依赖 .gitignore 保护 data/（生物特征/审计）不入库
    · 令牌机制与 organize/clean 同源（registry.issue_token/spend_token）
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

from src.brain import db
from src.common.paths import PROJECT_ROOT
from src.brain.tools.registry import issue_token, register, spend_token

_GIT = PROJECT_ROOT / ".tools" / "git" / "cmd" / "git.exe"
_TIMEOUT = 60
_PUSH_TIMEOUT = 180


def _git_exe() -> str:
    if _GIT.exists():
        return str(_GIT)
    import shutil

    return shutil.which("git") or "git"


def _run(args: list[str], timeout: int = _TIMEOUT) -> dict:
    """git 子命令：参数化列表执行（不 shell），UTF-8 解码，返回 (ok, stdout)。"""
    try:
        p = subprocess.run(
            [_git_exe(), *args], cwd=str(PROJECT_ROOT),
            capture_output=True, timeout=timeout,
        )
        out = (p.stdout or b"").decode("utf-8", "replace").strip()
        err = (p.stderr or b"").decode("utf-8", "replace").strip()
        ok = p.returncode == 0
        return {"ok": ok, "out": out or err, "err": err}
    except Exception as e:
        return {"ok": False, "out": "", "err": f"{type(e).__name__}: {e}"[:160]}


def _is_repo() -> bool:
    r = _run(["rev-parse", "--is-inside-work-tree"])
    return r["ok"] and r["out"].strip() == "true"


# ---------- 动作实现 ----------

def _snapshot(msg: str = "") -> dict:
    if not _is_repo():
        return {"ok": False, "error": "项目不是 git 仓库"}
    msg = (msg or "").strip() or f"snapshot {time.strftime('%m-%d %H:%M')}"
    if len(msg) > 200:
        msg = msg[:200]
    a = _run(["add", "-A"])
    if not a["ok"]:
        return {"ok": False, "error": f"git add 失败: {a['err'][:120]}"}
    c = _run(["commit", "-m", msg, "--allow-empty"])
    if not c["ok"]:
        # 无改动时 commit 可能因钩子等失败；用 allow-empty 一般不会——把 stderr 给出
        return {"ok": False, "error": f"git commit 失败: {c['err'][:120] or c['out'][:120]}"}
    h = _run(["log", "-1", "--format=%h %s"])
    db.log_event("git_snapshot", {"msg": msg[:80]})
    return {"ok": True, "result": f"快照完成：{h['out'].strip()}"}


def _log(n: int = 10) -> dict:
    r = _run(["log", f"-{max(1, min(int(n or 10), 30))}", "--format=%h|%ad|%s", "--date=format:%m-%d %H:%M"])
    if not r["ok"]:
        return {"ok": False, "error": f"读取历史失败: {r['err'][:120]}"}
    lines = [ln for ln in r["out"].split("\n") if ln.strip()]
    if not lines:
        return {"ok": True, "result": "还没有任何提交"}
    out = ["最近提交（旧→新，hash 可用于回退）："]
    for ln in lines:
        h, d, s = (ln.split("|", 2) + ["", "", ""])[:3]
        out.append(f"· {h}  {d}  {s[:60]}")
    return {"ok": True, "result": "\n".join(out)}


def _diff() -> dict:
    if not _is_repo():
        return {"ok": False, "error": "项目不是 git 仓库"}
    st = _run(["status", "--porcelain"])
    if not st["ok"]:
        return {"ok": False, "error": "git status 失败"}
    rows = [ln for ln in st["out"].split("\n") if ln.strip()]
    if not rows:
        last = _run(["log", "-1", "--format=%h %s"])
        return {"ok": True, "result": "工作区干净，没有未提交改动。最新提交：" + last["out"].strip()}
    stat = _run(["diff", "--stat", "HEAD"])
    changed = sum(1 for r in rows if not r.startswith("??"))
    new = sum(1 for r in rows if r.startswith("??"))
    out = [f"未提交改动：修改 {changed} 个、新增 {new} 个 ——"]
    for r in rows[:15]:
        out.append(f"· {r.strip()[:90]}")
    if stat["out"]:
        tail = stat["out"].split("\n")[-1] if stat["out"].split("\n") else ""
        out.append(f"（{tail.strip()}）")
    out.append("说一声「拍个快照」我就能把这些改动存成一个保护点。")
    return {"ok": True, "result": "\n".join(out)}


def _rollback_preview(target: str = "") -> dict:
    if not target:
        return {"ok": False, "error": "要回退到哪个快照？先让我用 git log 报一下历史，你挑一个 hash"}
    r = _run(["log", "--format=%h|%ad|%s", "--date=format:%m-%d %H:%M", "-1", target])
    if not r["ok"]:
        return {"ok": False, "error": f"没有「{target}」这个快照（hash 要来自 git log）"}
    # 统计回退将跨越多少提交、涉及多少文件（target 之后 → HEAD）
    cnt = _run(["rev-list", "--count", f"{target}..HEAD"])
    between = _run(["diff", "--stat", target, "HEAD"])
    n_files = between["out"].split("\n")[-1] if between["out"] else ""
    digest = f"rollback:{target}"
    tok = issue_token("git_ops_rollback", digest, ttl=600)
    detail = (
        f"回退预览：目标快照 {target}（{r['out'].split('|', 1)[1] if '|' in r['out'] else ''}），"
        f"将撤销其后 {cnt['out'].strip() or '0'} 个提交；当前未保存改动也会被覆盖。"
        f"{n_files}\n执行前我会先给当前状态自动拍一张保底快照，所以这次回退随时可以再退回来。"
        f"确认令牌：{tok} —— 你明确说「确认回退」我才执行。"
    )
    return {"ok": True, "token": tok, "target": target, "result": detail}


def _rollback_execute(target: str = "", token: str = "") -> dict:
    ok, msg = spend_token("git_ops_rollback", f"rollback:{target}", token or "")
    if not ok:
        return {"ok": False, "error": msg}
    # 0) 保底快照：把当前（可能是坏的）状态存住，并用 tag 钉死（防 reset 后脱离分支历史）
    s = _snapshot(f"auto: 回退到 {target} 前的保底快照")
    backup_hint = ""
    if s.get("ok"):
        import re as _re

        m = _re.search(r"\b[0-9a-f]{7,10}\b", str(s.get("result", "")))
        if m:
            tag = f"backup-{time.strftime('%m%d%H%M%S')}"
            _run(["tag", tag, m.group(0)])
            backup_hint = f"反悔用 hash：{m.group(0)}（已打 tag {tag}，随时可回退到这里）"
            db.log_event("git_rollback_backup", {"tag": tag, "hash": m.group(0)})
    else:
        backup_hint = f"⚠ 保底快照没拍成（{s.get('error', '')[:80]}），本次回退没有反悔抓手，请确认"
    # 1) reset --hard 到目标
    r = _run(["reset", "--hard", target])
    if not r["ok"]:
        return {"ok": False, "error": f"回退失败: {r['err'][:140]}（{backup_hint}）"}
    after = _run(["log", "-1", "--format=%h %s"])
    db.log_event("git_rollback", {"target": target, "backup_ok": s.get("ok") is True})
    return {"ok": True, "result": (
        f"已回退到 {after['out'].strip()}。{backup_hint}。"
        f"提醒：服务内存里可能还是旧代码，彻底生效需重启服务，要不要现在重启你说了算。"
    )}


def _push() -> dict:
    """同步云端：跑 push_to_cloud.ps1（它自带令牌读取/网络重试/报错处理）。"""
    script = PROJECT_ROOT / "push_to_cloud.ps1"
    if not script.exists():
        return {"ok": False, "error": "push_to_cloud.ps1 不见了"}
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            cwd=str(PROJECT_ROOT), capture_output=True, timeout=_PUSH_TIMEOUT,
        )
        out = (p.stdout or b"").decode("utf-8", "replace")
        err = (p.stderr or b"").decode("utf-8", "replace")
        ok = p.returncode == 0
        tail = "\n".join((out or err).strip().split("\n")[-4:])
        db.log_event("git_push", {"ok": ok})
        if ok:
            return {"ok": True, "result": "已同步到云端 ✓\n" + tail}
        return {"ok": False, "error": "推送失败（常见原因：GitHub 网络波动，稍后再试即可）\n" + tail}
    except Exception as e:
        return {"ok": False, "error": f"推送异常: {type(e).__name__}: {e}"[:160]}


# ---------- 工具入口 ----------

def _tool_git_ops(action: str = "diff", message: str = "", target: str = "", token: str = "", n: int = 10) -> dict:
    a = (action or "diff").strip().lower()
    if a in ("snapshot", "commit", "快照"):
        return _snapshot(message)
    if a in ("log", "history"):
        return _log(n)
    if a in ("diff", "status"):
        return _diff()
    if a == "rollback_preview":
        return _rollback_preview(target)
    if a == "rollback":
        return _rollback_execute(target, token)
    if a == "push":
        return _push()
    return {"ok": False, "error": "action 取值 snapshot|log|diff|rollback_preview|rollback|push"}


register(
    "git_ops", "git 版本保险丝。拍快照（改代码前后保护现场）/看提交历史/看未提交改动/回退到某快照（两段式：rollback_preview 拿令牌→用户确认→rollback 执行，执行前自动保底快照）/同步云端。用户说「拍个快照/存档」「最近改了什么」「回退到刚才那个版本」「推送云端」时用",
    {"action": "snapshot|log|diff|rollback_preview|rollback|push",
     "message": "快照说明（可空）", "target": "回退目标 hash（来自 log）",
     "token": "回退确认令牌", "n": "历史条数，默认10"},
    _tool_git_ops, dangerous=True,
)
