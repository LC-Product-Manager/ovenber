"""静态配置（config.yaml）。

动态配置（模型接入 / 安全授权 / 值守规则）存 SQLite，管理窗口可视化改、热生效，
见 src/brain/db.py。本文件只管『装机时定、很少动』的静态项。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import yaml

from src.common.paths import CONFIG_DIR

DEFAULTS = {
    "device": {"name": "laptop-01", "audio": "auto", "camera": "auto"},
    "quality_tier": "laptop-4gb",  # laptop-4gb | desktop-32gb | custom
    "brain": {"host": "127.0.0.1", "port": 8100, "token": ""},
    "sensor": {"brain_url": "", "sample_rate": 16000, "heartbeat_sec": 5, "ptt_key": "f9"},
}


def _merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict):
            d = dst.setdefault(k, {})
            if isinstance(d, dict):
                _merge(d, v)
            else:
                dst[k] = v
        else:
            dst.setdefault(k, v)


class Config:
    """首次使用时自动从模板复制 config.yaml；读取值并补齐默认值。"""

    def __init__(self, path: Path | None = None):
        self.path = path or (CONFIG_DIR / "config.yaml")
        if not self.path.exists():
            example = CONFIG_DIR / "config.example.yaml"
            if example.exists():
                shutil.copy(example, self.path)
        self.data: dict = {}
        if self.path.exists():
            with open(self.path, encoding="utf-8") as f:
                self.data = yaml.safe_load(f) or {}
        _merge(self.data, DEFAULTS)
        # brain_url 留空 → 按 brain 段派生（0.0.0.0 对本机感知端仍走回环）
        if not self.data["sensor"].get("brain_url"):
            b = self.data["brain"]
            host = "127.0.0.1" if b["host"] in ("0.0.0.0", "") else b["host"]
            self.data["sensor"]["brain_url"] = f"ws://{host}:{b['port']}/ws/device"

    def get(self, dotted: str, default=None):
        cur: object = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur
