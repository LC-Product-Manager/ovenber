"""WebSocket 事件总线 · 设备接入管理。

一个大脑，多端挂载（桌宠壳 / 摄像头 / 树莓派…），device_id 区分。
Phase 0：心跳保活 + 事件审计；Phase 1 各管线在此订阅 speech_event / face_event。
"""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import WebSocket, WebSocketDisconnect

from src.brain import db
from src.common import protocol


class DeviceHub:
    def __init__(self) -> None:
        self._devices: dict[str, dict] = {}

    def register(self, device_id: str, ws: WebSocket) -> None:
        self._devices[device_id] = {"ws": ws, "last_seen": time.time(), "st": {}}

    def touch(self, device_id: str, status: dict | None = None) -> None:
        d = self._devices.get(device_id)
        if d:
            d["last_seen"] = time.time()
            if status:
                d["st"] = status

    def unregister(self, device_id: str) -> None:
        self._devices.pop(device_id, None)

    async def send_to(self, device_id: str, message: dict) -> bool:
        """向指定设备发消息（对话服务用它推 TTS）"""
        d = self._devices.get(device_id)
        if not d:
            return False
        await d["ws"].send_text(json.dumps(message, ensure_ascii=False))
        return True

    def first_online(self) -> str | None:
        now = time.time()
        for k, v in self._devices.items():
            if now - v["last_seen"] < 15:
                return k
        return None

    def summary(self) -> list:
        now = time.time()
        return [
            {
                "device_id": k,
                "online": (now - v["last_seen"]) < 15,
                "last_seen": time.strftime("%H:%M:%S", time.localtime(v["last_seen"])),
                "st": v.get("st") or {},
            }
            for k, v in self._devices.items()
        ]


hub = DeviceHub()

_LOOP = None


def _loop_ref():
    """启动时抓取 uvicorn 主循环（工具层同步代码借它发消息用）"""
    return _LOOP


from src.brain.api import routes as _routes  # noqa: E402  仅注册时导入，避免环

# 注册采集订阅：注册中的成员直接从感知端人像流采特征（不占用浏览器摄像头）
CAPTURE = {
    "identity_id": None,     # 正在采集的成员；None = 无活动订阅
    "count": 0, "last_ts": 0.0, "last_det": 0.0,
    "min_det": 0.65,         # 检测分门槛（防模糊脸入库）
    "interval": 1.5,         # 最小采集间隔（秒）
    "max": 5,                # 自动停止张数
}


async def _handle_speech(device_id: str, data: dict) -> None:
    """语音段 → [ASR ∥ 声纹] → 双模融合 → 对话轮（Step 3 起含声纹身份）"""
    import asyncio as _aio
    import base64 as _b64

    from src.brain import chat as _chat
    from src.brain import db as _db
    from src.brain.engines import asr_engine
    from src.brain.engines import voiceprint_engine as _vpe

    b64 = data.get("audio_b64") or ""
    if not b64:
        return
    try:
        wav = _b64.b64decode(b64)
    except Exception:
        return

    # —— 并联：ASR 与声纹同时跑，回来后融合 ——
    text_ms = await _aio.to_thread(asr_engine.transcribe, wav)

    vp_res: dict = {}
    try:
        vp_eng = _vpe.VoiceprintEngine.instance()
        r = await _aio.to_thread(vp_eng.embed_wav, wav)
        if r:
            emb, dur = r
            vp_res = vp_eng.identify(emb)
            vp_res["_dur"] = dur
            _db.log_event("voiceprint_result", {
                "verdict": vp_res.get("verdict"), "name": vp_res.get("name"),
                "sim": vp_res.get("sim"), "dur": dur,
            })
    except FileNotFoundError:
        pass  # 模型缺失时静默降级（模块状态页可见）
    except Exception as e:
        _db.log_event("voiceprint_error", {"error": str(e)[:100]})

    # —— 双模融合：说话人以声纹优先（人可能背对镜头），人像作旁证 ——
    from src.brain.api.routes import VISION_STATE

    face_p = (VISION_STATE or {}).get("person") or {}
    face_name = face_p.get("name") if face_p.get("verdict") == "confirmed" else ""
    spk: dict = {}
    if vp_res.get("verdict") == "confirmed":
        spk = {"name": vp_res["name"], "identity_id": vp_res["identity_id"],
               "by": "voice", "sim": vp_res["sim"],
               "face_agree": bool(face_name == vp_res["name"])}
    elif vp_res.get("verdict") == "suspect":
        if face_name:
            spk = {"name": face_name, "identity_id": face_p.get("identity_id"),
                   "by": "face", "sim": face_p.get("similarity")}
        else:
            spk = {"name": vp_res.get("name") or "", "by": "suspect", "sim": vp_res.get("sim")}
    elif vp_res:
        if face_name:
            spk = {"name": face_name, "identity_id": face_p.get("identity_id"),
                   "by": "face", "sim": face_p.get("similarity")}
        else:
            spk = {"name": "", "by": "stranger"}
    else:
        if face_name:
            spk = {"name": face_name, "identity_id": face_p.get("identity_id"),
                   "by": "face", "sim": face_p.get("similarity")}
        else:
            spk = {"name": "", "by": "unknown"}

    text, asr_ms = text_ms
    await hub.send_to(
        device_id,
        protocol.make(protocol.ASR_RESULT, "brain", {
            "text": text, "asr_ms": asr_ms,
            "speaker": {"name": spk.get("name"), "by": spk.get("by"), "sim": spk.get("sim")},
        }),
    )
    _db.log_event("asr_result", {
        "device": device_id, "ms": asr_ms, "text": text[:80],
        "speaker": spk.get("name"), "by": spk.get("by"),
    })
    print(f"[大脑] ASR({asr_ms}ms): {text} | 说话人={spk.get('name') or '陌生人'}（{spk.get('by')}）")

    # 会话内当前说话人（chat 与身份页会读）
    import time as _t

    VISION_STATE["speaker"] = {**spk, "ts": _t.time()}

    if not text:
        from src.brain.engines import tts_engine

        fmt, d = await _aio.to_thread(tts_engine.synth, "抱歉，我没太听清，可以再说一次吗？")
        if fmt in ("mp3", "wav") and d:
            await hub.send_to(device_id, protocol.make(
                protocol.TTS_PLAY, "brain",
                {"seq": 1, "fmt": fmt, "audio_b64": _b64.b64encode(d).decode("ascii"),
                 "text": "抱歉，我没太听清，可以再说一次吗？"}))
        return
    await _chat.run_turn(device_id, text, "voice", speaker=spk)


