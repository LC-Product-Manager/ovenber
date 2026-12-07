# -*- coding: utf-8 -*-
"""任务流工具组（Phase 1 · Step 10）：判断→确认→执行→汇报的入口。"""
from __future__ import annotations

from src.brain import task_manager as tm
from src.brain.tools.registry import register


def _tool_task_start(desc: str = "", can_do: str = "no", reason: str = "", plan: str = "", missing: str = "") -> dict:
    if not (desc or "").strip():
        return {"ok": False, "error": "desc（任务描述）必填"}
    if can_do not in ("yes", "partial", "no"):
        return {"ok": False, "error": "can_do 取值 yes（能完成，给 plan）|partial（有条件，给 missing+reason+解决法）|no（做不了，给 reason+建议）"}
    return tm.start(desc, can_do, reason, plan, missing)


def _tool_task_confirm() -> dict:
    return tm.confirm()


def _tool_task_abandon() -> dict:
    return tm.abandon()


def _tool_task_progress(note: str = "") -> dict:
    return tm.progress(note)


def _tool_task_status() -> dict:
    st = tm.status()
    st.pop("status", None)
    st.pop("active", None)
    return st


def _tool_task_finish(ok: bool = True, summary: str = "") -> dict:
    return tm.finish(bool(ok), summary)


def _tool_task_report() -> dict:
    return tm.report_work()


register(
    "task_start", "任务前置判断登记（接到多步骤/费时任务时第一步必调）。先盘点工具/资源/Key是否齐备：能完成→can_do=yes+plan分步骤方案；有缺口→can_do=partial+missing缺口+reason解决方法；做不到→can_do=no+reason原因+missing替代建议。登记后把方案讲给用户，等他确认",
    {"desc": "任务描述一句话", "can_do": "yes|partial|no", "plan": "能完成时的分步方案",
     "missing": "缺口（partial）/替代建议（no）", "reason": "做不了的原因 / partial 时的解决方法"},
    _tool_task_start,
)
register(
    "task_confirm", "用户明确确认方案后调，任务转为执行中，随后立即开始按方案执行",
    {}, _tool_task_confirm,
)
register(
    "task_abandon", "用户放弃任务或方案被否决时调", {}, _tool_task_abandon,
)
register(
    "task_progress", "执行中每完成一步就调一次（note=这步做成了什么）。系统每60秒会要求心跳自评；同参数重复调用会被拦截",
    {"note": "本步进展一句话"}, _tool_task_progress,
)
register(
    "task_status", "查任务当前状态/进展步骤/工具调用预算/是否停滞。用户问「任务怎么样了/卡住了吗/到哪一步了」时必调，查完如实答",
    {}, _tool_task_status,
)
register(
    "task_finish", "任务结束时必调（成功/失败都要）。成功：ok=true+summary做成什么；失败：ok=false+summary原因和建议。系统会主动语音提醒用户",
    {"ok": "true 成功 / false 失败", "summary": "结果或原因+建议一句话"}, _tool_task_finish,
)
register(
    "task_report", "工作情况盘点汇报。用户问「你在干什么/在忙什么/现在干什么呢/工作情况/任务怎么样了/有哪些任务」时必调：返回有没有正在执行的任务、哪个子Agent在干什么、最近完成了哪些、什么任务出问题卡住了”，查完用口语化分段讲给用户，卡住的必须给处理建议选项",
    {}, _tool_task_report,
)

