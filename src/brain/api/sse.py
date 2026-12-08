"""SSE 事件通道 · 大脑 → 桌宠悬浮窗 / 控制台页 的实时推送（2026-12-08）。

GET /api/events  (text/event-stream)
事件类型：
- tts_start  {seq, env[], dur, text}   小桌开始说话（env=逐帧音量包络 0~1）
- tts_stop   {}                        播报被打断/结束
- wake       {kw}                      唤醒词命中（桌宠光球闪亮）
- pet_config {enabled}                 桌宠开关被修改（配置页改 → 悬浮窗即时生效）

设计：每客户端一条 asyncio.Queue（上限 64，满则丢最旧），广播同步投递，
SSE 生成器 15 秒无事件发 `: ping` 保活。大脑单进程部署，无跨 worker 顾虑。
"""
from __future__ import annotations

import asyncio
import json
import time

from fastapi.responses import StreamingResponse

_clients: set[asyncio.Queue] = set()


def broadcast(type_: str, data: dict | None = None) -> int:
    """同步广播一条事件给所有在线 SSE 客户端；返回送达数（满队列丢最旧保最新）。"""
    msg = {"type": type_, "data": data or {}, "ts": round(time.time(), 3)}
    n = 0
    for q in list(_clients):
        try:
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(msg)
            n += 1
        except Exception:
            pass
    return n


def online() -> int:
    return len(_clients)


async def _event_stream(q: asyncio.Queue):
    _clients.add(q)
    try:
        yield "retry: 3000\n\n"                       # 断线 3 秒重连
        yield f"data: {json.dumps({'type': 'hello', 'data': {}, 'ts': round(time.time(), 3)})}\n\n"
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=15.0)
            except asyncio.TimeoutError:
                yield ": ping\n\n"                    # 注释行保活，不触发前端
                continue
            yield f"data: {json.dumps(msg, ensure_ascii=False)}\n\n"
    finally:
        _clients.discard(q)


async def events_endpoint():
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    return StreamingResponse(
        _event_stream(q),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
