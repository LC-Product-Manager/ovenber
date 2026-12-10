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
CREATE INDEX IF NOT EXISTS idx_events_kind_ts ON events(kind, ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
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
-- 长期记忆（2026-12-07）：跨会话记住的事实/偏好/安排，绑定说话人，可查可删可改
CREATE TABLE IF NOT EXISTS memories(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  identity_id TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT 'fact',
  name TEXT DEFAULT '',
  content TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  hits INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_memories_ident ON memories(identity_id);
CREATE INDEX IF NOT EXISTS idx_memories_cat ON memories(category);
-- 记忆墓碑（2026-12-09）：删除留痕，30 分钟内拦截同内容被 LLM 自动记回（防"删了又长回来"）
CREATE TABLE IF NOT EXISTS memory_tombstones(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  identity_id TEXT DEFAULT '',
  name TEXT DEFAULT '',
  content TEXT DEFAULT '',
  content_hash TEXT NOT NULL,
  del_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tomb_ts ON memory_tombstones(del_ts);
-- 对话记录持久化（2026-12-07）：重启后前端续接历史（内存 ring 仅保 200 条热数据）
CREATE TABLE IF NOT EXISTS chat_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  role TEXT NOT NULL,
  text TEXT NOT NULL,
  source TEXT DEFAULT '',
  speaker TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_chat_ts ON chat_messages(ts);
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


_PRUNE_RETAIN_DAYS = 7        # events 审计保留 7 天（识别流每秒一条，不修剪会无限膨胀）
_PRUNE_INTERVAL_SEC = 6 * 3600
_CHAT_KEEP_ROWS = 5000        # 对话持久化保留量（超量裁旧，SQLite 轻量）
_last_prune = 0.0


def _maybe_prune(c: sqlite3.Connection, now: float) -> int:
    """懒修剪：距上次≥6h 才执行，返回删除行数。"""
    global _last_prune
    if now - _last_prune < _PRUNE_INTERVAL_SEC:
        return 0
    _last_prune = now
    cur = c.execute("DELETE FROM events WHERE ts < ?", (now - _PRUNE_RETAIN_DAYS * 86400,))
    n = cur.rowcount or 0
    try:
        top = c.execute("SELECT MAX(id) FROM chat_messages").fetchone()
        if top and top[0] and top[0] > _CHAT_KEEP_ROWS:
            cur2 = c.execute("DELETE FROM chat_messages WHERE id <= ?", (top[0] - _CHAT_KEEP_ROWS,))
            n += cur2.rowcount or 0
    except Exception:
        pass
    return n


def log_event(kind: str, data: dict | None = None) -> None:
    now = time.time()
    with _lock:
        c = _conn()
        try:
            with c:
                c.execute(
                    "INSERT INTO events(ts, kind, data) VALUES(?,?,?)",
                    (now, kind, json.dumps(data or {}, ensure_ascii=False)),
                )
                _maybe_prune(c, now)
        finally:
            c.close()


# ---------- 对话持久化（2026-12-07）：重启后前端续接历史 ----------
# id 走 DB 自增（单调、跨重启稳定），内存 ring 与 DB 同源

def add_chat_message(role: str, text: str, source: str = "", speaker: str = "") -> int | None:
    """写入一条对话记录，返回 DB id（失败返回 None，由调用方降级为内存 id）。"""
    try:
        with _lock:
            c = _conn()
            try:
                with c:
                    cur = c.execute(
                        "INSERT INTO chat_messages(ts, role, text, source, speaker) VALUES(?,?,?,?,?)",
                        (time.time(), role, text, source, speaker),
                    )
                    return int(cur.lastrowid)
            finally:
                c.close()
    except Exception:
        return None


def load_chat_messages(n: int = 200) -> list[dict]:
    """取最近 n 条（时间升序返回，格式与 chat._LOG 元素一致）。"""
    try:
        with _lock:
            c = _conn()
            try:
                rows = c.execute(
                    "SELECT id, ts, role, text, source, speaker FROM chat_messages "
                    "ORDER BY id DESC LIMIT ?",
                    (int(n),),
                ).fetchall()
            finally:
                c.close()
        return [
            {"id": r[0], "ts": r[1], "role": r[2], "text": r[3], "source": r[4], "speaker": r[5]}
            for r in reversed(rows)
        ]
    except Exception:
        return []


def clear_chat_messages() -> None:
    try:
        with _lock:
            c = _conn()
            try:
                with c:
                    c.execute("DELETE FROM chat_messages")
            finally:
                c.close()
    except Exception:
        pass
