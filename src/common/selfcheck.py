"""环境自检：python -m src.common.selfcheck
（setup.ps1 安装完自动跑；平时排障也可手动跑，退出码 0=通过）
"""
from __future__ import annotations

import importlib
import platform
import subprocess
import sys
import time


def main() -> int:
    all_ok = True

    def line(name: str, good: bool, detail: str = "", critical: bool = True):
        nonlocal all_ok
        if critical and not good:
            all_ok = False
        mark = "OK " if good else "FAIL"
        print(f"  [{mark}] {name:<22} {detail}")

    print("== xiaozhuo-agent 环境自检 ==")

    # 1) 目录纪律
    try:
        from src.common.paths import DB_PATH, DATA_DIR, MODELS_DIR, ensure_dirs

        ensure_dirs()
        line("目录结构", MODELS_DIR.exists() and DATA_DIR.exists(), f"models/ data/ 就绪，DB={DB_PATH.name}")
    except Exception as e:
        line("目录结构", False, str(e)[:70])

    # 2) Python 版本
    v = sys.version_info[:2]
    line("Python 版本", (3, 10) <= v < (3, 13), f"{platform.python_version()}（推荐 3.10~3.12）")

    # 3) 配置加载
    try:
        from src.common.config import Config

        cfg = Config()
        line(
            "配置加载",
            True,
            f"tier={cfg.get('quality_tier')} port={cfg.get('brain.port')} device={cfg.get('device.name')}",
        )
    except Exception as e:
        line("配置加载", False, str(e)[:70])

    # 4) SQLite 动态配置 + 审计
    try:
        from src.brain import db

        db.init()
        db.set_setting("selfcheck", {"t": time.time()})
        assert db.get_setting("selfcheck")["t"] > 0
        line("SQLite 动态配置", True, "settings/events 表可读写")
    except Exception as e:
        line("SQLite 动态配置", False, str(e)[:70])

    # 5) DPAPI 密钥加密
    try:
        from src.common.crypto import mask, protect, unprotect

        s = protect("hello-xiaozhuo")
        assert unprotect(s) == "hello-xiaozhuo" and "•" in mask("sk-abcdef12345678")
        line("DPAPI 密钥加密", True, "绑机加密可用（换机后重填 Key）")
    except Exception as e:
        line("DPAPI 密钥加密", False, str(e)[:70])

    # 6) GPU（非关键项：没有也能 CPU 跑）
    try:
        smi = __import__("shutil").which("nvidia-smi")
        out = subprocess.run(
            [smi, "--query-gpu=name,memory.total,compute_cap", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=8,
        )
        parts = [p.strip() for p in out.stdout.strip().splitlines()[0].split(",")]
        line("NVIDIA GPU", True, f"{parts[0]} · {parts[1]} · compute {parts[2]}", critical=False)
    except Exception:
        line("NVIDIA GPU", False, "未检测到（CPU 模式可用）", critical=False)

    # 7) 基础依赖
    for m in ("fastapi", "uvicorn", "websockets", "yaml", "psutil", "requests"):
        try:
            importlib.import_module(m)
            line(f"依赖 {m}", True)
        except Exception:
            line(f"依赖 {m}", False, "未安装 → 运行 setup.ps1")

    print()
    print("自检通过，可以 start.ps1" if all_ok else "存在问题，请处理上面 FAIL 项")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
