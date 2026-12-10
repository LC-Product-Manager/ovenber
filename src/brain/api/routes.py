"""HTTP 管理 API：状态 / 模型接入 / 安全授权 / 身份库 / 值守（Phase 0 骨架范围）。
仅本地监听时无需鉴权；部署到 0.0.0.0 时在 config.yaml 配 token（Phase 2 实装校验）。
"""
from __future__ import annotations

import platform
import shutil
import subprocess
import time
import uuid
from typing import List, Optional

import psutil
import requests
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from src.brain import db
from src.brain.api.ws import hub
from src.common import protocol
from src.common.config import Config
from src.common.crypto import mask, protect, unprotect

router = APIRouter()
_START = time.time()
_cfg = Config()

APP_VERSION = "0.1.0"

MODULE_NOTES = {
    "face": "Phase 1 · Step 1（SCRFD+ArcFace 人脸）",
    "asr": "Phase 1 · Step 2（SenseVoice 本地）",
    "tts": "Phase 1 · Step 2（edge-tts 免费档）",
    "voiceprint": "Phase 1 · Step 3（CAM++ 声纹）",
    "agent_tools": "Phase 1 · Step 4~6（音乐/故事/找人/整理/清理）",
}


# ---------- 状态 ----------

def _gpu_info() -> dict:
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            out = subprocess.run(
                [smi, "--query-gpu=name,memory.total,driver_version,compute_cap", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=8,
            )
            if out.returncode == 0 and out.stdout.strip():
                parts = [p.strip() for p in out.stdout.strip().splitlines()[0].split(",")]
                vram = 0
                try:
                    vram = int(parts[1].split()[0])
                except Exception:
                    pass
                return {
                    "available": True,
                    "name": parts[0],
                    "vram_mb": vram,
                    "driver": parts[2] if len(parts) > 2 else "",
                    "compute_cap": parts[3] if len(parts) > 3 else "",
                }
        except Exception:
            pass
    return {"available": False}


@router.get("/api/health")
def health():
    return {"status": "ok", "ts": round(time.time(), 3)}


def _face_module_state() -> dict:
    """人脸模块状态：尝试实例化（单例，首次加载后零开销）"""
    try:
        from src.brain.engines.face_engine import FaceEngine

        FaceEngine.instance()
        return {"state": "已上线", "note": "YuNet 检测 + SFace 识别（本地 CPU 实时）· 成员注册见身份库页"}
    except FileNotFoundError:
        return {"state": "模型缺失", "note": "models/face/ 不完整（yunet.onnx / sface.onnx）"}
    except Exception as e:
        return {"state": "未上线", "note": f"{MODULE_NOTES['face']}（{type(e).__name__}）"}


@router.get("/api/status")
def status():
    providers = db.get_setting("model_providers", [])
    mem = psutil.virtual_memory()
    return {
        "app": "xiaozhuo-brain",
        "title": "小桌 Agent · 大脑",
        "version": APP_VERSION,
        "protocol": protocol.VERSION,
        "uptime_sec": round(time.time() - _START),
        "tier": _cfg.get("quality_tier"),
        "device": _cfg.get("device.name"),
        "system": {
            "python": platform.python_version(),
            "os": platform.platform(),
            "cpu_percent": psutil.cpu_percent(interval=0.3),
            "cpu_cores": psutil.cpu_count(logical=True),
            "mem_total_gb": round(mem.total / 1024 ** 3, 1),
            "mem_used_pct": mem.percent,
        },
        "gpu": _gpu_info(),
        "modules": {
            "face": _face_module_state(),
            "asr": _asr_state(),
            "tts": _tts_state(),
            "voiceprint": _vp_state(),
            "llm": {
                "state": "已配置" if any(p.get("enabled") for p in providers) else "未配置",
                "note": f"已接入 {len(providers)} 个模型（API Key 管理窗口填写）",
            },
            "agent_tools": {"state": "未上线", "note": MODULE_NOTES["agent_tools"]},
        },
        "devices": hub.summary(),
        "reserved": "对话引擎整体替换档已预埋（audio-in→audio-out，Phase 4 全双工）",
    }


# ---------- 开机自启（2026-12-07 桌宠常驻；启动文件夹快捷方式方案） ----------


@router.get("/api/autostart")
def autostart_status():
    from src.brain import autostart as _as

    return {"enabled": _as.autostart_get()}


@router.put("/api/autostart")
def autostart_toggle(b: dict):
    from src.brain import autostart as _as
    from src.common.paths import PROJECT_ROOT

    enabled = bool(b.get("enabled"))
    ok, note = _as.autostart_set(enabled, str(PROJECT_ROOT))
    if not ok:
        raise HTTPException(500, note)
    db.log_event("autostart_changed", {"enabled": enabled, "note": note[:80]})
    return {"ok": True, "enabled": enabled, "note": note}


# ---------- 桌宠 · 桌面悬浮窗（2026-12-08：后台配置自动启用） ----------


class PetBody(BaseModel):
    enabled: bool


@router.get("/api/pet/state")
def pet_state():
    """桌宠开关状态（pet 进程每 5 秒轮询；关=只留托盘，开=悬浮窗出现）"""
    g = db.get_setting("pet") or {}
    return {"enabled": bool(g.get("enabled"))}


@router.put("/api/pet/set")
def pet_set(b: PetBody):
    g = db.get_setting("pet") or {}
    g["enabled"] = bool(b.enabled)
    db.set_setting("pet", g)
    db.log_event("pet_config", {"enabled": b.enabled})
    try:
        from src.brain.api.sse import broadcast

        broadcast("pet_config", {"enabled": bool(b.enabled)})   # 悬浮窗即时显隐
    except Exception:
        pass
    return {"ok": True, "enabled": g["enabled"]}


# ---------- SSE 事件流（桌宠光环动效 / 控制台实时事件） ----------


@router.get("/api/events")
async def events():
    from src.brain.api.sse import events_endpoint

    return await events_endpoint()


# ---------- 模型接入（多 Provider，OpenAI 兼容协议） ----------

class Provider(BaseModel):
    id: Optional[str] = None
    name: str
    base_url: str
    api_key: str = ""          # 留空 = 编辑时保留旧 Key
    model: str
    purposes: List[str] = Field(default_factory=lambda: ["chat"])  # chat|story|simple
    enabled: bool = True


@router.get("/api/providers")
def list_providers():
    out = []
    for p in db.get_setting("model_providers", []):
        key = unprotect(p.get("key_enc", ""))
        out.append(
            {
                "id": p["id"],
                "name": p["name"],
                "base_url": p["base_url"],
                "model": p["model"],
                "purposes": p.get("purposes", []),
                "enabled": p.get("enabled", True),
                "key_masked": mask(key),
                "has_key": bool(key),
            }
        )
    return {"providers": out}


@router.post("/api/providers")
def upsert_provider(p: Provider):
    ps = db.get_setting("model_providers", [])
    rec = next((x for x in ps if p.id and x["id"] == p.id), None)
    if rec:
        rec.update(
            name=p.name, base_url=p.base_url.rstrip("/"), model=p.model,
            purposes=p.purposes, enabled=p.enabled,
        )
        if p.api_key:
            rec["key_enc"] = protect(p.api_key)
        key_changed = bool(p.api_key)
    else:
        rec = {
            "id": p.id or uuid.uuid4().hex[:8],
            "name": p.name,
            "base_url": p.base_url.rstrip("/"),
            "model": p.model,
            "purposes": p.purposes,
            "enabled": p.enabled,
            "key_enc": protect(p.api_key) if p.api_key else "",
        }
        ps.append(rec)
        key_changed = bool(p.api_key)
    db.set_setting("model_providers", ps)
    db.log_event("provider_saved", {"id": rec["id"], "name": rec["name"], "key_changed": key_changed})
    return {"ok": True, "id": rec["id"]}


@router.delete("/api/providers/{pid}")
def delete_provider(pid: str):
    ps = db.get_setting("model_providers", [])
    ps2 = [x for x in ps if x["id"] != pid]
    if len(ps2) == len(ps):
        raise HTTPException(404, "接入不存在")
    db.set_setting("model_providers", ps2)
    db.log_event("provider_deleted", {"id": pid})
    return {"ok": True}


class TestBody(BaseModel):
    provider_id: str = ""
    # 或者临时直填（不入库，便于保存前先测）
    base_url: str = ""
    api_key: str = ""
    model: str = ""


@router.post("/api/providers/test")
def test_provider(b: TestBody):
    if b.provider_id:
        p = next((x for x in db.get_setting("model_providers", []) if x["id"] == b.provider_id), None)
        if not p:
            raise HTTPException(404, "接入不存在")
        base, key, model = p["base_url"], unprotect(p.get("key_enc", "")), p["model"]
    else:
        base, key, model = b.base_url, b.api_key, b.model
    if not (base and model):
        raise HTTPException(400, "缺少 base_url 或 model")
    url = base.rstrip("/") + "/chat/completions"  # DeepSeek 根路径或各家 /v1 均兼容
    t0 = time.time()
    try:
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model, "messages": [{"role": "user", "content": "ping"}],
                  "max_tokens": 4, "stream": False},
            timeout=20,
        )
        latency = round((time.time() - t0) * 1000)
        db.log_event("provider_test", {"url": url, "model": model, "ok": r.status_code == 200, "latency_ms": latency})
        if r.status_code == 200:
            return {"ok": True, "latency_ms": latency, "model": model}
        return {"ok": False, "status": r.status_code, "error": r.text[:200], "latency_ms": latency}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}


