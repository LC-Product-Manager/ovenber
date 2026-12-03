"""动态配置 + 事件审计（SQLite）。

动态层内容：模型接入 / 安全授权 / 值守规则 —— 管理窗口改，热生效，全部留痕。
API Key 只存 DPAPI 加密密文（src/common/crypto.py）。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

from src.common.paths import DB_PATH, ensure_dirs

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  data TEXT
);
-- 身份库（成员 = 称呼 + 人脸/声纹特征 + 档案）
CREATE TABLE IF NOT EXISTS identities(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  profile TEXT,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS face_features(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  identity_id TEXT NOT NULL,
  feature BLOB NOT NULL,
  quality REAL,
  version INTEGER NOT NULL,
  created_at REAL NOT NULL
);
-- 声纹特征（Step 3；结构与 face_features 同构，model 换档时 version+1 触发重录）
CREATE TABLE IF NOT EXISTS voice_features(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  identity_id TEXT NOT NULL,
  feature BLOB NOT NULL,
  quality REAL,
  version INTEGER NOT NULL,
  created_at REAL NOT NULL
);
-- per-user 记忆档案（聊过的偏好，Step 3 起在对话中积累）
CREATE TABLE IF NOT EXISTS user_profiles(
  identity_id TEXT PRIMARY KEY,
  profile TEXT,
  updated_at REAL NOT NULL
);
"""

# 安全默认值：整理只碰桌面/下载、清理只碰临时缓存、删除强制回收站、超限二次确认
DEFAULTS = {
    "security": {
        "organize_dirs": ["~/Desktop", "~/Downloads"],
        "organize_exclude": [".lnk", "desktop.ini", ".tmp"],
        "clean_targets": {"temp": True, "browser_cache": True, "thumbnails": True, "recycle_bin": False},
        "recycle_bin_always": True,
        "confirm_threshold_gb": 10,
    },
    "guard": {
        "mode": "home",  # home 在家 | away 外出布防 | night 夜间
        "notify": {"local_popup": True, "push": False},
        "dedup_minutes": 10,
    },
    # 外部能力 Key（DPAPI 加密存 value；bocha/serpapi 二选一即可用搜索）
    "capability_keys": {},
}


def _conn() -> sqlite3.Connection:
    ensure_dirs()
    c = sqlite3.connect(DB_PATH, check_same_thread=False)
    c.execute("PRAGMA journal_mode=WAL")
    return c


def init() -> None:
    with _lock:
        c = _conn()
        try:
            with c:
                c.executescript(SCHEMA)
                for k, v in DEFAULTS.items():
                    c.execute(
                        "INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES(?,?,?)",
                        (k, json.dumps(v, ensure_ascii=False), time.time()),
                    )
        finally:
            c.close()


def get_setting(key: str, default=None):
    with _lock:
        c = _conn()
        try:
            row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        finally:
            c.close()
    if row is None:
        return default
    try:
        return json.loads(row[0])
    except Exception:
        return default


def set_setting(key: str, value) -> None:
    with _lock:
        c = _conn()
        try:
            with c:
                c.execute(
                    "INSERT INTO settings(key, value, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (key, json.dumps(value, ensure_ascii=False), time.time()),
                )
        finally:
            c.close()


def log_event(kind: str, data: dict | None = None) -> None:
    with _lock:
        c = _conn()
        try:
            with c:
                c.execute(
                    "INSERT INTO events(ts, kind, data) VALUES(?,?,?)",
                    (time.time(), kind, json.dumps(data or {}, ensure_ascii=False)),
                )
        finally:
            c.close()
