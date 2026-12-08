"""TTS 引擎：edge-tts 免费在线合成（默认）+ Windows SAPI 本地兜底。

输出 mp3 字节（24kHz 单声道），由感知端 miniaudio 解码播放。
"""
from __future__ import annotations

import asyncio

STATE = {"state": "未上线", "note": "edge-tts 免费在线 + SAPI 兜底"}
VOICE = "zh-CN-XiaoxiaoNeural"  # 晓晓；备选 zh-CN-YunxiNeural（云希·男声）

_loop: asyncio.AbstractEventLoop | None = None


def _ensure_loop() -> asyncio.AbstractEventLoop:
    """TTS 在工作线程被调用；独立事件循环（懒建）"""
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
        import threading

        threading.Thread(target=_loop.run_forever, daemon=True).start()
        STATE.update({"state": "已上线", "note": f"edge-tts · {VOICE}（免费在线）"})
    return _loop


async def _synth_edge(text: str) -> bytes:
    import edge_tts

    com = edge_tts.Communicate(text, VOICE)
    buf = b""
    async for chunk in com.stream():
        if chunk["type"] == "audio":
            buf += chunk["data"]
    return buf


def synth(text: str) -> tuple[str, bytes]:
    """文本 → ("mp3", bytes)。edge-tts 失败时 SAPI 兜底（本地直接出声，返回零字节）"""
    try:
        loop = _ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(_synth_edge(text), loop)
        data = fut.result(timeout=15)
        if data:
            return "mp3", data
    except Exception:
        pass
    # 兜底：Windows SAPI（离线可用；在脑端机器上直接出声）
    try:
        import pyttsx3

        eng = pyttsx3.init()
        eng.setProperty("rate", 180)
        eng.say(text)
        eng.runAndWait()
        STATE.update({"state": "SAPI兜底", "note": "edge-tts 不可达，已切 Windows 本地语音（检查网络）"})
        return "sapi", b""
    except Exception:
        STATE.update({"state": "异常", "note": "edge-tts 与 SAPI 均不可用"})
        return "none", b""


# ---------- 播放包络（2026-12-08 桌宠光环动效数据源） ----------

_ENVELOPE_FPS = 20  # 每秒 20 帧，配合 requestAnimationFrame 足够顺滑


def envelope(data: bytes, fps: int = _ENVELOPE_FPS) -> tuple[list[float], float]:
    """mp3 字节 → (逐帧 RMS 包络 0~1 列表, 时长秒)。

    感知端按原速播放，因此大脑离线预计算的包络时间轴与实际出声天然对齐；
    解码失败返回 ([], 0.0)，调用方跳过动效即可，不影响对话链路。
    """
    try:
        import miniaudio

        dec = miniaudio.decode(
            data, nchannels=1, sample_rate=24000,
            output_format=miniaudio.SampleFormat.SIGNED16,
        )
        samples = dec.samples
        n = len(samples)
        if not n:
            return [], 0.0
        hop = max(1, 24000 // fps)
        raw: list[float] = []
        for i in range(0, n, hop):
            seg = samples[i:i + hop]
            acc = 0
            for s in seg:
                acc += s * s
            raw.append((acc / len(seg)) ** 0.5 if seg else 0.0)
        peak = max(raw) or 1.0
        env = [min(1.0, r / peak) for r in raw]
        return env, n / 24000.0
    except Exception:
        return [], 0.0