async def _guard_check(device_id: str, person: dict | None) -> dict | None:
    """值守引擎插桩：face_event 后判定（home/未启用时零负担直退）"""
    try:
        from src.brain import guard as _guard

        return _guard.on_face(person)
    except Exception as e:
        db.log_event("guard_error", {"e": str(e)[:80]})
        return None


async def _guard_publish(alert: dict | None) -> None:
    """告警事件 → 语音播报（voice_alert 打开时）"""
    if not alert:
        return
    print(f"[值守] {alert.get('level')}: {alert.get('msg')}")
    try:
        g = db.get_setting("guard") or {}
        if not (g.get("voice_alert", True)):
            return
        import asyncio as _aio
        import base64 as _b64

        from src.brain.engines import tts_engine

        dev = hub.first_online()
        if not dev:
            return
        fmt, d = await _aio.to_thread(tts_engine.synth, alert.get("msg", ""))
        if fmt in ("mp3", "wav") and d:
            await hub.send_to(dev, protocol.make(
                protocol.TTS_PLAY, "brain",
                {"seq": 2, "fmt": fmt, "audio_b64": _b64.b64encode(d).decode("ascii"),
                 "text": alert.get("msg", "")},
            ))
    except Exception as e:
        db.log_event("guard_say_error", {"e": str(e)[:80]})