# ---------- 安全授权（动态配置，热生效） ----------

class SecurityBody(BaseModel):
    organize_dirs: List[str] = Field(default_factory=lambda: ["~/Desktop", "~/Downloads"])
    organize_exclude: List[str] = Field(default_factory=lambda: [".lnk", "desktop.ini", ".tmp"])
    clean_targets: dict = Field(default_factory=lambda: {"temp": True, "browser_cache": True, "thumbnails": True, "recycle_bin": False})
    recycle_bin_always: bool = True
    confirm_threshold_gb: float = 10.0


ALLOWED_CLEAN = {"temp", "browser_cache", "thumbnails", "recycle_bin"}


@router.get("/api/settings/security")
def get_security():
    return db.get_setting("security")


@router.put("/api/settings/security")
def put_security(s: SecurityBody):
    if not s.recycle_bin_always:
        raise HTTPException(400, "『删除必须进回收站』是安全底线，不可关闭")
    bad = set(s.clean_targets) - ALLOWED_CLEAN
    if bad:
        raise HTTPException(400, f"包含未知清理项: {bad}")
    if not (1 <= s.confirm_threshold_gb <= 100):
        raise HTTPException(400, "二次确认阈值需在 1~100 GB 之间")
    s.clean_targets = {k: bool(s.clean_targets.get(k)) for k in ALLOWED_CLEAN}
    val = s.model_dump()
    db.set_setting("security", val)
    db.log_event("security_updated", {"organize_dirs": val["organize_dirs"], "threshold_gb": val["confirm_threshold_gb"]})
    return {"ok": True}


