"""自我修改工作台（Phase 1 · Step 7）。

流程（全部需要用户参与）：
    授权（管理页开关）
    → preview（改动清单+预览令牌）→ 用户确认
    → execute（备份→写盘，停在"等重启"状态，发重启令牌）
    → 用户同意重启 → restart（调度重启脚本）→ 健康检查失败自动回滚
    → 新进程 startup_check 收尾 → 下一轮对话主动汇报结果

铁律：
    · 默认拒绝；授权开关关闭时 preview/execute/restart 全部拒绝
    · 白名单只允许 src/brain/、src/sensor/、src/web/index.html、README.md
    · 禁改命脉：src/common/**、*.ps1、config/、data/、models/、.venv/、.git/
    · 锚点替换要求 find 逐字唯一命中（含缩进）；或全新建文件；禁止盲写整文件
    · .py 全量 compile 校验，任何一环失败 → 整任务失败并恢复原状
    · 重启必须用户明确同意；写盘后默认停在 waiting_restart，不自动重启
    · 每文件先备份（data/code_guard/backup/<task>/）；外置 CLI 可回滚

CLI：python -m src.brain.code_task --rollback <task_id>
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

from src.brain import db
from src.common.paths import PROJECT_ROOT

DB_KEY = "code_programming"
_MAX_TASKS = 12
_MAX_OPS = 8
_MAX_FILE_BYTES = 300 * 1024
_MAX_SNIPPET = 16 * 1024
_RESTART_DELAY_SEC = 12

ALLOW = ("src/brain/", "src/sensor/", "src/web/index.html", "README.md")
DENY_DIRS = ("src/common/", "data/", "config/", "models/", ".venv/", ".git/")
DENY_EXACT_HINT = {
    "src/common/": "common 是协议/加密/路径命脉，不允许自我修改",
    ".ps1": "启动链脚本不允许修改（改坏将无法自愈）",
    "data/": "data/ 含生物特征与审计，属于隐私红线",
}

_TOKENS: dict[str, dict] = {}   # task_id -> {"preview": t, "restart": t}；内存态，跨重启自然失效

_STATUS_CN = {
    "waiting_confirm": "待确认", "executing": "执行中",
    "waiting_restart": "已写盘·等重启", "paused_restart": "已写盘·暂不重启",
    "restarting": "重启中", "completed": "已生效", "failed": "失败已回滚",
    "rolled_back": "已回滚", "rejected": "已作废",
}


# ---------- 存取 ----------

def _load() -> dict:
    g = db.get_setting(DB_KEY)
    if not isinstance(g, dict):
        g = {}
    g.setdefault("authorized", False)
    g.setdefault("tasks", [])
    return g


def _save(g: dict) -> None:
    db.set_setting(DB_KEY, g)


def _get_task(id_: str) -> dict | None:
    for t in _load()["tasks"]:
        if t["id"] == id_:
            return t
    return None


def _put_task(task: dict) -> None:
    g = _load()
    ts = g["tasks"]
    for i, t in enumerate(ts):
        if t["id"] == task["id"]:
            ts[i] = task
            break
    else:
        ts.append(task)
    del ts[:-_MAX_TASKS]
    _save(g)


def _step(task: dict, text: str) -> None:
    task.setdefault("steps", []).append(f"{time.strftime('%H:%M:%S')} | {text}")
    db.log_event("code_task_step", {"id": task["id"], "s": text[:120]})


# ---------- 路径与内容校验 ----------

def _norm(p: str) -> str:
    return (p or "").strip().replace("\\", "/").lstrip("./")


def check_path(path: str) -> tuple[Path | None, str | None]:
    """返回 (abs, None) 或 (None, 拒绝原因)。黑名单优先于白名单。"""
    rel = _norm(path)
    if not rel:
        return None, "路径为空"
    if rel[0] == "/" or (len(rel) > 1 and rel[1] == ":"):
        return None, "不允许绝对路径"
    if ".." in rel:
        return None, "不允许 .. 逃逸"
    low = rel.lower()
    if low.endswith(".ps1"):
        return None, DENY_EXACT_HINT[".ps1"]
    for d in DENY_DIRS:
        if low == d[:-1] or low.startswith(d):
            return None, DENY_EXACT_HINT.get(d, f"{d} 在禁改清单")
    ok = any(
        (low == a.lower()) if not a.endswith("/") else low.startswith(a.lower())
        for a in ALLOW
    )
    if not ok:
        return None, "不在修改白名单（src/brain、src/sensor、src/web/index.html、README.md）"
    abs_p = (PROJECT_ROOT / rel).resolve()
    try:
        abs_p.relative_to(PROJECT_ROOT.resolve())
    except ValueError:
        return None, "路径越界"
    return abs_p, None


def _validate_new(abs_p: Path, new_text: str) -> str | None:
    if abs_p.suffix == ".py":
        try:
            compile(new_text, str(abs_p), "exec")
        except SyntaxError as e:
            return f"语法错误: 第{e.lineno}行 {e.msg}"
        except Exception as e:
            return f"编译检查失败: {type(e).__name__}"
    if abs_p.suffix == ".html" and "</html>" not in new_text.lower():
        return "HTML 不完整（缺少 </html>）"
    if len(new_text.encode("utf-8", "ignore")) > _MAX_FILE_BYTES:
        return "文件超过 300KB 上限"
    return None


# ---------- 1) 预览 ----------

def preview(summary: str, ops: list) -> dict:
    g = _load()
    if not g.get("authorized"):
        return {"ok": False, "error": "代码修改授权未开启。请在管理窗口「编程」页打开「允许修改代码」；开启后我才能给出预览。"}
    if not isinstance(ops, list) or not ops:
        return {"ok": False, "error": "需要非空 ops 列表"}
    if len(ops) > _MAX_OPS:
        return {"ok": False, "error": f"单次任务最多 {_MAX_OPS} 处改动，请拆分"}

    # 旧预览作废（保持单一活跃确认）
    for t in g["tasks"]:
        if t.get("status") == "waiting_confirm":
            t["status"] = "rejected"
            t["result"] = "被更新的预览取代"
            _put_task(t)

    task_id = f"ct-{int(time.time())}-{hashlib.md5(json.dumps(ops, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:6]}"
    task = {
        "id": task_id, "ts": time.time(), "summary": (summary or "")[:200],
        "status": "waiting_confirm", "steps": [], "ops": [], "backups": [],
        "result": "", "backup_dir": f"data/code_guard/backup/{task_id}",
    }
    problems: list[str] = []
    prepared: list[dict] = []
    seen: set[str] = set()

    for op in ops:
        if not isinstance(op, dict):
            problems.append("操作不是对象")
            continue
        rel = _norm(str(op.get("file") or ""))
        mode = str(op.get("mode") or "").lower()
        if not mode:
            mode = "create" if op.get("find") in (None, "", False) else "replace"
        find = str(op.get("find") or "") if mode == "replace" else ""
        new_ = str(op.get("new") or op.get("replace") or "")
        note = str(op.get("note") or "")[:120]
        replace_all = bool(op.get("replace_all")) if mode == "replace" else False

        abs_p, err = check_path(rel)
        if err:
            problems.append(f"{rel}: {err}")
            continue
        if rel.lower() in seen:
            problems.append(f"{rel}: 同一任务里一个文件只允许一次改动")
            continue
        seen.add(rel.lower())

        if mode == "create":
            if abs_p.exists():
                problems.append(f"{rel}: 已存在（create 仅用于新文件）")
                continue
            old = ""           # create：old 为空，new_ 即整文件内容
            new_text = new_
            if not new_.strip():
                problems.append(f"{rel}: create 需要完整新文件内容")
                continue
        elif mode == "replace":
            if not abs_p.exists():
                problems.append(f"{rel}: 文件不存在")
                continue
            try:
                old = abs_p.read_text("utf-8")
            except Exception as e:
                problems.append(f"{rel}: 读取失败 {type(e).__name__}")
                continue
            if not find:
                problems.append(f"{rel}: replace 需要 find 锚点")
                continue
            n_hit = old.count(find)
            if n_hit == 0:
                problems.append(f"{rel}: find 锚点未命中（必须与现文件逐字一致，含缩进空行）")
                continue
            if n_hit > 1 and not replace_all:
                problems.append(f"{rel}: find 命中 {n_hit} 处不唯一（加长锚点，或 replace_all=true）")
                continue
            new_text = old.replace(find, new_) if replace_all else old.replace(find, new_, 1)
        else:
            problems.append(f"{rel}: mode 仅支持 replace|create")
            continue

        if not replace_all and len(new_.encode("utf-8", "ignore")) > _MAX_SNIPPET:
            problems.append(f"{rel}: new 片段超过 16KB（过大的改动请拆任务）")
            continue
        v = _validate_new(abs_p, new_text if mode == "create" else new_text)
        # 注意：create 的 new_text == new_（整文件）；replace 时为拼接结果
        if v:
            problems.append(f"{rel}: {v}")
            continue

        prepared.append({
            "file": rel, "mode": mode, "find": find, "new": new_,
            "replace_all": replace_all, "note": note,
            "old_bytes": len(old.encode("utf-8", "ignore")),
            "new_bytes": len(new_text.encode("utf-8", "ignore")),
            "full_new": new_text if mode == "replace" else "",   # replace 存完整拼接结果，execute 直接写
        })

    if problems:
        task["status"] = "rejected"
        task["result"] = "预览校验未通过"
        task["problems"] = problems[:12]
        task["steps"].append(f"{time.strftime('%H:%M:%S')} | 预览校验未通过（{len(problems)} 项问题）")
        _put_task(task)
        db.log_event("code_task_rejected", {"id": task_id, "problems": len(problems)})
        return {"ok": False, "error": "；".join(problems[:6]),
                "hint": "锚点必须与当前文件逐字一致（含缩进/空行）。拿不准就先用 code_status 或界面查看文件原文。"}

    token = "tok-" + hashlib.sha256(f"{task_id}:p:{time.time()}".encode()).hexdigest()[:16]
    _TOKENS[task_id] = {"preview": token}
    task["ops"] = [{k: p[k] for k in ("file", "mode", "find", "new", "replace_all", "note", "old_bytes", "new_bytes", "full_new")} for p in prepared]
    _step(task, f"预览通过（{len(prepared)} 处改动），等待用户确认")
    _put_task(task)
    db.log_event("code_task_preview", {"id": task_id, "ops": len(prepared), "summary": task["summary"][:80]})

    lines = [f"修改预览完成（任务 {task_id}，{len(prepared)} 处）。确认令牌：{token}"]
    for p in prepared:
        tag = "新建" if p["mode"] == "create" else "替换"
        grew = f"（{p['old_bytes']}→{p['new_bytes']} 字节）" if p["old_bytes"] else ""
        lines.append(f"· {p['file']} {tag}{grew}{'：' + p['note'] if p['note'] else ''}")
    lines.append("全部改动已通过语法校验。把这份清单讲给用户听，明确问是否执行。")
    lines.append("用户答应后，下一轮用 phase=execute + 上述确认令牌；用户不答应就不执行，也不要重复 preview。")
    return {"ok": True, "token": token, "task_id": task_id, "result": "\n".join(lines)}


# ---------- 2) 执行（写盘，停在等重启） ----------

def execute(token: str) -> dict:
    g = _load()
    if not g.get("authorized"):
        return {"ok": False, "error": "授权已关闭，执行中止"}
    task = next((t for t in g["tasks"] if t.get("status") == "waiting_confirm"), None)
    if not task:
        return {"ok": False, "error": "没有待确认的修改任务（先 preview）"}
    tok_pair = _TOKENS.get(task["id"]) or {}
    if tok_pair.get("preview") != (token or ""):
        return {"ok": False, "error": "预览令牌不匹配或已失效（请重新预览）"}
    if "preview" in tok_pair:
        tok_pair.pop("preview")

    import shutil

    _step(task, "用户已确认，备份并写盘")
    task["status"] = "executing"
    _put_task(task)
    bdir = PROJECT_ROOT / task["backup_dir"]
    try:
        # git 全局保底快照（失败不阻断，但记录——任务级备份照常兜底）
        try:
            from src.brain.tools.git_ops import _snapshot

            gs = _snapshot(f"self-edit 保护点：{task['summary'][:60]}（任务 {task['id']}）")
            _step(task, ("git 保护点已拍：" + str(gs.get("result", ""))[:60]) if gs.get("ok") else "git 快照失败（继续，任务备份兜底）")
        except Exception as e:
            _step(task, f"git 快照异常（继续，任务备份兜底）：{type(e).__name__}")
        bdir.mkdir(parents=True, exist_ok=True)
        # 备份所有已存在的目标文件
        for op in task["ops"]:
            if op["mode"] != "replace":
                continue    # create 的文件尚不存在，回滚时按“删除”处理
            abs_p, err = check_path(op["file"])
            if err or not abs_p or not abs_p.exists():
                raise RuntimeError(f"{op['file']}: 写盘前锚点文件不见了")
            bak = bdir / (abs_p.name + "." + hashlib.md5(op["file"].encode()).hexdigest()[:6] + ".orig")
            shutil.copy2(abs_p, bak)
            task["backups"].append({
                "file": op["file"],
                "bak": str(bak.relative_to(PROJECT_ROOT)).replace("\\", "/"),
            })
        # 写盘
        done_files = []
        for op in task["ops"]:
            abs_p, err = check_path(op["file"])
            if err:
                raise RuntimeError(f"{op['file']}: {err}")
            if op["mode"] == "create":
                abs_p.parent.mkdir(parents=True, exist_ok=True)
                abs_p.write_text(op["new"], "utf-8")
            else:
                current = abs_p.read_text("utf-8")
                if "full_new" in op and op.get("full_new"):
                    target = op["full_new"]
                else:
                    n = current.count(op["find"])
                    if n == 0:
                        raise RuntimeError(f"{op['file']}: find 锚点未命中（文件已在预览后被改动）")
                    target = current.replace(op["find"], op["new"], -1 if op.get("replace_all") else 1)
                abs_p.write_text(target, "utf-8")
            # 落盘后立刻编译复核
            if abs_p.suffix == ".py":
                try:
                    compile(abs_p.read_text("utf-8"), str(abs_p), "exec")
                except SyntaxError as e:
                    raise RuntimeError(f"{op['file']}: 落盘后编译失败 第{e.lineno}行")
            done_files.append(op["file"])
            _step(task, f"已写入并校验 {op['file']}")

        rtoken = "tok-" + hashlib.sha256(f"{task['id']}:r:{time.time()}".encode()).hexdigest()[:16]
        _TOKENS[task["id"]]["restart"] = rtoken
        task["status"] = "waiting_restart"
        task["result"] = "已写盘，等待用户同意重启"
        _step(task, "全部写盘完成，等待用户同意重启（不会自动重启）")
        _put_task(task)
        db.log_event("code_task_written", {"id": task["id"], "files": done_files})
        return {
            "ok": True, "token": rtoken, "task_id": task["id"],
            "result": (
                f"改动已写入磁盘（原文件已备份）。重启令牌：{rtoken}（注意：是本条的重启令牌，不是预览令牌）。"
                "现在明确询问用户：需要重启服务才能生效，现在重启吗？大约十几秒不可用。"
                "用户说“重启/好”就 phase=restart + 本重启令牌；"
                "用户说“先不用”就 phase=decline_restart，改动会在下次重启时自动生效。绝不能未经同意就重启。"
            ),
        }
    except Exception as e:
        _restore_backups(task)
        task["status"] = "failed"
        task["result"] = f"写盘失败已全部恢复原状：{e}"
        _step(task, f"失败并恢复原状：{e}")
        _put_task(task)
        db.log_event("code_task_failed", {"id": task["id"], "e": str(e)[:160]})
        return {"ok": False, "error": task["result"]}


def _restore_backups(task: dict) -> None:
    import shutil

    for b in task.get("backups", []):
        try:
            src = PROJECT_ROOT / b["bak"]
            dst = PROJECT_ROOT / b["file"]
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        except Exception:
            pass
    # create 的新文件：无备份 → 直接删除
    for op in task.get("ops", []):
        if op.get("mode") == "create":
            try:
                p, err = check_path(op["file"])
                if p and p.exists() and not any(x["file"] == op["file"] for x in task.get("backups", [])):
                    p.unlink()
            except Exception:
                pass


# ---------- 3) 重启（必须用户同意） ----------

def restart(token: str) -> dict:
    g = _load()
    if not g.get("authorized"):
        return {"ok": False, "error": "授权已关闭"}
    task = None
    for t in g["tasks"]:
        if t.get("status") in ("waiting_restart", "paused_restart"):
            task = t
            break
    if not task:
        return {"ok": False, "error": "没有等待重启的任务"}
    pair = _TOKENS.get(task["id"]) or {}
    if pair.get("restart") and pair["restart"] != (token or ""):
        return {"ok": False, "error": "重启令牌不匹配（注意用 execute 结果里的“重启令牌”，不是预览令牌）"}
    if not pair.get("restart"):
        return {"ok": False, "error": "重启令牌已失效（服务可能重启过）。改动仍在磁盘上：可在管理窗口「编程」页点【应用并重启】，或重新 preview 后 execute 获取新令牌"}
    pair.pop("restart", None)
    return _do_restart(task)


def restart_ui(task_id: str) -> dict:
    """管理页按钮触发（用户在界面点击=明确同意）。"""
    g = _load()
    task = next((t for t in g["tasks"] if t["id"] == task_id), None)
    if not task:
        return {"ok": False, "error": "任务不存在"}
    if task.get("status") not in ("waiting_restart", "paused_restart"):
        return {"ok": False, "error": f"任务状态 {task.get('status')} 不可重启"}
    return _do_restart(task)


def _do_restart(task: dict) -> dict:
    task["status"] = "restarting"
    _step(task, "用户同意重启，调度重启脚本（约 12 秒后停止服务）")
    _put_task(task)
    _spawn_restart(task["id"])
    db.log_event("code_restart_scheduled", {"id": task["id"]})
    return {
        "ok": True,
        "result": (
            "现在告诉用户：好，正在重启，十几秒就能回来，回来后我会第一时间汇报修改有没有生效。"
            "这句说完就结束本轮，重启后系统会主动向你汇报。"
        ),
    }


def decline_restart() -> dict:
    g = _load()
    task = next((t for t in g["tasks"] if t.get("status") == "waiting_restart"), None)
    if not task:
        return {"ok": False, "error": "没有等待重启的任务"}
    task["status"] = "paused_restart"
    task["result"] = "已写盘，暂不重启（下次重启时生效）"
    _step(task, "用户选择暂不重启")
    _put_task(task)
    db.log_event("code_restart_declined", {"id": task["id"]})
    return {"ok": True, "result": "好的，改动已保存在磁盘上，暂不重启；下次重启服务时自动生效。把这个安排如实告诉用户。"}


def _spawn_restart(task_id: str) -> None:
    import subprocess

    flags = 0x00000008 | 0x00200000   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(PROJECT_ROOT / "internal_restart.ps1"), "-TaskId", task_id],
            cwd=str(PROJECT_ROOT), creationflags=flags,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        db.log_event("code_restart_spawn_failed", {"e": str(e)[:120]})


# ---------- 4) 重启归来：启动自检与汇报 ----------

def startup_check() -> str | None:
    g = _load()
    changed = False
    # 未确认的旧预览跨重启作废（令牌在内存已蒸发）
    for t in g["tasks"]:
        if t.get("status") == "waiting_confirm":
            t["status"] = "rejected"
            t["result"] = "服务重启，预览作废"
            changed = True
    target = next((t for t in reversed(g["tasks"]) if t.get("status") in ("restarting", "waiting_restart", "paused_restart")), None)
    if target is None:
        if changed:
            _save(g)
        return pending_report()
    try:
        for op in target.get("ops", []):
            abs_p, err = check_path(op["file"])
            if abs_p and abs_p.suffix == ".py" and abs_p.exists():
                try:
                    compile(abs_p.read_text("utf-8"), str(abs_p), "exec")
                except SyntaxError as e:
                    raise RuntimeError(f"{op['file']} 第{e.lineno}行: {e.msg}")
        target["status"] = "completed"
        target["result"] = "已生效（写盘+重启+编译校验全部通过）"
        _step(target, "服务重启成功，落盘文件编译校验通过")
        _put_task(target)
        db.log_event("code_task_completed", {"id": target["id"]})
    except Exception as e:
        target["status"] = "failed"
        target["result"] = f"重启后校验失败：{e}"
        _step(target, f"启动后校验失败：{e}")
        _put_task(target)
        db.log_event("code_task_postcheck_failed", {"id": target["id"], "e": str(e)[:160]})
    return pending_report()


def pending_report() -> str | None:
    """下轮对话注入用：最近一次修改任务的结论，只回报一次（reported 标记）。"""
    g = _load()
    for t in reversed(g["tasks"]):
        if t.get("reported"):
            continue
        if t.get("status") in ("completed", "rolled_back", "failed") and time.time() - t.get("ts", 0) < 3600:
            t["reported"] = True
            try:
                _put_task(t)
            except Exception:
                pass
            files = "、".join(op["file"] for op in t.get("ops", []))[:160] or "（无）"
            if t["status"] == "completed":
                return (
                    f"【自我修改汇报】上次的自我修改已完成并自动重启：目标「{t.get('summary','')[:80]}」；"
                    f"改动文件：{files}。客观验证：写入成功、服务重启成功、全部改动编译通过。"
                    f"请如实告诉用户，并建议用户实际试一下是否达到他要的能力；若未达预期可以说“回滚刚才的修改”。"
                )
            if t["status"] == "rolled_back":
                return (
                    f"【自我修改汇报】上次的修改（{t.get('summary','')[:80]}）重启健康检查未通过，已自动回滚并恢复服务。"
                    f"请如实向用户说明，建议把改动拆小再试。"
                )
            return (
                f"【自我修改汇报】上次的修改（{t.get('summary','')[:80]}）结果：{t.get('result','')[:100]}。请如实说明。"
            )
    return None


# ---------- 外部回滚（重启脚本健康检查失败时调用；对话里用户说“回滚”也可用） ----------

def rollback(task_id: str, reason: str = "重启健康检查未通过") -> dict:
    g = _load()
    t = next((x for x in g["tasks"] if x["id"] == task_id), None)
    if not t:
        print(f"rollback: {task_id} 不存在")
        return {"ok": False, "error": "任务不存在"}
    if t.get("status") == "rolled_back":
        return {"ok": True, "restored": 0}
    _restore_backups(t)
    t["status"] = "rolled_back"
    t["result"] = f"健康检查失败已回滚（{reason}；恢复 {len(t.get('backups', []))} 个文件）"
    _step(t, f"自动回滚：{reason}")
    _put_task(t)
    db.log_event("code_task_rolledback", {"id": task_id, "reason": reason[:80]})
    print(f"rolled_back {task_id}: {reason}")
    return {"ok": True}


def rollback_latest() -> dict:
    """对话入口：回滚最近一次已写盘的任务（completed/paused/failed 均可）。"""
    g = _load()
    for t in reversed(g["tasks"]):
        if t.get("status") in ("completed", "paused_restart", "failed") and t.get("backups") is not None:
            r = rollback(t["id"], reason="用户要求回滚")
            if r.get("ok"):
                return {
                    "ok": True,
                    "result": (
                        "已回滚并恢复原代码（新生成的文件已删除）。文件已还原但服务内存里还是新代码，"
                        "需要再重启一次才彻底回到旧版；如实告诉用户，并问他要不要现在重启。"
                    ),
                }
            return {"ok": False, "error": r.get("error", "")}
    return {"ok": False, "error": "没有可回滚的修改任务"}


# ---------- 查询 ----------

def _compact(t: dict) -> dict:
    return {
        "id": t["id"], "ts": t.get("ts"), "time": time.strftime("%m-%d %H:%M", time.localtime(t.get("ts", 0))),
        "summary": t.get("summary", ""), "status": t.get("status"),
        "status_cn": _STATUS_CN.get(t.get("status"), t.get("status")),
        "result": t.get("result", ""), "steps": t.get("steps", [])[-14:],
        "backup_dir": t.get("backup_dir", ""),
        "files": [
            {
                "file": op["file"], "mode": op["mode"], "note": op.get("note", ""),
                "old_bytes": op.get("old_bytes", 0), "new_bytes": op.get("new_bytes", 0),
            }
            for op in t.get("ops", [])
        ],
    }


def state() -> dict:
    g = _load()
    return {
        "authorized": g.get("authorized", False),
        "tasks": [_compact(t) for t in reversed(g["tasks"][-10:])],
        "pending_report": pending_report_text_only(),
    }


def pending_report_text_only() -> str | None:
    """给 state 展示用：不消费 reported 标记。"""
    for t in reversed(_load()["tasks"]):
        if t.get("status") in ("completed", "rolled_back", "failed") and time.time() - t.get("ts", 0) < 3600:
            return t.get("result", "")[:160]
    return None


def task_detail(task_id: str) -> dict | None:
    t = _get_task(task_id)
    if not t:
        return None
    d = _compact(t)
    d["ops"] = [
        {
            "file": op["file"], "mode": op["mode"], "note": op.get("note", ""),
            "find": op.get("find", ""), "new": op.get("new", ""),
            "replace_all": op.get("replace_all", False),
        }
        for op in t.get("ops", [])
    ]
    return d


def read_file(path: str, offset: int = 0, limit: int = 0) -> dict:
    """读白名单文件。offset/limit（行号，1起）可选分页——大文件分段读，返回带行号。"""
    abs_p, err = check_path(path)
    if err:
        return {"ok": False, "error": err}
    if not abs_p.exists():
        return {"ok": False, "error": "文件不存在"}
    try:
        text = abs_p.read_text("utf-8")
    except Exception as e:
        return {"ok": False, "error": f"读取失败: {type(e).__name__}"}
    if len(text.encode("utf-8", "ignore")) > _MAX_FILE_BYTES:
        return {"ok": False, "error": "文件过大（>300KB），暂不支持在线查看"}
    lines = text.split("\n")
    total = len(lines)
    if offset or limit:
        off = max(int(offset or 1), 1)
        lim = max(min(int(limit or 150), 400), 1)
        seg = lines[off - 1: off - 1 + lim]
        numbered = "\n".join(f"{off + i}|{ln}" for i, ln in enumerate(seg))
        nxt = off + lim
        more = f"\n（第 {nxt}-{total} 行未显示，继续读：offset={nxt}, limit={lim}）" if nxt <= total else "\n（已到文件末尾）"
        return {"ok": True, "path": _norm(path), "bytes": len(text.encode("utf-8")),
                "content": f"【{off}-{min(off-1+lim, total)} 行 / 共 {total} 行】\n" + numbered + more}
    return {"ok": True, "path": _norm(path), "bytes": len(text.encode("utf-8")), "content": text, "total_lines": total}


def list_code(path: str = "") -> dict:
    """列代码目录索引（给 LLM 导航用）。path 空列入口，否则列白名单内子目录/文件。

    只认白名单树（src/brain、src/sensor、src/web/index.html、README.md），
    DENY_DIRS 一律拒——只读定位工具，但保持与写侧同一套边界。"""
    rel = (path or "").strip().replace("\\", "/").lstrip("./").rstrip("/")
    if not rel:
        return {"ok": True, "result": (
            "小桌代码库入口（路径一律相对项目根目录写，如 src/brain/chat.py）：\n"
            "- src/brain/      大脑（对话/记忆/任务/工具/API/引擎）\n"
            "- src/sensor/     感知端（音频/视觉/主循环）\n"
            "- src/web/index.html  管理控制台\n"
            "- README.md       项目说明\n"
            "用 code_edit(phase='read', path=...) 读具体文件；先 list 子目录：code_dir(path='src/brain')"
        )}
    low = rel.lower()
    ok_root = None
    if low == "readme.md":
        return {"ok": True, "result": "README.md（用 code_edit phase='read' path='README.md' 读原文）"}
    if low in ("src/web", "src/web/"):
        return {"ok": True, "result": (
            "src/web/ 下可改文件只有一个：src/web/index.html（管理控制台，单文件前端）。"
            "用 code_edit(phase='read', path='src/web/index.html') 读原文。"
        )}
    for a in ALLOW:
        if a.endswith("/") and (low == a[:-1].lower() or low.startswith(a.lower())):
            ok_root = a
            break
    if not ok_root:
        return {"ok": False, "error": "不在代码白名单（可列：src/brain、src/sensor、src/web）——这些路径不允许改动也无需导航"}
    base = (PROJECT_ROOT / rel).resolve()
    try:
        base.relative_to(PROJECT_ROOT.resolve())
    except ValueError:
        return {"ok": False, "error": "路径越界"}
    if not base.exists():
        return {"ok": False, "error": f"{rel} 不存在"}
    lines, n = [], 0
    if base.is_file():
        try:
            ln = base.read_text("utf-8", errors="ignore").count("\n") + 1
        except Exception:
            ln = 0
        return {"ok": True, "result": f"{rel}（{ln}行）——用 code_edit(phase='read', path='{rel}') 读原文"}
    for p in sorted(base.rglob("*")):
        rp = p.relative_to(PROJECT_ROOT).as_posix()
        # 跳过禁改区与 web 下非 index.html 文件（与写侧同一套边界）
        if any(rp.lower() == d[:-1].lower() or rp.lower().startswith(d.lower()) for d in DENY_DIRS):
            continue
        if p.suffix.lower() == ".ps1":
            continue
        if rp.lower().startswith("src/web/") and p.is_file() and rp.lower() != "src/web/index.html":
            continue
        rel_to = p.relative_to(base).as_posix()
        if p.is_dir():
            lines.append(f"{rel_to}/")
        else:
            try:
                kb = p.stat().st_size // 1024
                ln = p.read_text("utf-8", errors="ignore").count("\n") + 1
                lines.append(f"{rel_to}  ({ln}行, {kb}KB)")
            except Exception:
                lines.append(rel_to)
        n += 1
        if n >= 200:
            lines.append("…（条目过多已截断，请列更具体的子目录）")
            break
    return {"ok": True, "result": f"{rel}/（{len(lines)} 项，子目录递归展开）：\n" + "\n".join(lines)}


def set_authorized(enabled: bool) -> dict:
    g = _load()
    g["authorized"] = bool(enabled)
    _save(g)
    db.log_event("code_auth_changed", {"enabled": bool(enabled)})
    return {"ok": True, "authorized": bool(enabled)}


# ---------- CLI ----------

def main(argv: list[str]) -> int:
    if "--rollback" in argv:
        i = argv.index("--rollback")
        tid = argv[i + 1] if len(argv) > i + 1 else ""
        r = rollback(tid)
        return 0 if r.get("ok") else 2
    print("usage: python -m src.brain.code_task --rollback <task_id>")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
