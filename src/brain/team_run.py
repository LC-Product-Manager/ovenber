# -*- coding: utf-8 -*-
"""多智能体并行编排（2026-12-10 第三晚 T6' · Orchestrator-Workers fan-out/fan-in）。

用户需求原话：「多智能体完成工作，执行结果统一汇总给主控智能体（小桌）进行统一汇报。」

流程：
    主控拆解 → dispatch_team 并行派 N 个子 Agent（线程池复用 subagent.run_agent）
    → 全员完成/整组超时 → 汇聚器 _compose_summary 拼各队【结论】
    → 等对话空闲 → 注入 [system] 汇总轮 → 主控统一口语化汇报
    → 音乐自动让路（media.pause/resume，T4b 机制直接继承）

规矩（与既有协议对齐）：
    - 派单立即返回，主控本轮不阻塞（对话永远优先）
    - 汇总注入前等对话空闲（ACTIVE 空 + 无追问挂起）；等不到 → 转 idle_report
      待汇报池兜底（空闲哨兵会补报），绝不抢用户话头
    - 单个 worker 失败/超时不拖累全队，汇总时如实标注
    - 并行 worker 调工具由 T5 资源锁仲裁（同资源串行防风控，跨资源并行）
"""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

from src.brain import db

_TEAMS: dict[str, dict] = {}
_TEAMS_LOCK = threading.Lock()
_TEAM_KEEP = 20            # 最多保留的历史 team 数（防内存膨胀）
_MAX_WORKERS = 4           # 并行上限：个人场景 LLM Key 并发有限，4 路够用
_DEFAULT_TIMEOUT = 300.0   # 整组超时（秒）
_IDLE_WAIT = 120.0         # 汇总前等对话空闲的最长时间，超时转 idle 池


# ---------- 对外接口 ----------

def dispatch(tasks: list[dict], timeout: float = _DEFAULT_TIMEOUT) -> dict:
    """并行派出任务组。tasks: [{agent, mission}, ...]。立即返回 team_id（不阻塞调用方）。"""
    if not tasks:
        return {"ok": False, "error": "任务组为空"}
    team_id = uuid.uuid4().hex[:8]
    with _TEAMS_LOCK:
        _TEAMS[team_id] = {
            "status": "running", "tasks": list(tasks), "results": [],
            "created": time.time(), "timeout": float(timeout or _DEFAULT_TIMEOUT),
        }
        # 简单 GC：只留最近 N 个
        for old in list(_TEAMS.keys())[:-_TEAM_KEEP]:
            _TEAMS.pop(old, None)
    threading.Thread(target=_run_team, args=(team_id,), daemon=True,
                     name=f"team-{team_id}").start()
    db.log_event("team_dispatch", {"id": team_id, "n": len(tasks),
                                   "agents": [t.get("agent", "?") for t in tasks]})
    return {"ok": True, "team_id": team_id, "n": len(tasks)}


def team_status(team_id: str = "") -> dict:
    """查询任务组状态（主控/控制台看进展用）。"""
    with _TEAMS_LOCK:
        if team_id:
            t = _TEAMS.get(team_id)
            if not t:
                return {}
            return {"id": team_id, "status": t["status"], "n": len(t["tasks"]),
                    "done": len(t["results"]),
                    "agents": [r.get("agent") for r in t["results"]]}
        return {k: {"status": v["status"], "n": len(v["tasks"]), "done": len(v["results"])}
                for k, v in list(_TEAMS.items())[-5:]}


# ---------- fan-out：并行执行 ----------

