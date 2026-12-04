# -*- coding: utf-8 -*-
"""任务管理中心（Phase 1 · Step 10）。

流程：判断（task_start：能做给方案/做不了给原因+备选）→ 用户确认（task_confirm）
→ 执行（每步 task_progress 汇报）→ 结束（task_finish：成功/失败都主动播报）。

监控（零 token 的硬保障，后台线程每 60s tick）：
    · 停滞检测：executing 且 150s 无进展 → 标记 stuck + TTS 主动提醒用户
    · 预算：单任务工具调用超 25 次 / 对话轮超 15 轮 → 自动叫停，逼 LLM 求助
    · 重复死循环：同工具+同参数连续 3 次 → 第 3 次起直接拦截（chat.py 调 on_tool_call）
通知：pending_notice() 由 chat.py 附在 tool_result 里带回 LLM；finish/stalled 走 TTS。
"""
from __future__ import annotations

import json
import threading
import time

from src.brain import db

TICK_SEC = 60            # 监控线程间隔（用户要求每 1 分钟检查）
STALLED_SEC = 150        # 无进展判定（>2.5 分钟没动静）
TOOL_BUDGET = 25         # 单任务工具调用预算
REPEAT_MAX = 3           # 同参重复调用拦截阈值
_MAX_STEPS = 60

_LOCK = threading.Lock()
_task: dict | None = None            # 当前活跃任务（一次一个）
_last_tool: tuple[str, str, int] = ("", "", 0)   # (name, args_json, streak)
_notice: str = ""                    # 待带给 LLM 的通知（一次性消费）
_report_queued: str = ""             # 待向用户播报的结束语
_seq = 0

_STATUS_CN = {
    "waiting_confirm": "待确认", "executing": "执行中",
    "done": "已完成", "failed": "失败", "abandoned": "已放弃",
}


def _new_id() -> str:
    global _seq
    _seq += 1
    return f"task-{time.strftime('%H%M%S')}-{_seq}"


# ---------- 生命周期 ----------

def start(desc: str, can_do: str, reason: str, plan: str, missing: str) -> dict:
    """LLM 前置判断落库。can_do: yes|partial|no。"""
    global _task, _notice
    with _LOCK:
        if _task and _task["status"] == "waiting_confirm":
            return {"ok": False, "error": "已有一个待确认任务，先让用户表态（确认或放弃）"}
        if _task and _task["status"] == "executing":
            return {"ok": False, "error": f"任务「{_task['desc'][:30]}」还在执行中，先完成或放弃它（task_status 可查进度）"}
        _task = {
            "id": _new_id(), "desc": (desc or "")[:200], "can_do": can_do or "no",
            "reason": (reason or "")[:300], "plan": (plan or "")[:600], "missing": (missing or "")[:300],
            "status": "waiting_confirm", "created": time.time(),
            "steps": [], "tool_calls": 0, "last_progress": time.time(),
            "stuck_note": "", "started": 0.0, "finished": 0.0,
        }
    db.log_event("task_start", {"id": _task["id"], "desc": _task["desc"][:80], "can_do": can_do})
    _notice = ""
    return _confirm_prompt(_task)


def _confirm_prompt(t: dict) -> dict:
    if t["can_do"] == "yes":
        result = (
            f"【任务已登记：{t['desc'][:60]}】判断：可以完成。执行方案：{t['plan'][:300]}。"
            f"把方案用不超过三句讲给用户听，问「确认就这么干吗」。"
            f"用户确认 → 调 task_confirm 后立即开始执行；用户调整 → 重新 task_start 登记新方案。"
        )
    elif t["can_do"] == "partial":
        result = (
            f"【任务已登记：{t['desc'][:60]}】判断：有条件完成。缺口：{t['missing'][:200]}。"
            f"原因与解决方法：{t['reason'][:250]}。"
            f"把缺口和解决选项（编号列出）讲给用户，等他选定后再执行；他选哪个就按哪个来，需要重新登记就再调 task_start。"
        )
    else:
        result = (
            f"【任务已登记：{t['desc'][:60]}】判断：完成不了。原因：{t['reason'][:250]}。"
            f"可能的解决方法：{t['missing'] or '无'}。"
            f"如实告诉用户做不了、为什么，以及他能怎么办（给编号选项）。不要自作主张用别的方案顶替。"
        )
    return {"ok": True, "task_id": t["id"], "result": result}


