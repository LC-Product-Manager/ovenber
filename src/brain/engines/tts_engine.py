# -*- coding: utf-8 -*-
"""TTS 引擎：本地 sherpa-onnx MeloTTS（首选）→ edge-tts 在线（备用）→ Windows SAPI（兜底）。

2026-12-10 延迟优化：edge-tts 实测一句短话合成 3~5s（微软在线服务，国内网络），
是语音对话延迟的最大头（LLM 首字仅 0.3~0.75s）。改用本地 sherpa-onnx VITS
（MeloTTS 中文模型，CPU 2 线程，首句 ~0.2-0.4s，零网络依赖）；
edge-tts 降为备用（本地模型缺失/失败时），SAPI 最后兜底（离线保底出声）。

输出：本地 = wav 字节（16bit 单声道 44.1kHz）；edge-tts = mp3 字节（24kHz）。
下游（感知端 miniaudio.decode）两种格式都认；调用方的 fmt 判断须放行 mp3/wav。
开关：db setting "tts_local"（默认 True），置 False 强制走 edge-tts（想要晓晓音色时）。
"""
from __future__ import annotations

import asyncio
import threading

STATE = {"state": "未上线", "note": "本地 MeloTTS + edge-tts 备用 + SAPI 兜底"}
VOICE = "zh-CN-XiaoxiaoNeural"  # edge-tts 备用音色：晓晓；备选 zh-CN-YunxiNeural（云希·男声）

_loop: asyncio.AbstractEventLoop | None = None
_tts = None                 # sherpa OfflineTts 单例（懒加载）
_tts_lock = threading.Lock()
_tts_failed = False


def _tts_dir():
    from src.common.paths import MODELS_DIR

    return MODELS_DIR / "tts" / "vits-melo-tts-zh_en"


def _ascii_mirror(d):
    """把模型文件镜像到纯 ASCII 目录后返回镜像路径。

    2026-12-10 实锤：sherpa-onnx 的 C++ 层（kaldifst 读 rule_fsts、ifstream 读 lexicon）
    打不开中文路径（E:\\gongju\\探索项目\\...），与 ASR sentencepiece 同病同药。
    幂等：目标已存在且大小一致就跳过。找不到 ASCII 目录时原样返回（上层加载失败自会降级）。"""
    import os
    import shutil
    import tempfile
    from pathlib import Path

    base = None
    for c in (tempfile.gettempdir(), os.environ.get("ProgramData", r"C:\ProgramData"), r"C:\Windows\Temp"):
        if c and c.isascii():
            try:
                b = os.path.join(c, "xiaozhuo-ascii", "tts-melo")
                os.makedirs(b, exist_ok=True)
                base = Path(b)
                break
            except Exception:
                continue
    if base is None:
        return d
    files = ("model.onnx", "lexicon.txt", "tokens.txt",
             "date.fst", "number.fst", "phone.fst", "new_heteronym.fst")
    try:
        for f in files:
            s, t = d / f, base / f
            if s.exists() and (not t.exists() or t.stat().st_size != s.stat().st_size):
                shutil.copyfile(s, t)
    except Exception:
        return d
    return base


def get_local_tts():
    """懒加载本地 MeloTTS。模型缺失/加载失败返回 None（调用方降级 edge-tts）。"""
    global _tts, _tts_failed
    with _tts_lock:
        if _tts is not None or _tts_failed:
            return _tts
        d = _tts_dir()
        model = d / "model.onnx"
        if not model.exists():
            _tts_failed = True
            STATE.update({"state": "本地模型缺失", "note": "models/tts/vits-melo-tts-zh_en 未就绪，走 edge-tts"})
            return None
        try:
            import sherpa_onnx

            m = _ascii_mirror(d)   # 中文路径免疫：实际加载走 ASCII 镜像目录
            # 文本归一化规则（数字/日期/电话读法），模型包自带，存在则挂上
            fsts = [str(m / f) for f in ("date.fst", "number.fst", "phone.fst", "new_heteronym.fst")
                    if (m / f).exists()]
            cfg = sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                        model=str(m / "model.onnx"),
                        lexicon=str(m / "lexicon.txt"),
                        tokens=str(m / "tokens.txt"),
                    ),
                    num_threads=8,   # 2026-12-10 实测：2线程短句0.49s / 4线程0.39s / 8线程0.23s，取8
                    provider="cpu",
                    debug=False,
                ),
                max_num_sentences=1,     # 逐句合成，首句最快出声
                rule_fsts=",".join(fsts),
            )
            _tts = sherpa_onnx.OfflineTts(cfg)
            # 预热一句：首次 generate 有图优化开销，别留给用户第一句话
            try:
                _tts.generate("预热", sid=0, speed=1.0)
            except Exception:
                pass
            STATE.update({"state": "已上线", "note": "sherpa-onnx MeloTTS（本地）+ edge-tts 备用"})
            return _tts
        except Exception as e:
            _tts_failed = True
            STATE.update({"state": "本地加载失败", "note": f"{type(e).__name__}: {e}"[:80]})
            return None


