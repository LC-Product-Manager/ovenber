"""路径纪律（迁移友好的核心）：
- 一切定位以项目根为基准，禁止绝对盘符 → 换机零成本
- 模型强制落 models/ → 防止默认缓存写进用户目录，换机丢模型
"""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = PROJECT_ROOT / "src"
MODELS_DIR = PROJECT_ROOT / "models"
DATA_DIR = PROJECT_ROOT / "data"
CONFIG_DIR = PROJECT_ROOT / "config"
WEB_DIR = SRC_DIR / "web"
RUN_DIR = DATA_DIR / "run"
LOGS_DIR = DATA_DIR / "logs"
DB_PATH = DATA_DIR / "brain.db"


def ensure_dirs() -> None:
    for d in (MODELS_DIR, DATA_DIR, RUN_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def enforce_model_cache() -> None:
    """必须在 import 任何模型库之前调用。
    把常见模型库的缓存根强制重定向到项目内 models/，
    保证『项目目录 = 完整自包含』，拷走即用、离线可装。
    """
    hf = MODELS_DIR / "hf_home"
    for key, val in (
        ("HF_HOME", hf),
        ("HF_HUB_CACHE", hf / "hub"),
        ("MODELSCOPE_CACHE", MODELS_DIR / "modelscope"),
        ("TORCH_HOME", MODELS_DIR / "torch"),
        ("XDG_CACHE_HOME", MODELS_DIR / "xdg"),
    ):
        os.environ[key] = str(val)  # 覆盖式设置：不让用户目录缓存劫持模型


# ---------- Windows 中文路径兼容（OpenCV DNN 等用 ANSI API 的库） ----------

def windows_short_path(path) -> str:
    """转 8.3 短路径（ASCII），供打不开非 ASCII 路径的原生库使用；失败返回原路径"""
    p = str(path)
    if os.name != "nt":
        return p
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(600)
        n = ctypes.windll.kernel32.GetShortPathNameW(p, buf, 600)
        if n > 0 and buf.value.isascii():
            return buf.value
    except Exception:
        pass
    return p


def cv2_model_load(loader, model_path, *args, **kwargs):
    """OpenCV 模型加载兼容包装：短路径优先，chdir 到模型目录兜底。
    loader 为形如 cv2.FaceDetectorYN.create 的可调用对象（第一个参数是文件路径）。"""
    p = Path(model_path)
    try:
        return loader(windows_short_path(p), *args, **kwargs)
    except Exception:
        cwd = os.getcwd()
        os.chdir(p.parent)
        try:
            return loader(p.name, *args, **kwargs)
        finally:
            os.chdir(cwd)
