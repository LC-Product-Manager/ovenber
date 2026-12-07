"""大脑进程入口。

启动：python -m uvicorn src.brain.server:app --host 127.0.0.1 --port 8100
（日常请用 start.ps1）
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse

from src.common.paths import WEB_DIR, enforce_model_cache, ensure_dirs

enforce_model_cache()  # 必须先于任何模型库 import：模型一律落项目 models/
ensure_dirs()

from src.brain import db
from src.brain.api import routes
from src.brain.api.ws import device_endpoint
from src.common import protocol


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    db.log_event("brain_start", {"protocol": protocol.VERSION})

    # 预热 ASR 模型（后台线程：首次语音不再等加载）
    import threading

    def _warm():
        try:
            from src.brain.engines import asr_engine

            asr_engine.get_model()
            db.log_event("asr_warmed", {"state": asr_engine.STATE.get("state")})
        except Exception as e:
            asr_engine.STATE.update({"state": "异常", "note": f"{type(e).__name__}（torch/模型未就绪）"})
            db.log_event("asr_warm_failed", {"error": str(e)[:120]})

    threading.Thread(target=_warm, daemon=True).start()

    # 自我修改：重启归来时的收尾（把 restarting 置 completed / 汇报文本备好）
    try:
        from src.brain import code_task

        report = code_task.startup_check()
        if report:
            db.log_event("code_startup_report", {"text": report[:200]})
    except Exception as e:
        db.log_event("code_startup_error", {"error": f"{type(e).__name__}: {e}"[:160]})

    # MCP 桥接（后台线程：服务器握手慢时不拖累健康检查）+ 技能注册
    def _mcp_boot():
        try:
            from src.brain import mcp_client

            summary = mcp_client.startup()
            db.log_event("mcp_boot", {"summary": summary})
        except Exception as e:
            db.log_event("mcp_boot_failed", {"e": f"{type(e).__name__}: {e}"[:160]})

    threading.Thread(target=_mcp_boot, daemon=True).start()
    try:
        from src.brain import skills

        skills.register_tools()
        db.log_event("skills_boot", {"n": len(skills.catalog())})
    except Exception as e:
        db.log_event("skills_boot_failed", {"e": f"{type(e).__name__}: {e}"[:160]})

    # 任务监控线程（60s 心跳：停滞检测 + 主动 TTS 提醒）+ 记上次未播报的任务结论
    try:
        from src.brain import task_manager

        task_manager.wake_monitor()
    except Exception as e:
        db.log_event("task_monitor_failed", {"e": f"{type(e).__name__}: {e}"[:160]})

    # 长期记忆：重启恢复对话历史（前端续接，不再清空）
    try:
        from src.brain import chat as _chat

        _chat.restore_chat_log()
        db.log_event("chat_history_restored", {"rows": len(_chat.chat_log())})
    except Exception as e:
        db.log_event("chat_restore_failed", {"e": f"{type(e).__name__}: {e}"[:160]})

    yield
    try:
        from src.brain import mcp_client

        mcp_client.shutdown()
    except Exception:
        pass
    db.log_event("brain_stop", {})


app = FastAPI(title="xiaozhuo-brain", version="0.1.0", lifespan=lifespan)
app.include_router(routes.router)
app.add_api_websocket_route("/ws/device", device_endpoint)


@app.get("/", include_in_schema=False)
def console_page():
    """管理控制台（单文件页面，浏览器直接打开）"""
    return FileResponse(str(WEB_DIR / "index.html"))