# ---------- 身份库 ----------

import base64
import sqlite3 as _sq

from src.brain import db as _db
from src.brain.engines import face_engine as _fe
from src.brain.engines.face_engine import FaceEngine as _FaceEngine


def _idb() -> _sq.Connection:
    """身份库连接（简单封装）"""
    return _db._conn()


class NewIdentity(BaseModel):
    name: str


class FaceImage(BaseModel):
    image_base64: str   # dataURL 或裸 base64（jpeg/png 均可）


VISION_STATE = {"person": None, "camera": None, "last_event_ts": 0.0}


def _asr_state() -> dict:
    try:
        from src.brain.engines.asr_engine import STATE

        return dict(STATE)
    except Exception:
        return {"state": "未上线", "note": MODULE_NOTES["asr"]}


def _tts_state() -> dict:
    try:
        from src.brain.engines.tts_engine import STATE

        return dict(STATE)
    except Exception:
        return {"state": "未上线", "note": MODULE_NOTES["tts"]}


def _tts_state() -> dict:
    try:
        from src.brain.engines.tts_engine import STATE

        return dict(STATE)
    except Exception:
        return {"state": "未上线", "note": MODULE_NOTES["tts"]}


def _vp_state() -> dict:
    try:
        from src.brain.engines import voiceprint_engine as _ve

        _ve.VoiceprintEngine.instance()
        return dict(_ve.STATE)
    except FileNotFoundError:
        return {"state": "模型缺失", "note": "models/voice/campplus.bin 不存在（download_models.ps1 补）"}
    except Exception as e:
        return {"state": "未上线", "note": f"{MODULE_NOTES['voiceprint']}（{type(e).__name__}）"}


