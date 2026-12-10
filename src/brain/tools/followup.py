# -*- coding: utf-8 -*-
"""追问超时自动推进（2026-12-10 P1/T4 · 换歌流收口）。

场景：换歌时小桌问「想听什么类型的」，用户可能不答（走开了/在想/懒得说）。
协议（用户拍板）：8 秒无回应 → 系统注入指令 → LLM 按用户偏好记忆自动推荐并执行，
不再傻傻等着，也不再问第二遍。

机制：
    ask_followup 工具挂起定时器（LLM 问追问话术的同一轮调用）
    ├─ 用户在 timeout 内答话 → run_turn 开头 cancel() → 追问被正常回答接管
    └─ 超时 → _fire() 经 ws 事件循环注入一条 [system] 轮 → LLM 自行决定执行

竞态保护：cancel 与 _fire 共用一把锁；_fire 触发时先原子检查挂起态，
已被取消/已被新追问顶替 → 直接空转，绝不重复注入。
"""
from __future__ import annotations

import threading
import time

from src.brain import db
from src.brain.tools.registry import register

_lock = threading.Lock()
_cur: dict | None = None     # {question, device_id, deadline, timer}


def cancel(reason: str = "") -> bool:
    """取消挂起的追问（新对话轮开始时由 run_turn 调用）。返回是否真有在挂的。"""
    global _cur
    with _lock:
        st, _cur = _cur, None
    if st:
        try:
            st["timer"].cancel()
        except Exception:
            pass
        db.log_event("followup_cancel", {"q": st["question"][:60], "reason": reason})
        return True
    return False


def pending_question() -> str | None:
    with _lock:
        return _cur["question"] if _cur else None


def _fire(question: str, device_id: str | None, timeout: float) -> None:
    """定时器到点：仅当挂起态仍是自己时才注入（cancel/顶替后空转）。"""
    global _cur
    with _lock:
        if _cur is None or _cur.get("deadline", 0) > time.time():
            return                      # 已被取消或被新追问顶替
        _cur = None
    db.log_event("followup_timeout", {"q": question[:60], "timeout": timeout})
    try:
        import asyncio

        from src.brain.api.ws import _loop_ref
        from src.brain.chat import run_turn

        loop = _loop_ref()
        if loop is None or loop.is_closed():
            db.log_event("followup_err", {"e": "事件循环不可用，超时推荐跳过"})
            return
        text = (f"[system] 你 {timeout:.0f} 秒前追问用户「{question}」，用户没有回应。"
                f"按对话优先协议自行决定，不要再追问：结合用户偏好记忆（音乐口味等）"
                f"直接选一首合适的歌执行（netease_music action=play），"
                f"播完用一句话告知你选了什么、为什么选它。")
        asyncio.run_coroutine_threadsafe(run_turn(device_id, text, "followup_timeout"), loop)
    except Exception as e:
        db.log_event("followup_err", {"e": f"{type(e).__name__}:{e}"[:120]})


def _tool_ask_followup(question: str = "", timeout: float = 8.0) -> dict:
    q = (question or "").strip()
    if not q:
        return {"ok": False, "error": "question 必填（你要问用户的那句原话）"}
    try:
        timeout = max(3.0, min(float(timeout or 8.0), 60.0))
    except (TypeError, ValueError):
        timeout = 8.0
    cancel("新追问顶替")
    from src.brain.api.ws import hub

    dev = hub.first_online()
    t = threading.Timer(timeout, _fire, args=(q, dev, timeout))
    t.daemon = True
    global _cur
    with _lock:
        _cur = {"question": q, "device_id": dev, "deadline": time.time() + timeout, "timer": t}
    t.start()
    db.log_event("followup_set", {"q": q[:60], "timeout": timeout})
    return {"ok": True, "result": (
        f"已挂起追问「{q}」（{timeout:.0f} 秒倒计时）。本轮到此为止：只把追问话术说给用户，"
        f"禁止同轮再调任何执行类工具（尤其禁止不等回答就直接播歌/下载）——"
        f"用户答话计时自动作废由对话接管；超时系统会注入指令让你按偏好自动决定。")}


register(
    "ask_followup",
    "追问用户并挂起等待（2026-12-10 T4）：你问完问题后调它启动倒计时，timeout 秒内用户没回应，"
    "系统自动注入指令让你按用户偏好自行决定并执行（如换歌问口味没答→自动推荐一首播）。"
    "铁律：调用后本轮立即收尾（只说追问话术），同轮绝不再调其他工具抢跑执行——等了才算追问；"
    "必须在说追问话术的同一轮调用，question 填你问的那句原话；用户一答话计时自动作废。"
    "只在「需要用户补充信息才能继续」时用（换歌问口味/二选一确认），普通闲聊提问不用。",
    {"question": "你追问用户的那句原话（必填）",
     "timeout": "等待秒数，默认 8，范围 3-60"},
    _tool_ask_followup, dangerous=False, timeout=10,
)
