"""ASR 引擎：FunASR SenseVoice-Small（本地识别，音频绝不出网）。

懒加载单例：首次调用才载入模型（~1GB 显存/内存），启动时由 server.py 预热线程触发。
输出经 rich_transcription_postprocess 清洗（剥语言/情感标签），自带标点。
Windows 中文路径兼容：sentencepiece 的 C++ 层打不开非 ASCII 路径（E盘 8.3 可能关闭），
加载前将分词文件复制到 ASCII 临时路径（%TEMP% 为中文用户名时自动降级 ProgramData）。
"""
from __future__ import annotations

import threading

from src.common.paths import MODELS_DIR

STATE = {"state": "未加载", "note": "SenseVoice-Small 本地识别"}

_model = None
_lock = threading.Lock()


def _local_snapshot() -> str | None:
    """找本地已下载的 SenseVoice 快照目录（避免重复联网）"""
    root = MODELS_DIR / "modelscope" / "models" / "iic--SenseVoiceSmall" / "snapshots"
    if not root.exists():
        return None
    for cfg in sorted(root.glob("*/config.yaml")):
        return str(cfg.parent)
    return None


def _ascii_base() -> str:
    """选一个纯 ASCII 的可写目录（临时文件用）"""
    import os
    import tempfile

    cand = [tempfile.gettempdir(), os.environ.get("ProgramData", "C:\\ProgramData"), "C:\\Windows\\Temp"]
    for c in cand:
        if c and c.isascii():
            d = os.path.join(c, "xiaozhuo-ascii")
            try:
                os.makedirs(d, exist_ok=True)
                return d
            except Exception:
                continue
    return "."


def _patch_sentencepiece_unicode() -> None:
    """funasr 的 sentencepiece 用 C++ narrow fopen 打不开中文路径：
    把 bpe 文件反射到 ASCII 路径再交给原加载器（幂等，可重复调用）。"""
    import hashlib
    import os
    import shutil

    import funasr.tokenizer.sentencepiece_tokenizer as fsp

    # 兼容不同版本类名（1.4.x: SentencepiecesTokenizer；旧版: SentencePieceTokenizer）
    cls = getattr(fsp, "SentencepiecesTokenizer", None) or getattr(fsp, "SentencePieceTokenizer", None)
    if cls is None or getattr(cls._build_sentence_piece_processor, "_xz_patched", False):
        return
    orig = cls._build_sentence_piece_processor

    def patched(self):
        p = getattr(self, "bpemodel", None)
        if p and not str(p).isascii() and os.path.exists(p):
            h = hashlib.md5(str(p).encode("utf-8", "ignore")).hexdigest()[:12]
            dst = os.path.join(_ascii_base(), h + ".bpe.model")
            if not os.path.exists(dst):
                shutil.copyfile(p, dst)
            self.bpemodel = dst
        return orig(self)

    patched._xz_patched = True
    cls._build_sentence_piece_processor = patched


def get_model():
    global _model
    with _lock:
        if _model is not None:
            return _model
        STATE.update({"state": "加载中", "note": "正在加载 SenseVoice-Small"})
        import torch
        from funasr import AutoModel

        _patch_sentencepiece_unicode()
        device = "cuda:0" if torch.cuda.is_available() else "cpu"
        path = _local_snapshot() or "iic/SenseVoiceSmall"
        try:
            model = AutoModel(
                model=path,
                vad_model="fsmn-vad",           # 切换内置 VAD：裁掉首尾静音
                vad_kwargs={"max_single_segment_time": 30000},
                device=device,
                disable_update=True,
            )
        except Exception:
            # VAD 模型缺失/加载失败时降级为裸识别（PTT 场景仍可用）
            model = AutoModel(model=path, device=device, disable_update=True)
        _model = model
        STATE.update({"state": "已加载", "note": f"SenseVoice-Small · {device}"})
        return _model


def transcribe(wav_bytes: bytes) -> tuple[str, float]:
    """wav 字节 → (文本, 耗时秒)。线程安全（内部有锁——模型单实例）"""
    import io
    import time as _t

    import numpy as np
    import wave as _w

    t0 = _t.time()
    m = get_model()
    try:
        with _w.open(io.BytesIO(wav_bytes), "rb") as f:
            frames = f.readframes(f.getnframes())
            nch, sw, sr = f.getnchannels(), f.getsampwidth(), f.getframerate()
    except _w.Error:
        return "", 0.0
    if sw != 2:  # 只接受 16bit
        raise ValueError(f"不支持采样宽度 {sw}")
    data = np.frombuffer(frames, dtype=np.int16)
    if nch > 1:
        data = data.reshape(-1, nch).mean(axis=1).astype(np.int16)
    if sr != 16000:  # 线性降采样到 16k（感知端固定 16k，此为兜底）
        import math

        step = sr / 16000.0
        n_out = int(len(data) / step)
        data = data[[int(i * step) for i in range(n_out)]]
    # FunASR 支持 ndarray；float32 归一化输入
    audio = data.astype(np.float32) / 32768.0
    res = m.generate(
        input=audio,
        cache={},
        language="auto",
        use_itn=True,
        batch_size_s=60,
        merge_vad=True,
        merge_length_s=15,
    )
    from funasr.utils.postprocess_utils import rich_transcription_postprocess

    text = rich_transcription_postprocess(res[0]["text"]) if res else ""
    # 剥离情感/表情符号残留（SenseVoice 偶发输出 emoji）
    text = "".join(ch for ch in text if not (0x1F000 <= ord(ch) <= 0x1FAFF) and ch not in "✀-➿︀-﹏")
    return text.strip(), round(_t.time() - t0, 3)