def _local_enabled() -> bool:
    try:
        from src.brain import db

        return bool(db.get_setting("tts_local", True))
    except Exception:
        return True


def get_speed() -> float:
    """全局语速（db setting tts_speed，默认 1.0，范围 0.5~2.0）。"""
    try:
        from src.brain import db

        return max(0.5, min(float(db.get_setting("tts_speed", 1.0)), 2.0))
    except Exception:
        return 1.0


def set_speed(v: float) -> float:
    """设置全局语速，返回夹到合法范围后的实际值。"""
    from src.brain import db

    v = max(0.5, min(float(v), 2.0))
    db.set_setting("tts_speed", round(v, 2))
    return round(v, 2)


def _synth_local(text: str):
    """本地合成 → ("wav", bytes)；不可用返回 None。"""
    if not _local_enabled():
        return None
    tts = get_local_tts()
    if tts is None:
        return None
    try:
        import io
        import wave as _w

        import numpy as np

        audio = tts.generate(text, sid=0, speed=get_speed())
        if not audio.samples:
            return None
        pcm = (np.clip(np.asarray(audio.samples), -1.0, 1.0) * 32767).astype(np.int16)
        bio = io.BytesIO()
        with _w.open(bio, "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(audio.sample_rate)
            f.writeframes(pcm.tobytes())
        return "wav", bio.getvalue()
    except Exception:
        return None


def _ensure_loop() -> asyncio.AbstractEventLoop:
    """edge-tts 在工作线程被调用；独立事件循环（懒建）"""
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
        import threading

        threading.Thread(target=_loop.run_forever, daemon=True).start()
    return _loop


async def _synth_edge(text: str) -> bytes:
    import edge_tts

    # 语速跟随全局设置（edge-tts 用百分比 rate，如 +20%）
    rate = f"{int(round((get_speed() - 1.0) * 100)):+d}%"
    com = edge_tts.Communicate(text, VOICE, rate=rate)
    buf = b""
    async for chunk in com.stream():
        if chunk["type"] == "audio":
            buf += chunk["data"]
    return buf


def synth(text: str) -> tuple[str, bytes]:
    """文本 → ("wav"|"mp3", bytes)。本地优先；edge-tts 备用；SAPI 兜底（返回零字节，本机直出声）。"""
    r = _synth_local(text)
    if r:
        return r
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
        STATE.update({"state": "SAPI兜底", "note": "本地TTS与edge-tts均不可用，已切 Windows 本地语音"})
        return "sapi", b""
    except Exception:
        STATE.update({"state": "异常", "note": "本地TTS、edge-tts 与 SAPI 均不可用"})
        return "none", b""


# ---------- 播放包络（2026-12-08 桌宠光环动效数据源；现已被感知端实时电平替代，保留兼容） ----------

_ENVELOPE_FPS = 20  # 每秒 20 帧，配合 requestAnimationFrame 足够顺滑


def envelope(data: bytes, fps: int = _ENVELOPE_FPS, sample_rate: int = 24000) -> tuple[list[float], float]:
    """音频字节（mp3/wav）→ (逐帧 RMS 包络 0~1 列表, 时长秒)。解码失败返回 ([], 0.0)。"""
    try:
        import miniaudio

        dec = miniaudio.decode(
            data, nchannels=1, sample_rate=sample_rate,
            output_format=miniaudio.SampleFormat.SIGNED16,
        )
        samples = dec.samples
        n = len(samples)
        if not n:
            return [], 0.0
        hop = max(1, sample_rate // fps)
        raw: list[float] = []
        for i in range(0, n, hop):
            seg = samples[i:i + hop]
            acc = 0
            for s in seg:
                acc += s * s
            raw.append((acc / len(seg)) ** 0.5 if seg else 0.0)
        peak = max(raw) if raw else 0
        env = [min(1.0, r / peak) for r in raw] if peak else []
        return env, n / sample_rate
    except Exception:
        return [], 0.0