async def _handle_face_event(device_id: str, data: dict) -> None:
    """face_event：感知端发来的『裁剪人脸小图 + 位置』→ 提特征 → 全库比对 → 广播 + 更新在镜状态。
    铁律：只在内存/日志处理，不落盘任何图像。"""
    import base64
    import time as _time

    import cv2
    import numpy as np

    from src.brain.api.routes import VISION_STATE
    from src.brain.engines.face_engine import FaceEngine

    VISION_STATE["camera"] = {
        "device_id": device_id,
        "online": True,
        "ts": _time.time(),
    }
    b64 = data.get("face_b64") or ""
    if not b64:
        # 无人脸心跳帧：清空在镜人物 + 值守引擎重置在场计时
        if VISION_STATE.get("person"):
            VISION_STATE["person"] = None
            db.log_event("person_left", {"device_id": device_id})
        _guard_publish(await _guard_check(device_id, None))
        return
    try:
        raw = base64.b64decode(b64.split(",", 1)[-1])
        img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        return
    if img is None:
        return
    try:
        eng = FaceEngine.instance()
    except FileNotFoundError:
        db.log_event("face_engine_missing", {"device_id": device_id})
        return
    r = eng.embed_crop(img)
    if r is None:
        return
    feat, det_score = r
    res = eng.identify(feat)
    person = {
        "name": res["name"] if res["verdict"] != "stranger" else "陌生人",
        "identity_id": res["identity_id"],
        "similarity": res["sim"],
        "verdict": res["verdict"],
        "detect_score": round(det_score, 3),
        "ts": _time.time(),
    }
    VISION_STATE["person"] = person
    VISION_STATE["last_event_ts"] = _time.time()

    # 值守引擎判定（返回告警事件时由广播协程播报，不阻塞识别链路）
    _guard_publish(await _guard_check(device_id, person))

    # 预览图（内存，不落盘）：降采样给管理窗口实时预览
    try:
        pv = img
        if pv.shape[1] > 240:
            s = 240 / pv.shape[1]
            pv = cv2.resize(pv, None, fx=s, fy=s)
        ok, buf = cv2.imencode(".jpg", pv, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if ok:
            VISION_STATE["preview_b64"] = base64.b64encode(buf).decode("ascii")
            VISION_STATE["preview_ts"] = _time.time()
    except Exception:
        pass

    # 注册采集：对订阅中的成员，检测分达标即自动入库（受间隔与上限约束）
    now = _time.time()
    sub = CAPTURE.get("identity_id")
    det_raw = float(data.get("det") or det_score)
    if sub and det_raw >= CAPTURE["min_det"] and now - CAPTURE["last_ts"] >= CAPTURE["interval"]:
        n = eng.add_feature(sub, feat, float(det_score))
        CAPTURE.update({"count": n, "last_ts": now, "last_det": round(float(det_score), 3)})
        db.log_event("face_captured_stream", {"identity": sub, "det": round(float(det_score), 3), "total": n})
        if n >= CAPTURE["max"]:
            CAPTURE["identity_id"] = None
            db.log_event("capture_auto_stop", {"identity": sub, "total": n})

    db.log_event(
        "face_recognized",
        {"device_id": device_id, "det": person["detect_score"],
         "name": person["name"], "sim": person["similarity"], "verdict": person["verdict"]},
    )


async def device_endpoint(ws: WebSocket):
    """端点：/ws/device?device_id=xxx —— 感知端只发事件+特征，不发原始流"""
    global _LOOP

    device_id = ws.query_params.get("device_id", "unknown")
    await ws.accept()
    try:
        _LOOP = _LOOP or asyncio.get_running_loop()
    except Exception as e:
        # 2026-12-08 实锤教训：这里曾因缺 import asyncio 抛 NameError 被吞，_LOOP 永远 None，
        # 导致所有工具线程跨循环投递（_ensure_camera/sync_send 等）瞬间失败。失败必须留痕。
        db.log_event("loop_set_fail", {"error": f"{type(e).__name__}: {e}", "loop": bool(_LOOP)})
    hub.register(device_id, ws)
    db.log_event("device_connected", {"device_id": device_id})
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            t = msg.get("type", "")
            if t == protocol.HEARTBEAT:
                hub.touch(device_id, msg.get("data") or None)
                await ws.send_text(json.dumps(protocol.make(protocol.HEARTBEAT, "brain"), ensure_ascii=False))
            elif t == protocol.FACE_EVENT:
                await _handle_face_event(device_id, msg.get("data") or {})
            elif t == protocol.SPEECH_EVENT:
                import asyncio as _aio

                _aio.get_running_loop().create_task(_handle_speech(device_id, msg.get("data") or {}))
            elif t == protocol.WAKE_EVENT:
                # 唤醒词命中：感知端已本地应答「哎，我在」；大脑记录事件，
                # 用户随后的语音段走 speech_event 正常对话（感知端 VAD 自动收音已开启）。
                d = msg.get("data") or {}
                if d.get("barge"):
                    # 2026-12-10 P0：播放中被唤醒打断——媒体已由感知端秒停，
                    # 这里标记暂停态（答完先问是否继续放的数据底座）
                    from src.brain import media

                    st = media.mark_paused("用户唤醒")
                    db.log_event("barge_in", {"device_id": device_id, "stopped": st.get("name", "")})
                    print(f"[大脑] 唤醒打断：媒体已停（{st.get('name') or '无'}），收音中")
                db.log_event("wake_event", {"device_id": device_id, "kw": d.get("keyword", ""),
                                            "barge": bool(d.get("barge"))})
                print("[大脑] 唤醒词命中，感知端已应答，等用户说话")
                try:
                    from src.brain.api.sse import broadcast

                    broadcast("wake", {"kw": d.get("keyword", ""), "barge": bool(d.get("barge"))})
                except Exception:
                    pass
            elif t == protocol.AUDIO_LEVEL:
                # 感知端实时播放电平 → SSE（桌宠光球波纹可视化；30Hz 小包直传）
                try:
                    from src.brain.api.sse import broadcast

                    broadcast("level", {"v": (msg.get("data") or {}).get("v", 0.0)})
                except Exception:
                    pass
            elif t == protocol.INTERRUPT:
                from src.brain import chat as _chat

                _chat.interrupt(device_id)
                # 2026-12-10 P0：F9/Esc/barge 打断都走这里——媒体若在播一并标记暂停
                # （barge 已在 WAKE_EVENT 分支标记过，mark_paused 幂等）
                try:
                    from src.brain import media

                    media.mark_paused("用户打断")
                except Exception:
                    pass
                await ws.send_text(json.dumps(protocol.make(protocol.TTS_STOP, "brain"), ensure_ascii=False))
                try:
                    from src.brain.api.sse import broadcast

                    broadcast("tts_stop", {})
                except Exception:
                    pass
            elif t == protocol.ASR_RESULT:
                pass
            else:
                data = msg.get("data") or {}
                db.log_event(
                    f"bus_{t}",
                    {
                        "device_id": msg.get("device_id"),
                        "keys": list(data.keys()) if isinstance(data, dict) else [],
                    },
                )
    except WebSocketDisconnect:
        pass
    finally:
        hub.unregister(device_id)
        db.log_event("device_disconnected", {"device_id": device_id})
