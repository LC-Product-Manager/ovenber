"""值守引擎（Phase 1 · Step 5）。

三模式状态机（db.setting "guard"）：
    home  在家     —— 不告警（默认）
    away  外出布防 —— 陌生人/疑似 → 告警；已确认成员 → 温和通知（谁到家了）
    night 夜间     —— 陌生人/疑似 → 告警；已确认成员 → 不打扰

防抖设计：
    · 2 秒稳定窗 —— 新人出现需持续在场 ≥2.0s 才触发（防光影/海报误检）
    · 60 秒冷静期 —— 同类事件不重复打扰
    · 人离开重置镜内状态 + 冷静期计时场景

调用协议：guard.on_face(person|None) —— ws.py 的 face_event 插桩；
返回本次产生的告警 dict|None（由插桩层决定是否语音播报），引擎自身不做 IO 广播。
"""
from __future__ import annotations

import time

from src.brain import db

_MODES = ("home", "away", "night")
_MODE_CN = {"home": "在家", "away": "外出布防", "night": "夜间"}

_STABLE_SEC = 2.0      # 稳定窗：连续在场时长
_COOLDOWN_SEC = 60.0   # 冷静期：同类告警最小间隔
_RING_MAX = 50         # 告警流上限

# 内存态（不持久化）
_alerts: list[dict] = []
_seen_key: str = ""          # 当前在场者 identity 键（name+verdict）
_seen_since: float = 0.0
_last_fire: dict[str, float] = {}   # scope_key -> ts


# ---------- 配置 ----------

def _setting() -> dict:
    g = db.get_setting("guard")
    if not isinstance(g, dict) or g.get("mode") not in _MODES:
        g = {"mode": "home", "enabled": True, "voice_alert": True, "since": time.time()}
        db.set_setting("guard", g)
    g.setdefault("enabled", True)
    g.setdefault("voice_alert", True)
    g.setdefault("since", time.time())
    return g


def configure(mode: str = "", enabled: bool | None = None, voice_alert: bool | None = None) -> dict:
    g = _setting()
    changed = []
    if mode in _MODES and mode != g["mode"]:
        g["mode"] = mode
        g["since"] = time.time()
        changed.append(f"mode={mode}")
    if enabled is not None and enabled != g["enabled"]:
        g["enabled"] = bool(enabled)
        changed.append(f"enabled={enabled}")
    if voice_alert is not None and voice_alert != g["voice_alert"]:
        g["voice_alert"] = bool(voice_alert)
        changed.append("voice_alert")
    if changed:
        db.set_setting("guard", g)
        db.log_event("guard_changed", {"changes": changed, "mode": g["mode"], "enabled": g["enabled"]})
        _reset_scene("configure")
    out = dict(_setting())
    out["mode_cn"] = _MODE_CN.get(out["mode"], "")
    return out


# ---------- 事件入口（face_event 插桩） ----------

def _reset_scene(why: str) -> None:
    global _seen_key, _seen_since
    if _seen_key:
        _seen_key, _seen_since = "", 0.0


def on_face(person: dict | None) -> dict | None:
    """感知端 face_event 后调用；person=None 表示无人心跳帧。
    返回产生的告警（含 level/msg/ts），或 None（无需动作）。"""
    global _seen_key, _seen_since
    g = _setting()
    if not g["enabled"] or g["mode"] == "home":
        _reset_scene("ignored")
        return None
    if not person:
        _reset_scene("empty")
        return None

    key = f"{person.get('name', '')}|{person.get('verdict', '')}"
    now = time.time()
    if key != _seen_key:
        _seen_key, _seen_since = key, now
        return None                       # 新在场者，从零计稳定窗
    if now - _seen_since < _STABLE_SEC:
        return None                       # 未满稳定窗

    verdict = person.get("verdict")
    mode = g["mode"]
    if verdict in ("stranger", "suspect"):
        scope = f"{mode}:stranger"
        msg = {
            "away": "值守提醒：外出布防期间，画面里出现陌生人，请留意家里情况",
            "night": "值守提醒：夜里画面里出现陌生人，请留意",
        }[mode]
        if verdict == "suspect":
            msg += "（面容与某位成员相似但未达确认标准，建议核实）"
        return _fire(scope, "alert", person, msg)
    if verdict == "confirmed" and mode == "away":
        name = person.get("name") or "成员"
        scope = f"away:info:{name}"
        return _fire(scope, "info", person, f"值守提示：{name} 到家了（外出布防期间）")
    # night + confirmed：家人起夜等，不打扰
    return None


def _fire(scope: str, level: str, person: dict, msg: str) -> dict | None:
    now = time.time()
    if now - _last_fire.get(scope, 0.0) < _COOLDOWN_SEC:
        return None
    _last_fire[scope] = now
    a = {
        "ts": round(now, 3),
        "time": time.strftime("%H:%M:%S", time.localtime(now)),
        "mode": _setting()["mode"],
        "mode_cn": _MODE_CN.get(_setting()["mode"], ""),
        "level": level,                     # alert=陌生人告警（红）/ info=家人通知（蓝）
        "name": person.get("name") or "陌生人",
        "verdict": person.get("verdict"),
        "sim": person.get("similarity"),
        "msg": msg,
    }
    _alerts.append(a)
    del _alerts[:-_RING_MAX]
    db.log_event("guard_alert", {k: a[k] for k in ("time", "mode", "level", "name", "verdict")})
    return a


# ---------- 查询 ----------

def state() -> dict:
    g = _setting()
    return {
        "mode": g["mode"],
        "mode_cn": _MODE_CN.get(g["mode"], ""),
        "enabled": g["enabled"],
        "voice_alert": g["voice_alert"],
        "since": g["since"],
        "since_cn": time.strftime("%m-%d %H:%M", time.localtime(g["since"])),
        "alerts_total": len(_alerts),
    }


def events(limit: int = 20) -> list[dict]:
    return list(reversed(_alerts[-limit:]))


def _bad_marker_added_by_test():
    return '这段会被回退掉'