@router.get("/api/identities")
def identities():
    c = _idb()
    try:
        rows = c.execute(
            "SELECT i.id, i.name, i.created_at, "
            "(SELECT COUNT(*) FROM face_features f WHERE f.identity_id=i.id) AS nf, "
            "(SELECT COUNT(*) FROM voice_features v WHERE v.identity_id=i.id) AS nv "
            "FROM identities i ORDER BY i.created_at DESC"
        ).fetchall()
    finally:
        c.close()
    members = [
        {
            "id": r[0], "name": r[1],
            "created_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r[2])),
            "face_count": r[3], "voice_count": r[4],
        }
        for r in rows
    ]
    return {"members": members, "note": "生物特征仅存本机，可随时删除"}


@router.post("/api/identities")
def create_identity(b: NewIdentity):
    name = b.name.strip()
    if not name or len(name) > 30:
        raise HTTPException(400, "称呼需为 1~30 个字符")
    from src.brain.engines.face_engine import new_identity_id

    iid = new_identity_id()
    c = _idb()
    try:
        with c:
            c.execute(
                "INSERT INTO identities(id, name, profile, created_at) VALUES(?,?,?,?)",
                (iid, name, "{}", time.time()),
            )
    finally:
        c.close()
    db.log_event("identity_created", {"id": iid, "name": name})
    return {"ok": True, "id": iid, "name": name}


@router.delete("/api/identities/{iid}")
def delete_identity(iid: str):
    c = _idb()
    try:
        n = c.execute("SELECT COUNT(*) FROM identities WHERE id=?", (iid,)).fetchone()[0]
        if not n:
            raise HTTPException(404, "成员不存在")
        with c:
            c.execute("DELETE FROM face_features WHERE identity_id=?", (iid,))
            c.execute("DELETE FROM identities WHERE id=?", (iid,))
    finally:
        c.close()
    db.log_event("identity_deleted", {"id": iid})
    return {"ok": True, "msg": "该成员的人脸特征与档案已全部删除"}