def confirm() -> dict:
    global _task
    with _LOCK:
        if not _task or _task["status"] != "waiting_confirm":
            return {"ok": False, "error": "没有待确认的任务（先 task_start 登记方案）"}
        _task["status"] = "executing"
        _task["started"] = time.time()
        _task["last_progress"] = time.time()
    db.log_event("task_confirmed", {"id": _task["id"], "desc": _task["desc"][:80]})
    return {"ok": True, "result": (
        f"任务「{_task['desc'][:40]}」开始执行。按方案逐步做：每完成一步调 task_progress（一句话说明）汇报；"
        f"遇到困难如实汇报并给出你建议的解决方法，别硬扛；全部完成调 task_finish(ok=true, summary=做了什么)；"
        f"确认做不下去就 task_finish(ok=false, summary=原因和建议)。记住预算：工具调用最多 {TOOL_BUDGET} 次，"
        f"同样参数重复调用第 {REPEAT_MAX} 次会被拦截。"
    )}


def abandon() -> dict:
    global _task
    with _LOCK:
        if not _task or _task["status"] not in ("waiting_confirm", "executing"):
            return {"ok": False, "error": "没有进行中的任务"}
        _task["status"] = "abandoned"
        _task["finished"] = time.time()
        d = _task["desc"][:40]
        db.log_event("task_abandoned", {"desc": d})
        _task = None
    return {"ok": True, "result": f"任务「{d}」已放弃，把放弃决定如实告诉用户。"}


def progress(note: str = "") -> dict:
    global _notice
    with _LOCK:
        if not _task or _task["status"] != "executing":
            return {"ok": False, "error": "当前没有执行中的任务（任务可能已结束；task_status 可查）"}
        now = time.time()
        t = _task
        gap = now - t["last_progress"]
        t["steps"].append(f"{time.strftime('%H:%M:%S')} | {(note or '推进中')[:80]}")
        if len(t["steps"]) > _MAX_STEPS:
            del t["steps"][:-_MAX_STEPS]
        t["last_progress"] = now
        t["stuck_note"] = ""
        n = len(t["steps"])
    # 心跳评估（token 节流版）：距上次汇报 ≥60s 才触发 LLM 一次状态自评
    extra = ""
    if gap >= TICK_SEC:
        extra = f"\n【系统心跳】距上次进展已 {int(gap)} 秒。请花一句自评：任务是否正常推进、有无困难；有困难就如实说并给建议，正常就说继续。别为自评再调工具。"
    budget_left = TOOL_BUDGET - t.get("tool_calls", 0)
    if budget_left <= 5:
        extra += f"\n【预算提示】工具调用仅剩 {max(budget_left, 0)} 次。若不足以完成，现在就总结现状、向用户求助，别硬撑到被叫停。"
    db.log_event("task_progress", {"note": (note or "")[:60], "n": n})
    resp = {"ok": True, "result": f"进展已记录（第 {n} 步）：{(note or '')[:60]}" + extra}
    if _notice:
        resp["result"] = _consume_notice_into(resp["result"])
    return resp


def finish(ok: bool, summary: str = "") -> dict:
    global _task, _report_queued
    with _LOCK:
        if not _task or _task["status"] != "executing":
            return {"ok": False, "error": "没有执行中的任务可结束"}
        t = _task
        t["status"] = "done" if ok else "failed"
        t["finished"] = time.time()
        t["result"] = (summary or "")[:300]
        db.log_event("task_finished", {"id": t["id"], "ok": bool(ok), "summary": t["result"][:100]})
        dur = int(t["finished"] - t["started"])
        _task = None
    say = (
        f"任务完成了！「{t['desc'][:50]}」历时约 {dur//60} 分 {dur%60} 秒。{t['result']}"
        if ok else
        f"任务没能完成。「{t['desc'][:50]}」。{t['result']} 把失败原因和你建议的解决方法（编号选项）讲给用户。"
    )
    _report_queued = say
    _tts_say(say[:120])
    return {"ok": True, "result": say + "\n把这段汇报自然地讲给用户（成功也要讲做成什么了）。"}


# ---------- 监控与防死循环（chat.py 钩子） ----------

