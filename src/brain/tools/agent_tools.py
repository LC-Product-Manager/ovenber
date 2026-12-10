# -*- coding: utf-8 -*-
"""多 Agent 协作工具（主控侧）：dispatch_agent 委派 + dispatch_team 并行编排入口。"""
from __future__ import annotations

import json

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


def _tool_dispatch_team(tasks: list = None, timeout: float = 300) -> dict:
    """并行派多个子 Agent（fan-out），完成后系统自动注入汇总轮（fan-in）。"""
    from src.brain import team_run

    # 容错（2026-12-10 真机实锤）：LLM 常把数组序列化成 JSON 字符串传入，先解一道
    if isinstance(tasks, str):
        try:
            tasks = json.loads(tasks.strip())
        except Exception:
            return {"ok": False, "error": (
                'tasks 解析失败：需要数组或 JSON 数组字符串，如 [{"agent":"故事会","mission":"讲个笑话"}]')}
    tasks = tasks or []
    if not isinstance(tasks, list) or len(tasks) < 2:
        return {"ok": False, "error": (
            'tasks 至少 2 项（单项用 dispatch_agent）；格式 [{"agent":"名字","mission":"具体任务"}]')}
    if len(tasks) > 6:
        return {"ok": False, "error": "一次最多 6 个子任务（拆太碎汇总质量差），合并或分批"}
    cat = {a["name"] for a in subagent.agents_catalog()}
    clean = []
    for t in tasks:
        if not isinstance(t, dict) or not t.get("agent") or not t.get("mission"):
            return {"ok": False, "error": f"任务项格式错误: {t}（需要 agent+mission 两字段）"}
        if t["agent"] not in cat:
            return {"ok": False, "error": f"没有「{t['agent']}」这个 Agent（可用：{'、'.join(sorted(cat))}）"}
        clean.append({"agent": str(t["agent"]), "mission": str(t["mission"])[:500]})
    try:
        timeout = max(60.0, min(float(timeout or 300), 900.0))
    except (TypeError, ValueError):
        timeout = 300.0
    r = team_run.dispatch(clean, timeout=timeout)
    if not r.get("ok"):
        return {"ok": False, "error": r.get("error", "派单失败")}
    return {"ok": True, "result": (
        f"已并行派出 {r['n']} 个小队（team_id={r['team_id']}）：{'、'.join(t['agent'] for t in clean)}。"
        f"现在立即用一句话告诉用户已分头去办、办完统一汇报，然后结束本轮——"
        f"不要等结果、不要轮询。全部完成后系统会自动注入汇总轮让你统一汇报。")}


def _tool_team_status(team_id: str = "") -> dict:
    from src.brain import team_run

    st = team_run.team_status(team_id)
    if not st:
        return {"ok": True, "result": "没有在跑或近期完成的任务组"}
    import json as _j

    return {"ok": True, "result": _j.dumps(st, ensure_ascii=False)}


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
register(
    "dispatch_team",
    "多智能体并行（2026-12-10 T6'）：一次派多个独立子任务给不同 Agent 同时干（fan-out），"
    "全部完成后系统自动注入汇总轮、由你统一向用户汇报（fan-in）。"
    "适用：用户一次给了≥2个互相独立的任务（查A+查B+找歌）。"
    "不适用：任务间有依赖（B 要用 A 的结果）——那用 dispatch_agent 串行。"
    "铁律：调用后立即告诉用户「已派N个小队分头办」并结束本轮，绝不原地等结果。",
    {"tasks": '[{"agent":"Agent名","mission":"具体任务"},...] 2~6项',
     "timeout": "整组超时秒数，默认300，范围60-900"},
    _tool_dispatch_team, timeout=15,
)
register(
    "team_status",
    "查多智能体任务组进展（用户问「办得怎么样了」时用；不传 team_id 列出最近5组）",
    {"team_id": "可选，dispatch_team 返回的组号"},
    _tool_team_status, timeout=10,
)
