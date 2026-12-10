# -*- coding: utf-8 -*-
"""空闲主动汇报（2026-12-10 T4b · 用户需求原话）：

「当用户没有继续交代任务时（空闲状态）主动回答之前用户交代的任务执行结果，
若是正在播放音乐则先暂停音乐后回答任务执行结果，回答后再继续播放音乐。」

机制：
    待汇报池 pending_reports（db setting）
        ├─ 入池：对话轮被打断且有工具已执行但没汇报完（chat.py 收尾处）
        └─ 预留：T6 后台任务完成回投也走这里
    空闲哨兵（后台线程，每 5s 巡检）
        触发条件（全部满足）：距最后交互 > IDLE_SEC 且 池非空 且 无活跃对话轮 且 无追问挂起
    汇报流程（_do_report，事件循环内）
        media.pause("主动汇报")（音乐真暂停，进度保留）
        → run_turn 注入 [system] 汇报指令（LLM 简洁口播结果）
        → finally media.resume()（只恢复主动汇报暂停的；用户打断的暂停不碰）

竞态防护：触发前先消费池（防重入）；汇报失败把报告塞回池；touch() 在任何对话轮
开头调用，用户一有动静空闲计时立即重置。
"""
from __future__ import annotations

import threading
import time

from src.brain import db

IDLE_SEC = 30.0          # 空闲判定阈值（最后交互后 N 秒无动静）
_CHECK_SEC = 5.0         # 哨兵巡检周期
REPORT_TTL = 1800.0      # 2026-12-10：报告保鲜期 30 分钟——陈旧残留（如测试脚本/旧进程写入）
                         # 不得在任意时刻突然播报，消费时顺手清掉
_POOL_KEY = "pending_reports"

_last_activity = time.time()
_started = False


def touch() -> None:
    """任何用户交互/对话轮开始时调用，重置空闲计时。"""
    global _last_activity
    _last_activity = time.time()


# ---------- 待汇报池 ----------

def add_report(text: str, kind: str = "task") -> None:
    pool = db.get_setting(_POOL_KEY, []) or []
    pool.append({"text": str(text)[:500], "kind": kind, "ts": time.time()})
    db.set_setting(_POOL_KEY, pool[-10:])      # 最多留 10 条，防膨胀


def list_reports() -> list:
    """取待汇报池（顺手过滤超过保鲜期的陈旧条目）。"""
    pool = db.get_setting(_POOL_KEY, []) or []
    now = time.time()
    fresh = [r for r in pool if now - float(r.get("ts") or 0) < REPORT_TTL]
    if len(fresh) != len(pool):
        db.set_setting(_POOL_KEY, fresh)
        try:
            db.log_event("idle_report_expired", {"dropped": len(pool) - len(fresh)})
        except Exception:
            pass
    return fresh


def consume_reports() -> list:
    pool = list_reports()
    if pool:
        db.set_setting(_POOL_KEY, [])
    return pool


def _restore_reports(reports: list) -> None:
    """汇报失败时塞回池（插到最前，保持原顺序）。"""
    pool = list_reports()
    db.set_setting(_POOL_KEY, (reports + pool)[-10:])


# ---------- 空闲哨兵 ----------

def _idle_ready() -> bool:
    if time.time() - _last_activity < IDLE_SEC:
        return False
    if not list_reports():
        return False
    try:
        from src.brain import chat

        if chat.ACTIVE:                       # 有活跃对话轮：等它说完
            return False
        from src.brain.tools import followup

        if followup.pending_question():       # 追问挂起中：用户可能要答，别抢话
            return False
    except Exception:
        return False
    return True


def _watchdog_loop() -> None:
    while True:
        time.sleep(_CHECK_SEC)
        try:
            if not _idle_ready():
                continue
            reports = consume_reports()       # 先消费防重入
            if not reports:
                continue
            touch()
            db.log_event("idle_report_fire", {"n": len(reports)})
            _submit(reports)
        except Exception as e:
            db.log_event("idle_err", {"e": f"{type(e).__name__}:{e}"[:140]})


def _submit(reports: list) -> None:
    import asyncio

    from src.brain.api.ws import _loop_ref

    loop = _loop_ref()
    if loop is None or loop.is_closed():
        _restore_reports(reports)
        db.log_event("idle_err", {"e": "事件循环不可用，报告塞回池"})
        return
    asyncio.run_coroutine_threadsafe(_do_report(reports), loop)


async def _do_report(reports: list) -> None:
    from src.brain import chat, media
    from src.brain.api.ws import hub

    dev = hub.first_online()
    paused = media.pause("主动汇报")          # 音乐让路（真暂停，进度保留）
    items = "；".join(r["text"] for r in reports)
    text = (
        f"[system] 用户已空闲超过 {IDLE_SEC:.0f} 秒没有新指令。"
        f"请主动、简洁地口语化汇报此前任务的结果（只汇报，不提问、不开新任务）：{items}。"
        + ("音乐已自动暂停给你让路，汇报完系统会自动恢复播放，你不用管音乐。" if paused else "")
    )
    try:
        await chat.run_turn(dev, text, "idle_report")
    except Exception as e:
        _restore_reports(reports)             # 汇报失败不丢结果
        db.log_event("idle_err", {"e": f"run_turn:{type(e).__name__}:{e}"[:140]})
    finally:
        if paused:
            media.resume()                    # 只恢复主动汇报暂停的（resume 内部有校验）


def start_watchdog() -> None:
    """服务启动时调用（server.py lifespan）。幂等。"""
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_watchdog_loop, name="idle-report", daemon=True).start()
    db.log_event("idle_watchdog_started", {"idle_sec": IDLE_SEC})