def _run_team(team_id: str) -> None:
    from src.brain.subagent import run_agent

    with _TEAMS_LOCK:
        team = _TEAMS.get(team_id)
    if not team:
        return
    tasks = team["tasks"]
    results: list[dict] = []

    def _one(t: dict) -> dict:
        try:
            r = run_agent(str(t.get("agent", "")), str(t.get("mission", "")))
            if not isinstance(r, dict):
                r = {"ok": False, "error": f"run_agent 返回异常类型 {type(r).__name__}"}
        except Exception as e:
            r = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return {"agent": t.get("agent", "?"), "mission": t.get("mission", ""), **r}

    try:
        with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(tasks)),
                                thread_name_prefix=f"team-{team_id}") as ex:
            fut_map = {ex.submit(_one, t): t for t in tasks}
            try:
                for fut in as_completed(fut_map, timeout=team["timeout"]):
                    results.append(fut.result())
            except TimeoutError:
                # 整组超时：已完成的保留，未完成的如实记超时（不 cancel——run_agent
                # 内部有自己的轮数/超时约束，硬杀线程不安全）
                for fut, t in fut_map.items():
                    if not fut.done():
                        results.append({
                            "agent": t.get("agent", "?"), "mission": t.get("mission", ""),
                            "ok": False,
                            "error": f"超过整组超时 {team['timeout']:.0f}s 未完成（该队可能还在跑，稍后可再问进展）"})
    except Exception as e:
        db.log_event("team_err", {"id": team_id, "e": f"exec:{type(e).__name__}:{e}"[:140]})

    with _TEAMS_LOCK:
        team["results"] = results
        team["status"] = "done"
    n_ok = sum(1 for r in results if r.get("ok"))
    db.log_event("team_done", {"id": team_id, "n": len(tasks), "ok": n_ok})
    _submit_summary(team_id)


# ---------- fan-in：汇聚 + 统一汇报 ----------

def _compose_summary(team: dict) -> str:
    lines = []
    for r in team.get("results", []):
        mark = "✅" if r.get("ok") else "❌"
        body = str(r.get("result") or r.get("error") or "（无内容）")[:800]
        lines.append(f"{mark} [{r.get('agent', '?')}] 任务「{str(r.get('mission', ''))[:60]}」：{body}")
    return "\n".join(lines) or "（任务组无结果）"


def _chat_idle() -> bool:
    try:
        from src.brain import chat

        if chat.ACTIVE:
            return False
        from src.brain.tools import followup

        if followup.pending_question():
            return False
    except Exception:
        return False
    return True


def _submit_summary(team_id: str) -> None:
    threading.Thread(target=_wait_and_summarize, args=(team_id,), daemon=True,
                     name=f"team-sum-{team_id}").start()


def _wait_and_summarize(team_id: str) -> None:
    """等对话空闲再注入汇总轮；等不到 → 转 idle_report 池由空闲哨兵补报（不抢话）。"""
    with _TEAMS_LOCK:
        team = _TEAMS.get(team_id)
    if not team:
        return
    summary = _compose_summary(team)

    deadline = time.time() + _IDLE_WAIT
    while time.time() < deadline and not _chat_idle():
        time.sleep(2)

    if not _chat_idle():
        _defer(summary, team_id, "对话一直忙碌")
        return

    try:
        import asyncio

        from src.brain.api.ws import _loop_ref

        loop = _loop_ref()
        if loop is None or loop.is_closed():
            _defer(summary, team_id, "事件循环不可用")
            return
        asyncio.run_coroutine_threadsafe(_do_summary(summary, team_id), loop)
    except Exception as e:
        _defer(summary, team_id, f"{type(e).__name__}")


def _defer(summary: str, team_id: str, reason: str) -> None:
    from src.brain import idle_report

    idle_report.add_report(f"多智能体任务组({team_id})结果待汇报：\n{summary}", kind="team")
    db.log_event("team_summary_deferred", {"id": team_id, "reason": reason})


async def _do_summary(summary: str, team_id: str) -> None:
    from src.brain import chat, media
    from src.brain.api.ws import hub

    dev = hub.first_online()
    paused = media.pause("主动汇报")          # 音乐让路（真暂停，进度保留）
    text = (
        f"[system] 你派出的多智能体任务组（{team_id}）已全部返回。"
        f"请统一向用户汇报：把各队结果组织成口语化的一段话，逐项说清，"
        f"失败的如实说原因，不隐瞒不夸大；只汇报，不提问、不开新任务。各队结果：\n{summary}"
        + ("\n音乐已自动暂停给你让路，汇报完系统会自动恢复播放，你不用管音乐。" if paused else "")
    )
    try:
        await chat.run_turn(dev, text, "team_report")
    except Exception as e:
        _defer(summary, team_id, f"run_turn:{type(e).__name__}")
    finally:
        if paused:
            media.resume()
