# -*- coding: utf-8 -*-
"""多 Agent 协作工具（主控侧）：dispatch_agent 委派入口。"""
from __future__ import annotations

from src.brain import subagent
from src.brain.tools.registry import register

_DISPATCH_LAST: dict[str, dict] = {}   # key=agent||mission → {count, result}，防主控原样死循环重派
_DISPATCH_MAX = 3
_DISPATCH_CAP = 60


def _dispatch_note(key: str, count: int, result: str) -> None:
    _DISPATCH_LAST[key] = {"count": count, "result": result}
    while len(_DISPATCH_LAST) > _DISPATCH_CAP:
        _DISPATCH_LAST.pop(next(iter(_DISPATCH_LAST)))


def _tool_dispatch_agent(agent: str = "", mission: str = "") -> dict:
    """主控把一个明确子任务委派给专业 Agent 执行，拿回结果。"""
    if not agent:
        cat = subagent.agents_catalog()
        return {"ok": True, "result": "可用 Agent：" + "；".join(
            f"{a['name']}（{a['when']}）" for a in cat)}
    mission = (mission or "").strip()
    key = agent + "||" + mission
    rec = _DISPATCH_LAST.get(key)
    if rec and rec["count"] >= _DISPATCH_MAX:
        return {"ok": False, "error": (
            f"同一任务已连派 {rec['count']} 次且结论没有新内容，禁止再原样重派。"
            "要么换更明确的措辞重派（在 mission 里直接要求把交付内容原文写进【结论】，"
            "例如『把笑话全文原样写出来』），要么这个子任务由你自己完成，"
            "要么如实告诉用户这一项办不了并说明原因。"
            f"上一次结论参考：{str(rec['result'])[:200]}"
        )}
    r = subagent.run_agent(agent, mission)
    if not r.get("ok"):
        return {"ok": False, "error": r.get("error", "")}
    con = str(r.get("result", ""))[:2000]
    _dispatch_note(key, (rec["count"] + 1) if rec else 1, con)
    steps = "；".join(f"{t['tool']}({'成' if t['ok'] else '败'})" for t in r.get("trace", [])[:6]) or "（未调工具，直接答复）"
    extra = ""
    if rec and con.strip() == str(rec["result"]).strip():
        extra = ("\n注意：本次结论与上次完全相同，继续原样重派没有意义。"
                 "若这不是你要的内容本身，请换明确措辞重派一次"
                 "（要求把交付内容原文写进【结论】），再拿不到就自己干或如实告知用户。")
    return {"ok": True, "result": (
        f"「{agent}」已完成任务：「{mission[:60]}」。\n"
        f"过程：{steps}\n结论：{con}\n"
        f"请把【结论】里的内容原样转述给用户（要内容本身，不是『已完成』式汇报）。"
        + extra
    )}


def _tool_agents_list() -> dict:
    cat = subagent.agents_catalog()
    return {"ok": True, "result": "\n".join(
        f"· {a['name']}：{a['desc']}（适合：{a['when']}；工具：{','.join(a['tools'][:4])}…）" for a in cat)}


register(
    "dispatch_agent", "多Agent协作：把一个明确的子任务委派给专业Agent执行并把结果带回来。名字可选：音乐小队/新闻速递/故事会/暖心陪聊/码农小桌/GitHub搬运工/情报搜索员/文件管家（不带参数可列清单）。复杂任务先拆解再逐个分派，同一时间只派一类",
    {"agent": "Agent 名字（从清单或系统提示里选）", "mission": "给它的任务描述（要具体到它能独立完成）"},
    _tool_dispatch_agent,
)
register(
    "agents_list", "列出全部可用子 Agent 与其专长（拿不准分给谁时查）", {},
    _tool_agents_list,
)
