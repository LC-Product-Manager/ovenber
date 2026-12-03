"""人脸引擎：YuNet 检测 + SFace 识别（OpenCV Zoo 官方组合，纯 CPU 实时）。

架构约定：
- 阈值体系（SFace cosine，OpenCV 官方 match 阈值 0.363）：
    sim >= 0.363  确认同人
    0.30 ~ 0.363  疑似（UI 显示低置信，等下一条确认）
    < 0.30        陌生人
- 单例加载（模型只读一次内存）；线程安全（detect/embed 无状态、库读走 SQLite 锁）
- 后期升级：换 insightface buffalo_l（ArcFace R50）时只需替换本文件实现，
  上层 API 与数据库不变（旧特征带版本号，识别时自动跳过、提示重新注册）
"""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid

import cv2
import numpy as np

from src.common.paths import MODELS_DIR, cv2_model_load

# 协议特征版本：换识别模型时 +1，旧特征视为不兼容（提示重新注册）
FEATURE_VERSION = 1

CONFIRM_SIM = 0.363   # SFace 官方 COSINE match 阈值
SUSPECT_SIM = 0.30    # 低于此值直接陌生人


class FaceEngine:
    _inst: "FaceEngine | None" = None
    _lock = threading.Lock()

    @classmethod
    def instance(cls) -> "FaceEngine":
        with cls._lock:
            if cls._inst is None:
                cls._inst = cls()
            return cls._inst

    def __init__(self) -> None:
        yunet = MODELS_DIR / "face" / "yunet.onnx"
        sface = MODELS_DIR / "face" / "sface.onnx"
        if not yunet.exists() or not sface.exists():
            raise FileNotFoundError("模型缺失: models/face/ 下需要 yunet.onnx 与 sface.onnx")
        self._det = cv2_model_load(cv2.FaceDetectorYN.create, yunet, "", (320, 320), 0.6)
        self._rec = cv2_model_load(cv2.FaceRecognizerSF.create, sface, "")
        self._db_lock = threading.Lock()

    # ---------- 检测 ----------

    def detect_largest(self, bgr: np.ndarray) -> tuple[np.ndarray, float] | None:
        """返回 (face行(1,15) [x,y,w,h,landmarks*10,score], score) 或 None"""
        h, w = bgr.shape[:2]
        self._det.setInputSize((w, h))
        _, faces = self._det.detect(bgr)
        if faces is None or len(faces) == 0:
            return None
        areas = faces[:, 2] * faces[:, 3]
        i = int(np.argmax(areas))
        return np.asarray([faces[i]]), float(faces[i][-1])

    # ---------- 特征 ----------

    def embed(self, bgr: np.ndarray, face_row: np.ndarray) -> np.ndarray | None:
        """对齐+提取 128 维特征（输入：整帧或裁剪帧 + detect 输出的 face 行）"""
        try:
            aligned = self._rec.alignCrop(bgr, face_row)
            feat = self._rec.feature(aligned)  # (1,128) float32
            return np.ascontiguousarray(feat[0])
        except cv2.error:
            return None

    def embed_crop(self, bgr_crop: np.ndarray) -> tuple[np.ndarray, float] | None:
        """感知端发来的裁剪人脸图：内部再检测一次 → 对齐 → 特征"""
        r = self.detect_largest(bgr_crop)
        if r is None:
            return None
        face_row, score = r
        f = self.embed(bgr_crop, face_row)
        if f is None:
            return None
        return f, score

    # ---------- 库读写 ----------

    @staticmethod
    def _sim(a: np.ndarray, b: np.ndarray) -> float:
        """cosine（SFace 特征已归一化，点积即相似度）"""
        return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))

    def add_feature(self, identity_id: str, feat: np.ndarray, score: float = 0.0) -> int:
        """入库一条特征，返回该成员当前特征总数"""
        from src.brain import db

        with self._db_lock:
            c: sqlite3.Connection = db._conn()
            try:
                with c:
                    c.execute(
                        "INSERT INTO face_features(identity_id, feature, quality, version, created_at)"
                        " VALUES(?,?,?,?,?)",
                        (identity_id, feat.tobytes(), score, FEATURE_VERSION, time.time()),
                    )
                    n = c.execute(
                        "SELECT COUNT(*) FROM face_features WHERE identity_id=?", (identity_id,)
                    ).fetchone()[0]
            finally:
                c.close()
        return n

    def identify(self, feat: np.ndarray) -> dict:
        """与全库比对。verdict: confirmed | suspect | stranger"""
        from src.brain import db

        best = {"hit": False, "identity_id": "", "name": "", "sim": 0.0, "verdict": "stranger"}
        with self._db_lock:
            c: sqlite3.Connection = db._conn()
            try:
                rows = c.execute(
                    "SELECT f.feature, f.version, i.id, i.name FROM face_features f "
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
                f2 = np.frombuffer(raw, dtype=np.float32)
            except Exception:
                continue
            sim = self._sim(feat, f2)
            if sim > best["sim"]:
                best.update({"sim": round(sim, 4), "identity_id": iid, "name": name})
        if best["sim"] >= CONFIRM_SIM:
            best["hit"] = True
            best["verdict"] = "confirmed"
        elif best["sim"] >= SUSPECT_SIM:
            best["verdict"] = "suspect"
        return best


def new_identity_id() -> str:
    return uuid.uuid4().hex[:10]