def _decode_image(image_base64: str):
    s = image_base64.split(",", 1)[-1]  # 兼容 dataURL
    import numpy as _np
    import cv2 as _cv2

    raw = base64.b64decode(s)
    img = _cv2.imdecode(_np.frombuffer(raw, dtype=_np.uint8), _cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(400, "图片解码失败（需要 jpeg/png）")
    if max(img.shape[:2]) > 1280:  # 限长边，防超大图
        scale = 1280 / max(img.shape[:2])
        img = _cv2.resize(img, None, fx=scale, fy=scale)
    return img


@router.post("/api/identities/{iid}/face")
def add_face(iid: str, b: FaceImage):
    """注册采集：一张人脸照 → 特征入库。建议每个成员采集 3~5 张（不同角度）"""
    import numpy as _np

    eng = _FaceEngine.instance()
    c = _idb()
    try:
        n = c.execute("SELECT COUNT(*) FROM identities WHERE id=?", (iid,)).fetchone()[0]
    finally:
        c.close()
    if not n:
        raise HTTPException(404, "成员不存在")
    img = _decode_image(b.image_base64)
    r = eng.detect_largest(img)
    if r is None:
        raise HTTPException(400, "未检测到人脸（请正对镜头、光线充足）")
    face_row, score = r
    feat = eng.embed(img, face_row)
    if feat is None:
        raise HTTPException(500, "特征提取失败，请换一张重试")
    # 与该成员已有特征的最大相似度（同一人重复采正常会很高；与他人特征高则提示防误录）
    count = eng.add_feature(iid, feat, score)
    db.log_event("face_captured", {"identity": iid, "score": round(score, 3), "total": count})
    return {"ok": True, "detect_score": round(score, 3), "face_count": count}


class VoiceSample(BaseModel):
    audio_base64: str          # wav（16k/16bit/mono）的 base64


@router.post("/api/identities/{iid}/voice")
def add_voice(iid: str, s: VoiceSample):
    """注册采集：一段 ≥1.5s 的语音（建议 3 段不同语境）→ 声纹入库"""
    import base64 as _b64

    from src.brain.engines import voiceprint_engine as _ve

    c = _idb()
    try:
        n = c.execute("SELECT COUNT(*) FROM identities WHERE id=?", (iid,)).fetchone()[0]
    finally:
        c.close()
    if not n:
        raise HTTPException(404, "成员不存在")
    try:
        raw = _b64.b64decode(s.audio_base64.split(",")[-1])
    except Exception:
        raise HTTPException(400, "音频解码失败")
    try:
        eng = _ve.VoiceprintEngine.instance()
    except FileNotFoundError:
        raise HTTPException(503, "声纹模型缺失（models/voice/campplus.bin）")
    r = eng.embed_wav(raw)
    if r is None:
        raise HTTPException(400, "音质不足：请用 16k 采样、至少 1.5 秒、安静环境下朗读")
    emb, dur = r
    dup = eng.identify(emb)
    count = eng.add_feature(iid, emb, dur)
    db.log_event("voice_captured", {"identity": iid, "dur": dur, "total": count})
    warn = ""
    if dup.get("verdict") == "confirmed" and dup.get("identity_id") != iid:
        warn = f"注意：这段语音与「{dup.get('name')}」高度相似，请确认没录错人"
    return {"ok": True, "dur": dur, "voice_count": count, "warn": warn}


@router.get("/api/identities/{iid}/profile")
def get_profile(iid: str):
    c = _idb()
    try:
        row = c.execute("SELECT profile FROM user_profiles WHERE identity_id=?", (iid,)).fetchone()
    finally:
        c.close()
    if row is None:
        return {"facts": ""}
    import json as _j

    try:
        d = _j.loads(row[0]) or {}
    except Exception:
        d = {}
    return {"facts": d.get("facts", "")}


class ProfileBody(BaseModel):
    facts: str = ""


@router.put("/api/identities/{iid}/profile")
def put_profile(iid: str, b: ProfileBody):
    c = _idb()
    try:
        n = c.execute("SELECT COUNT(*) FROM identities WHERE id=?", (iid,)).fetchone()[0]
        if not n:
            raise HTTPException(404, "成员不存在")
        import json as _j

        with c:
            c.execute(
                "INSERT INTO user_profiles(identity_id, profile, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(identity_id) DO UPDATE SET profile=excluded.profile, updated_at=excluded.updated_at",
                (iid, _j.dumps({"facts": b.facts[:2000]}, ensure_ascii=False), time.time()),
            )
    finally:
        c.close()
    db.log_event("profile_saved", {"id": iid, "len": len(b.facts)})
    return {"ok": True}


@router.post("/api/identities/recognize")
def recognize_face(b: FaceImage):
    """识别测试：一张照片 → 报出是谁（管理窗口自检用）"""
    eng = _FaceEngine.instance()
    img = _decode_image(b.image_base64)
    r = eng.detect_largest(img)
    if r is None:
        return {"ok": False, "msg": "未检测到人脸"}
    face_row, score = r
    feat = eng.embed(img, face_row)
    if feat is None:
        raise HTTPException(500, "特征提取失败")
    res = eng.identify(feat)
    db.log_event("face_recognize_test", {k: v for k, v in res.items()})
    return {"ok": True, "detect_score": round(score, 3), **res}


@router.post("/api/identities/{iid}/face/stream-start")
def stream_start(iid: str):
    """注册采集（感知端流式）：订阅后由小桌的摄像头自动采特征，不占用浏览器摄像头"""
    c = _idb()
    try:
        n = c.execute("SELECT COUNT(*) FROM identities WHERE id=?", (iid,)).fetchone()[0]
    finally:
        c.close()
    if not n:
        raise HTTPException(404, "成员不存在")
    from src.brain.api.ws import CAPTURE

    CAPTURE.update({"identity_id": iid, "count": 0, "last_ts": 0.0, "last_det": 0.0})
    db.log_event("capture_started", {"id": iid})
    return {"ok": True, "max": CAPTURE["max"], "min_det": CAPTURE["min_det"]}


@router.post("/api/identities/{iid}/face/stream-stop")
def stream_stop(iid: str):
    from src.brain.api.ws import CAPTURE

    if CAPTURE.get("identity_id") == iid:
        CAPTURE["identity_id"] = None
        db.log_event("capture_stopped", {"id": iid, "total": CAPTURE.get("count", 0)})
    return {"ok": True}


@router.get("/api/identities/{iid}/face/stream-status")
def stream_status(iid: str):
    from src.brain.api.ws import CAPTURE

    return {
        "active": CAPTURE.get("identity_id") == iid,
        "count": CAPTURE.get("count", 0),
        "last_det": CAPTURE.get("last_det", 0.0),
        "max": CAPTURE["max"],
    }


# ---------- 外部能力 Key（搜索等） ----------

class KeyBody(BaseModel):
    bocha: str = ""
    serpapi: str = ""


@router.get("/api/keys")
def get_keys():
    from src.common.crypto import mask, unprotect

    ck = db.get_setting("capability_keys", {}) or {}
    bocha = unprotect(ck.get("bocha", ""))
    serp = unprotect(ck.get("serpapi", ""))
    return {
        "bocha": {"has_key": bool(bocha), "masked": mask(bocha)},
        "serpapi": {"has_key": bool(serp), "masked": mask(serp)},
    }


@router.put("/api/keys")
def put_keys(b: KeyBody):
    from src.common.crypto import protect

    ck = db.get_setting("capability_keys", {}) or {}
    if b.bocha:
        ck["bocha"] = protect(b.bocha.strip())
    if b.serpapi:
        ck["serpapi"] = protect(b.serpapi.strip())
    db.set_setting("capability_keys", ck)
    db.log_event("capability_keys_saved", {"bocha": bool(b.bocha), "serpapi": bool(b.serpapi)})
    return {"ok": True}


@router.delete("/api/keys/{provider}")
def del_key(provider: str):
    if provider not in ("bocha", "serpapi"):
        raise HTTPException(400, "仅支持 bocha / serpapi")
    ck = db.get_setting("capability_keys", {}) or {}
    ck.pop(provider, None)
    db.set_setting("capability_keys", ck)
    return {"ok": True}


# ---------- 工具（Step 4） ----------

from src.brain import tools as _tools  # noqa: F401  触发注册


@router.get("/api/tools")
def tools_list():
    from src.brain.tools.registry import pending, tool_manifest

    return {"tools": tool_manifest(), "pending_confirms": pending()}


@router.post("/api/tools/{name}")
def tools_run(name: str, args: dict = {}):
    """调试用途：直接调工具（对话页内部走 chat，不经此）"""
    from src.brain.tools import call_tool

    r = call_tool(name, args or {})
    return {"ok": bool(r.get("_ok", r.get("ok"))), "result": (r.get("result") or r.get("error"))}


# ---------- 对话（文字交互 · 语音同链路） ----------

from src.brain import chat as _chat


class ChatText(BaseModel):
    text: str


@router.post("/api/chat/text")
async def chat_text(b: ChatText):
    """控制台文字输入 → 同一条对话链条（语音可用时同步在感知端播报）"""
    text = b.text.strip()
    if not text or len(text) > 2000:
        raise HTTPException(400, "内容长度 1~2000")
    device = hub.first_online()  # 有感知端在线则语音同步播放
    from fastapi.concurrency import run_in_threadpool

    # 不阻塞请求：对话轮后台跑，前端轮询日志看回复
    import asyncio

    asyncio.get_running_loop().create_task(_safe_turn(device, text))
    return {"ok": True, "device_audio": bool(device)}


async def _safe_turn(device, text):
    try:
        await _chat.run_turn(device, text, "text")
    except Exception as e:
        db.log_event("chat_error", {"error": str(e)[:120]})


@router.get("/api/chat/log")
def chat_log(after: int = 0):
    return {"log": _chat.chat_log(after)}


@router.post("/api/chat/clear")
def chat_clear():
    _chat.clear_chat()
    return {"ok": True}


# ---------- 长期记忆管理（2026-12-07） ----------

class MemoryBody(BaseModel):
    content: str = ""
    category: str = "fact"
    name: str = ""
    identity_id: str = ""


@router.get("/api/memories")
def memories_list(keyword: str = "", limit: int = 100, identity_id: str = ""):
    """管理页列表：keyword 可选过滤；identity_id 空返回全部（跨用户可见）。"""
    from src.brain import memory as _mem

    c = db._conn()
    try:
        kw = (keyword or "").strip()
        if kw:
            rows = c.execute(
                "SELECT m.id, m.identity_id, m.category, m.name, m.content, m.updated_at, m.hits, "
                "COALESCE(i.name, '') AS owner "
                "FROM memories m LEFT JOIN identities i ON i.id = m.identity_id "
                "WHERE m.content LIKE ? OR m.name LIKE ? ORDER BY m.updated_at DESC LIMIT ?",
                (f"%{kw}%", f"%{kw}%", min(max(limit, 1), 500)),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT m.id, m.identity_id, m.category, m.name, m.content, m.updated_at, m.hits, "
                "COALESCE(i.name, '') AS owner "
                "FROM memories m LEFT JOIN identities i ON i.id = m.identity_id "
                "ORDER BY m.updated_at DESC LIMIT ?",
                (min(max(limit, 1), 500),),
            ).fetchall()
    finally:
        c.close()
    from src.brain.memory import CATEGORY_CN

    out = [
        {
            "id": r[0], "identity_id": r[1], "category": r[2], "category_cn": CATEGORY_CN.get(r[2], r[2]),
            "name": r[3], "content": r[4],
            "updated_at": r[5], "hits": r[6],
            "owner": r[7] or ("全局" if not r[1] else "未知用户"),
        }
        for r in rows
    ]
    return {"memories": out}


@router.post("/api/memories")
def memories_add(b: MemoryBody):
    from src.brain import memory as _mem

    # identity_id 直接透传：空串=全局（不再 `or None`——None 会跟随 _CTX 残留
    # 的"上一次对话说话人"，把控制台手动加的全局记忆绑错人，实测踩坑）
    return _mem.remember(b.content, b.category, b.name, b.identity_id)


@router.delete("/api/memories/{mid}")
def memories_del(mid: int):
    from src.brain import memory as _mem

    return _mem.forget("", mid)


@router.get("/api/vision")
def vision_state():
    """实时在镜状态（感知端 face_event → ws.py 更新 VISION_STATE）"""
    now = time.time()
    p = VISION_STATE.get("person")
    now = time.time()
    if p and now - p.get("ts", 0) > 30:  # 30 秒无更新视为人已离开
        p = None
    cam = VISION_STATE.get("camera")
    if cam and now - cam.get("ts", 0) > 30:  # 感知端掉线 30 秒后置离线
        cam = None
    spk = VISION_STATE.get("speaker")
    if spk and now - spk.get("ts", 0) > 45:  # 最近一次说话人（45 秒内有效）
        spk = None
    pv = VISION_STATE.get("preview_b64")
    pv_ts = VISION_STATE.get("preview_ts", 0)
    if pv and now - pv_ts > 6:  # 预览过期视为人不在镜
        pv = None
    return {
        "person": p,
        "camera": cam,
        "speaker": spk,
        "feature_version": _fe.FEATURE_VERSION,
        "preview_b64": pv,
        "preview_ts": pv_ts or None,
    }


# ---------- 自我修改工作台（Phase 1 · Step 7） ----------

from src.brain import code_task as _code  # noqa: E402


class CodeAuthBody(BaseModel):
    enabled: bool


class CodeRestartBody(BaseModel):
    task_id: str


@router.get("/api/code/state")
def code_state():
    return _code.state()


@router.put("/api/code/auth")
def code_auth(b: CodeAuthBody):
    return _code.set_authorized(b.enabled)


@router.get("/api/code/task/{task_id}")
def code_task_detail(task_id: str):
    d = _code.task_detail(task_id)
    if not d:
        raise HTTPException(404, "任务不存在")
    return d


@router.get("/api/code/file")
def code_file(path: str = ""):
    r = _code.read_file(path or "")
    if not r.get("ok"):
        raise HTTPException(400, r.get("error", "不可读"))
    return r


@router.post("/api/code/restart")
def code_restart_ui(b: CodeRestartBody):
    """管理页按钮=用户在界面上明确同意重启"""
    return _code.restart_ui(b.task_id)


# ---------- 值守（Phase 1 · Step 5 三模式状态机） ----------

from src.brain import guard as _guard  # noqa: E402


class GuardBody(BaseModel):
    mode: str = ""                       # home | away | night
    enabled: Optional[bool] = None
    voice_alert: Optional[bool] = None


@router.get("/api/guard")
def guard_get():
    now = time.time()
    p = VISION_STATE.get("person")
    if p and now - p.get("ts", 0) > 30:
        p = None
    cam = VISION_STATE.get("camera")
    camera_online = bool(cam and now - cam.get("ts", 0) <= 30)
    return {
        **_guard.state(),
        "camera_online": camera_online,
        "person": p,
        "alerts": _guard.events(12),
    }


@router.put("/api/guard")
def guard_put(b: GuardBody):
    if b.mode and b.mode not in ("home", "away", "night"):
        raise HTTPException(400, "mode 取值 home|away|night")
    g = _guard.configure(mode=b.mode, enabled=b.enabled, voice_alert=b.voice_alert)
    return {"ok": True, **g}


# ---------- MCP / 技能（Phase 1 · Step 8） ----------

from src.brain import mcp_client as _mcp  # noqa: E402
from src.brain import skills as _skills  # noqa: E402


@router.get("/api/mcp")
def mcp_state():
    return _mcp.state()


class McpAddBody(BaseModel):
    name: str
    command: str
    args: List[str] = Field(default_factory=list)
    env: dict = Field(default_factory=dict)


class McpToggleBody(BaseModel):
    enabled: bool


@router.post("/api/mcp")
def mcp_add(b: McpAddBody):
    """表单添加 MCP 服务器：写配置 → 立即连接注册工具。"""
    r = _mcp.add_server(b.name, b.command, b.args, b.env)
    if not r.get("ok") and "error" in r:
        raise HTTPException(400, r["error"])
    return r


@router.put("/api/mcp/{name}")
def mcp_toggle(name: str, b: McpToggleBody):
    return _mcp.set_server_enabled(name, b.enabled)


@router.delete("/api/mcp/{name}")
def mcp_delete(name: str):
    r = _mcp.remove_server(name)
    if not r.get("ok"):
        raise HTTPException(404, r.get("error", "删除失败"))
    return r


class SkillToggleBody(BaseModel):
    name: str
    enabled: bool


@router.get("/api/skills")
def skills_state():
    return _skills.state()


@router.put("/api/skills/toggle")
def skills_toggle(b: SkillToggleBody):
    return _skills.set_enabled(b.name, b.enabled)


@router.delete("/api/skills/{name}")
def skills_delete(name: str):
    """卸载技能：目录移到 .temp/uninstalled_skills（可救回）。"""
    return _skills.remove(name)