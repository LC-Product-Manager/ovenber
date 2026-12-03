"""声纹引擎：CAMPPlus（3D-Speaker，Apache-2.0，vendored 架构 + 本地权重）。

流程：16k 音频 → torchaudio Kaldi fbank(80维) → CAMPPlus → 192 维声纹向量
阈值体系（cosine，参考 3D-Speaker 官方 speaker-verification 配置 yesOrno_thr=0.31）：
    sim >= 0.31  确认同人
    0.22 ~ 0.31  疑似
    < 0.22       非同人

与 face_engine 同构：单例、线程安全、特征版本号、质量分入库；换模型只改本文件。
"""
from __future__ import annotations

import threading

import numpy as np

from src.common.paths import MODELS_DIR

STATE = {"state": "未加载", "note": "CAMPPlus · 声纹识别（192 维向量）"}

FEATURE_VERSION = 1          # 声纹特征版本：换声纹模型时 +1（旧特征作废需重录）
CONFIRM_SIM = 0.31           # 3D-Speaker 官方阈值（cam++ sv zh-cn 16k common）
SUSPECT_SIM = 0.22
MIN_SEC = 1.5                # 短于此的音频不给判定（太短声纹不稳）

_model = None
_lock = threading.Lock()


class VoiceprintEngine:
    _inst: "VoiceprintEngine | None" = None
    _cls_lock = threading.Lock()

    @classmethod
    def instance(cls) -> "VoiceprintEngine":
        with cls._cls_lock:
            if cls._inst is None:
                cls._inst = cls()
            return cls._inst

    def __init__(self) -> None:
        weight = MODELS_DIR / "voice" / "campplus.bin"
        if not weight.exists():
            raise FileNotFoundError("模型缺失: models/voice/campplus.bin")
        import torch

        from src.brain.engines.vendors.DTDNN import CAMPPlus

        net = CAMPPlus(feat_dim=80, embedding_size=192)
        state = torch.load(str(weight), map_location="cpu", weights_only=True)
        net.load_state_dict(state)
        net.eval()
        self._net = net
        self._torch = torch
        STATE.update({"state": "已上线", "note": "CAMPPlus · CPU · 192 维（3D-Speaker）"})

    # ---------- 特征 ----------

    def embed_wav(self, wav_bytes: bytes) -> tuple[np.ndarray, float] | None:
        """wav 字节 → (192维向量, 时长秒)。音频质量不足返回 None"""
        import io
        import wave as w

        try:
            with w.open(io.BytesIO(wav_bytes), "rb") as f:
                n, sr = f.getnframes(), f.getframerate()
                sw, nch = f.getsampwidth(), f.getnchannels()
                raw = f.readframes(n)
        except Exception:
            return None
        if sw != 2 or sr != 16000:
            return None          # 管线约定 16k/16bit，此处不做重采样
        data = np.frombuffer(raw, dtype=np.int16)
        if nch > 1:
            data = data.reshape(-1, nch).mean(axis=1).astype(np.int16)
        dur = len(data) / sr
        if dur < MIN_SEC:
            return None
        feat = self._fbank(data, sr)
        if feat is None:
            return None
        with self._torch.no_grad():
            emb = self._net.forward(
                self._torch.tensor(feat, dtype=self._torch.float32).unsqueeze(0)
            ).squeeze(0).numpy()
        emb = emb / (np.linalg.norm(emb) + 1e-9)
        return emb.astype(np.float32), round(dur, 2)

    @staticmethod
    def _fbank(pcm: np.ndarray, sr: int) -> np.ndarray | None:
        """Kaldi fbank 80 维（与 3D-Speaker 练训一致）。"""
        try:
            import torch
            from torchaudio.compliance import kaldi

            t = torch.tensor(pcm.astype(np.float32) / 32768.0).unsqueeze(0)
            fb = kaldi.fbank(
                t, num_mel_bins=80, sample_frequency=sr,
                frame_length=25, frame_shift=10, dither=0,
            )
            return fb.numpy()
        except Exception:
            return None

    # ---------- 库比对（与 face_engine.identify 同构） ----------

    @staticmethod
    def _sim(a: np.ndarray, b: np.ndarray) -> float:
        return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))  # 已归一化，点积即cos

    def identify(self, emb: np.ndarray) -> dict:
        """与全库比对。verdict: confirmed | suspect | stranger"""
        from src.brain import db

        import sqlite3

        best = {"hit": False, "identity_id": "", "name": "", "sim": 0.0, "verdict": "stranger"}
        c: sqlite3.Connection = db._conn()
        try:
            rows = c.execute(
                "SELECT f.feature, f.version, i.id, i.name FROM voice_features f "
                "JOIN identities i ON i.id = f.identity_id"
            ).fetchall()
        finally:
            c.close()
        if not rows:
            return best
        for raw, ver, iid, name in rows:
            if ver != FEATURE_VERSION:
                continue
            try:
                e2 = np.frombuffer(raw, dtype=np.float32)
            except Exception:
                continue
            sim = self._sim(emb, e2)
            if sim > best["sim"]:
                best.update({"sim": round(sim, 4), "identity_id": iid, "name": name})
        if best["sim"] >= CONFIRM_SIM:
            best["hit"] = True
            best["verdict"] = "confirmed"
        elif best["sim"] >= SUSPECT_SIM:
            best["verdict"] = "suspect"
        return best

    def add_feature(self, identity_id: str, emb: np.ndarray, dur: float = 0.0) -> int:
        """入库一条声纹，返回该成员声纹总数"""
        from src.brain import db

        import time as _t

        with _lock:
            c = db._conn()
            try:
                with c:
                    c.execute(
                        "INSERT INTO voice_features(identity_id, feature, quality, version, created_at)"
                        " VALUES(?,?,?,?,?)",
                        (identity_id, emb.tobytes(), dur, FEATURE_VERSION, _t.time()),
                    )
                    n = c.execute(
                        "SELECT COUNT(*) FROM voice_features WHERE identity_id=?", (identity_id,)
                    ).fetchone()[0]
            finally:
                c.close()
        return n