def on_tool_call(name: str, args: dict) -> str | None:
    """工具执行前记账；返回 None 放行，返回文本=拦截原因（不执行，省 token）。"""
    global _last_tool
    with _LOCK:
        if not _task or _task["status"] != "executing":
            _last_tool = ("", "", 0)
            return None
        t = _task
        t["tool_calls"] += 1
        aj = json.dumps(args, ensure_ascii=False, sort_keys=True)[:200]
        if _last_tool[0] == name and _last_tool[1] == aj:
            _last_tool = (name, aj, _last_tool[2] + 1)
        else:
            _last_tool = (name, aj, 1)
        if _last_tool[2] >= REPEAT_MAX:
            return (
                f"【死循环拦截】「{name}」同样参数已连续调用 {REPEAT_MAX} 次，被系统拦下。"
                f"换思路（换工具/换参数/换个信息源），或停下来把困难如实告诉用户并给选项。绝不许再原样重试。"
            )
        if t["tool_calls"] > TOOL_BUDGET:
            t["stuck_note"] = f"预算耗尽（{TOOL_BUDGET} 次调用）"
            return (
                f"【预算叫停】本任务工具调用已达 {TOOL_BUDGET} 次上限。立即停止执行，"
                f"调 task_finish(ok=false)，把已完成的部分、剩余问题和给用户的建议（编号选项）说清楚。"
            )
    return None


def _consume_notice_into(base: str) -> str:
    global _notice
    n = _notice
    _notice = ""
    return base + "\n" + n if n else base


def pending_notice() -> str:
    """chat.py 每轮 tool_result 附带（停滞/超时提醒，注入一次即消费）。"""
    global _notice
    with _LOCK:
        n = _notice
        _notice = ""
        return n


def _tts_say(text: str) -> None:
    """主动语音播报（感知端在线时）；失败静默，文本仍走对话通道。"""
    try:
        from src.brain.api.ws import hub
        from src.brain.engines import tts_engine
        from src.brain.tools.builtin import sync_send
        from src.common import protocol

        dev = hub.first_online()
        if not dev or not text:
            return
        fmt, data = tts_engine.synth(text)
        if fmt == "mp3" and data:
            import base64 as b64

            sync_send(dev, protocol.make(protocol.TTS_PLAY, "brain", {
                "seq": 800, "fmt": "mp3",
                "audio_b64": b64.b64encode(data).decode("ascii"),
                "text": text,
            }))
    except Exception as e:
        db.log_event("task_tts_failed", {"e": f"{type(e).__name__}: {e}"[:100]})


def _monitor_loop() -> None:
    """后台守护线程：每 60s 检查执行中任务（用户要求的分钟级状态检查）。"""
    global _notice
    while True:
        time.sleep(TICK_SEC)
        with _LOCK:
            t = _task
            if not t or t["status"] != "executing":
                continue
            gap = time.time() - t["last_progress"]
            if gap > STALLED_SEC and not t["stuck_note"]:
                t["stuck_note"] = f"已 {int(gap)} 秒无进展"
                _notice = (
                    f"【监控提醒】任务「{t['desc'][:40]}」{t['stuck_note']}。请评估是被什么卡住了："
                    f"能自救就换思路继续（调 task_progress 说明）；救不了就 task_finish(ok=false) 如实交代；"
                    f"用户不在场也可以先把结论说出来等他回来。"
                )
                db.log_event("task_stalled", {"id": t["id"], "gap": int(gap)})
                note = _notice
                _tts_say(f"注意，任务 {t['desc'][:30]} 已经 {int(gap)} 秒没有进展了，可能需要你看看")


def is_executing() -> bool:
    with _LOCK:
        return bool(_task and _task["status"] == "executing")


def is_confirming() -> bool:
    with _LOCK:
        return bool(_task and _task["status"] == "waiting_confirm")


def status() -> dict:
    with _LOCK:
        t = _task
        if not t:
            return {"ok": True, "result": "当前没有登记或执行中的任务。", "active": False}
        dur = int(time.time() - t.get("started", 0)) if t["status"] == "executing" else 0
        steps_tail = t["steps"][-5:]
        s = (
            f"任务「{t['desc'][:50]}」状态：{_STATUS_CN.get(t['status'], t['status'])}"
            + (f"，已执行 {dur//60} 分 {dur%60} 秒" if dur else "")
            + f"；已记录 {len(t['steps'])} 步进展，工具调用 {t['tool_calls']}/{TOOL_BUDGET} 次"
            + (f"；⚠ {t['stuck_note']}" if t["stuck_note"] else "")
        )
        if steps_tail:
            s += "\n最近步骤：" + "；".join(x.split("|", 1)[1].strip() for x in steps_tail)
        if t["status"] == "waiting_confirm":
            s += f"\n方案：{t['plan'][:200]} 或 {t['reason'][:150]}（等用户确认）"
        return {"ok": True, "result": s, "active": True, "status": t["status"]}


def take_report() -> str:
    """启动后/收尾用：待播报的任务结论（消费一次）。"""
    global _report_queued
    r = _report_queued
    _report_queued = ""
    return r


def wake_monitor() -> None:
    threading.Thread(target=_monitor_loop, daemon=True, name="task-monitor").start()
