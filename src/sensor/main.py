"""感知端进程 —— 未来整体搬去树莓派的部分，本文件不写任何 PC 专属假设。

Phase 0：与大脑建立 WebSocket 事件总线 + 心跳保活（本文件主体）
Phase 1：AudioPipeline（VAD→切段→speech_event）、
         VisionPipeline（人脸小图→face_event）逐个点亮

用法：
  python -m src.sensor.main             # 常驻运行（start.ps1 启动）
  python -m src.sensor.main --selftest  # 连通性自检：连大脑→心跳→退出
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time

from src.common import protocol
from src.common.config import Config


class SensorApp:
    """感知端主对象：持有 ws 发送能力，供各管线线程安全发事件。"""

    def __init__(self, ws, loop: asyncio.AbstractEventLoop, device_id: str, camera: str, ptt_key: str, wake_enabled: bool = True):
        self.ws = ws
        self.loop = loop
        self.device_id = device_id
        from src.sensor.vision import VisionPipeline
        from src.sensor.audio import AudioPipeline

        self.vision = VisionPipeline(device_id, self.send_event, camera)
        self.audio = AudioPipeline(self, ptt_key, wake_enabled=wake_enabled)

    def send_event(self, type_: str, data: dict) -> None:
        """任意线程可调：把事件安全投递到 ws 发送协程"""
        msg = protocol.make(type_, self.device_id, data)
        try:
            asyncio.run_coroutine_threadsafe(self.ws.send(json.dumps(msg, ensure_ascii=False)), self.loop)
        except Exception:
            pass  # 断线期间由外层重连逻辑兜底


class AudioPipelineStub:
    """占位（真实实现在 src/sensor/audio.py，由 SensorApp 持有）"""


async def _serve_once(selftest: bool) -> int:
    cfg = Config()
    device_id = str(cfg.get("device.name", "sensor-01"))
    url = str(cfg.get("sensor.brain_url"))
    hb_sec = int(cfg.get("sensor.heartbeat_sec", 5))
    if "device_id=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}device_id={device_id}"
    print(f"[感知端] device_id={device_id} -> {url}")

    import websockets

    try:
        # 2026-12-10 无声歌排查：max_size 默认 1MB，整首音乐 base64 后 5~19MB 必被 1009 拒收，
        # 连接被关、重连后消息永久丢失且零报错（本地曲库播放从未真正出过声）。调大至 32MB。
        async with websockets.connect(url, open_timeout=10, max_size=32 * 1024 * 1024) as ws:
            # 首次心跳 + 等回包（连通性验证）
            t0 = time.time()
            await ws.send(json.dumps(protocol.make(protocol.HEARTBEAT, device_id, {"boot": True})))
            reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            rtt = round((time.time() - t0) * 1000)
            if reply.get("type") != protocol.HEARTBEAT:
                print(f"[感知端] 大脑回包异常: {reply}")
                return 1
            print(f"[感知端] 大脑连接成功，心跳往返 {rtt} ms（协议 v{reply.get('v')}）")
            if selftest:
                return 0

            # —— 常驻模式：心跳保活 + 监听大脑下发 ——
            loop = asyncio.get_running_loop()
            wake_on = bool(cfg.get("sensor.wake_enabled", True))
            app = SensorApp(
                ws, loop, device_id,
                str(cfg.get("device.camera", "auto")),
                str(cfg.get("sensor.ptt_key", "f9")),
                wake_enabled=wake_on,
            )
            app.vision.start()   # 视觉管线（Step 1）
            app.audio.start()    # 音频管线（Step 2）
            key_hint = str(cfg.get("sensor.ptt_key", "f9")).upper()
            if wake_on:
                print(f"[感知端] 语音就绪：待机中，说「小弟」唤醒；或按住 {key_hint} 说话；Esc 停播报")
            else:
                print(f"[感知端] 语音就绪（唤醒词关）：按住 {key_hint} 说话，松开识别；Esc 停止播报")
            recv_task = asyncio.create_task(_recv_loop(ws, app))
            try:
                hb = 0
                while True:
                    await ws.send(json.dumps(protocol.make(protocol.HEARTBEAT, device_id, {
                        "vision": app.vision.status,
                        "audio": app.audio.status,
                    })))
                    hb += 1
                    if hb % 24 == 0:
                        print(f"[感知端] 运行中 · vision={app.vision.status} audio={app.audio.status}")
                    await asyncio.sleep(hb_sec)
            finally:
                app.vision.stop()
                app.audio.stop()
                recv_task.cancel()
        return 1  # 连接正常关闭（大脑退出）
    except KeyboardInterrupt:
        print("\n[感知端] 收到退出信号")
        return 0
    except Exception as e:
        print(f"[感知端] 连接失败：{type(e).__name__}: {e}")
        return 1


async def _recv_loop(ws, app: "SensorApp") -> None:
    """监听大脑下发：识别结果回显 / TTS 播放 / 停播"""
    try:
        while True:
            msg = json.loads(await ws.recv())
            t = msg.get("type", "?")
            d = msg.get("data") or {}
            if t == protocol.ASR_RESULT:
                print(f"[感知端] 你说: {d.get('text','')}（{d.get('asr_ms','?')}ms）")
            elif t == protocol.TTS_PLAY:
                app.audio.on_tts_play(d)
            elif t == protocol.TTS_STOP:
                app.audio.stop_playback()
                print("[感知端] 播报已停止（打断）")
            elif t == protocol.TTS_PAUSE:
                app.audio.pause_playback()      # T4b：音乐让路（进度保留）
            elif t == protocol.TTS_RESUME:
                app.audio.resume_playback()
            elif t == protocol.VISION_CONTROL:
                act = str(d.get("action") or "status")
                if act == "guard":
                    app.vision.set_guard_armed(bool(d.get("armed")))
                    print(f"[感知端] 值守布防={bool(d.get('armed'))}（摄像头{'常开' if d.get('armed') else '回按需'}）")
                else:
                    r = app.vision.control(act, float(d.get("seconds") or 60))
                    print(f"[感知端] 摄像头指令 {act} → {'开' if r.get('on') else '关'}")
            elif t != protocol.HEARTBEAT:
                print(f"[感知端] <- 大脑事件: {t} {str(d)[:80]}")
    except asyncio.CancelledError:
        pass
    except Exception as e:
        # 2026-12-10：不再静默吞——recv 链异常必须可见（上次静默坑了一整天：1009 大消息拒收无声无息）
        print(f"[感知端] !! 下发消息处理链异常：{type(e).__name__}: {e}（连接将自动重连，但当前未播的消息已丢失）")


async def run(selftest: bool) -> int:
    while True:
        code = await _serve_once(selftest)
        if selftest or code == 0:
            return code
        print("[感知端] 5 秒后重连 ...")
        await asyncio.sleep(5)


def main() -> None:
    ap = argparse.ArgumentParser(description="小桌感知端（未来搬去树莓派）")
    ap.add_argument("--selftest", action="store_true", help="连通性自检后退出")
    args = ap.parse_args()
    sys.exit(asyncio.run(run(args.selftest)))


if __name__ == "__main__":
    main()
