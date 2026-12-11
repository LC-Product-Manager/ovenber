"""六个 Agent 工具实现。

安全分级：
    play_music / tell_story / find_person / weather —— 只读或纯生成，无毒
    organize_desktop —— 移动文件：dry-run 先行 + 一次性令牌 + manifest 撤销
    clean_disk      —— 删除：白名单 + 回收站 + dry-run + 令牌 + 审计
"""
from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
from pathlib import Path

from src.brain import db
from src.brain.tools.registry import call_tool, issue_token, register, spend_token

import src.brain.tools.open_app  # noqa: F401  自装工具（2026-12-04）：链式触发其注册
import src.brain.tools.git_ops  # noqa: F401  版本保险丝（2026-12-04）：链式触发其注册
import src.brain.tools.task_tools  # noqa: F401  任务流工具（2026-12-04）：链式触发其注册
import src.brain.tools.agent_tools  # noqa: F401  多Agent协作（2026-12-04）：链式触发其注册
import src.brain.tools.memory_tools  # noqa: F401  长期记忆（2026-12-07）：链式触发其注册
from src.common.paths import PROJECT_ROOT

MUSIC_DIRS = [PROJECT_ROOT / "music", Path.home() / "Music"]
AUDIO_EXT = {".mp3", ".flac", ".wav", ".ogg"}


def _sec_setting() -> dict:
    s = db.get_setting("security", {}) or {}
    return s


def _resolve_in_root(p: Path) -> Path:
    return p if p.is_absolute() else (PROJECT_ROOT / p)


# ============================================================
# 1) play_music：本地曲库模糊匹配 + 通过既有 TTS 通道下发播放
# ============================================================

def _scan_music() -> list[dict]:
    out = []
    for d in MUSIC_DIRS:
        if d.exists():
            for f in sorted(d.rglob("*")):
                if f.is_file() and f.suffix.lower() in AUDIO_EXT:
                    rel = str(f.relative_to(d))
                    out.append({"path": str(f), "dir": str(d), "rel": rel, "name": f.stem, "size": f.stat().st_size})
    return out


def _tool_play_music(query: str = "", action: str = "play", shuffle: bool = False) -> dict:
    """action: play | list | stop"""
    from src.brain.api.ws import hub
    from src.common import protocol

    if action == "stop":
        dev = hub.first_online()
        if dev:
            import asyncio

            # 在事件循环外调用：用队列带回去
            from src.brain.api import routes as _r  # noqa

        # 直接发 TTS_STOP（同步走 send 需要协程；借 ws 的注册表写个同步发送器）
        sync_send(dev, protocol.make(protocol.TTS_STOP, "brain", {}))
        from src.brain import media

        media.stop()   # 用户明确说停 → 媒体状态清空，不再问是否继续放
        return {"ok": True, "result": "已停止播放"}

    songs = _scan_music()
    if not songs:
        return {"ok": False, "error": (
            "曲库是空的（music/ 里 0 首歌）。不要反复找，处理方式："
            "① 直接调 netease_music（action=play，query=歌名）从网易云在线播放（不落曲库，即刻出声）；用户想收藏这首歌才改 action=grab 入库后再播；"
            "② netease 失败（如全网 VIP）才如实向用户汇报并给选项（用户给直链你调 download_file，或他自己拷文件进 music/）。"
        )}
    if action == "list":
        names = [s["rel"] for s in songs[:30]]
        return {"ok": True, "result": json.dumps({"count": len(songs), "sample": names}, ensure_ascii=False)}
    # 选择：query 模糊匹配；空则随机/第一首
    import random

    if query:
        q = query.strip().lower()
        hits = [s for s in songs if q and (q in s["name"].lower() or q in s["rel"].lower())]
        if not hits:
            return {"ok": False, "error": (
                f"没找到匹配「{query}」的歌（曲库共 {len(songs)} 首）。处理方式："
                "① 先调 netease_music（action=play，query=同样的关键词）免费版在线播（不落曲库）；用户想收藏再 action=grab 入库；"
                "② netease 失败（VIP/无版权）才如实向用户汇报并给选项（说「看看曲库」列现有歌名，或换个关键词）。不要自己反复换关键词瞎找。"
            )}
        song = random.choice(hits) if shuffle else hits[0]
    else:
        song = random.choice(songs) if shuffle else songs[0]

    # 读文件 → base64 → TTS_PLAY（大文件分块下发上限 12MB；超限提示）
    try:
        data = Path(song["path"]).read_bytes()
    except Exception as e:
        return {"ok": False, "error": f"读文件失败: {e}"}
    if len(data) > 14 * 1024 * 1024:
        return {"ok": False, "error": f"「{song['name']}」文件太大（{len(data)//1048576}MB），请换小文件或压缩版"}

    dev = hub.first_online()
    if not dev:
        return {"ok": False, "error": "感知端不在线（语音播报通道也是它）——先运行 start.ps1"}
    fmt = song["path"].rsplit(".", 1)[-1].lower()
    msg = protocol.make(
        protocol.TTS_PLAY, "brain",
        {
            "seq": 900, "fmt": "music",
            "audio_b64": base64.b64encode(data).decode("ascii"),
            "text": f"正在播放 {song['name']}",
            "src": "music",
            "name": song["name"],
        },
    )
    sync_send(dev, msg)
    db.log_event("music_play", {"name": song["name"], "size": len(data)})
    from src.brain import media

    media.set_playing(song["name"], "", song["rel"])   # 对话优先协议：记录在播曲目
    return {"ok": True, "result": f"已开始播放「{song['name']}」（{song['rel']}）"}


def sync_send(device_id: str, msg: dict) -> bool:
    """从同步代码向感知端发消息（借 uvicorn 的 loop）"""
    from src.brain.api.ws import _loop_ref

    loop = _loop_ref()
    if loop is None:
        return False
    import asyncio
    import json as _j

    asyncio.run_coroutine_threadsafe(
        _ws_send(device_id, _j.dumps(msg, ensure_ascii=False)), loop
    )
    return True


async def _ws_send(device_id: str, text: str) -> None:
    from src.brain.api.ws import hub

    d = hub._devices.get(device_id)
    if d:
        try:
            await d["ws"].send_text(text)
        except Exception:
            pass


# ============================================================
# 2) tell_story：生成为主，非 LLM 调用(它已会)——这里做长度+分章播报控制约定
# ============================================================

def _tool_tell_story(theme: str = "", audience: str = "", length: str = "短") -> dict:
    """故事由 LLM 自己写（它正握着上下文）；本工具只做“要更长的篇幅许可”返回。
    返回一个说明，让 LLM 直接输出长文，TTS 链路会自动分句播报。"""
    note = {
        "短": "80~150字，1~2分钟",
        "中": "250~400字，3~5分钟",
        "长": "600字以上，分章节，每章末尾停顿",
    }
    return {
        "ok": True,
        "result": (
            f"许可：现在直接完整讲这个故事，不要调用任何工具，把整个故事写出来。"
            f"主题：{theme or '你来定'}；受众：{audience or '成人'}；篇幅：{note.get(length, note['短'])}。"
            f"写完故事本身，结尾附一句\"故事讲完了\"。"
        ),
    }


# ============================================================
# 3) find_person：在镜人物（借现有视觉管线最近一次识别）
# 2026-12-08 摄像头按需开启：默认关，找人前临时唤起（隐私优先）
# ============================================================

def _ensure_camera(seconds: float = 45.0) -> bool:
    """临时开摄像头（问"我是谁/她是谁/找人/看镜头"前必调）。
    发送铁律：WebSocket 协程绑在 uvicorn 主循环上，工作线程里必须用
    run_coroutine_threadsafe 投回主循环（asyncio.run 新开循环跨循环 await 必炸，实测踩坑）。
    诊断：每条失败路径都写 camera_ensure_fail 事件（db events 可查真因）。"""
    try:
        from src.brain.api import ws as _ws
        from src.common import protocol

        dev = _ws.hub.first_online()
        if not dev:
            db.log_event("camera_ensure_fail", {"reason": "first_online返回None（心跳超15s或无设备）"})
            return False
        loop = _ws._LOOP
        if not loop or loop.is_closed() or not loop.is_running():
            db.log_event("camera_ensure_fail", {"reason": "主循环不可用", "has_loop": bool(loop)})
            return False
        import asyncio

        fut = asyncio.run_coroutine_threadsafe(
            _ws.hub.send_to(dev, protocol.make(
                protocol.VISION_CONTROL, "brain", {"action": "on", "seconds": seconds})),
            loop,
        )
        r = fut.result(timeout=5)
        if not r:
            db.log_event("camera_ensure_fail", {"reason": "send_to返回False（设备条目消失或发送失败）"})
        return bool(r)
    except Exception as e:
        db.log_event("camera_ensure_fail", {"reason": f"ex:{type(e).__name__}:{e}"})
        return False


def _tool_find_person(name: str = "") -> dict:
    from src.brain.api.routes import VISION_STATE

    p = (VISION_STATE or {}).get("person") or {}
    cam = (VISION_STATE or {}).get("camera") or {}
    stale = not p or _now() - p.get("ts", 0) > 25
    if stale or _now() - (cam.get("ts") or 0) > 12:
        # 摄像头默认关闭：先临时唤起，再读秒级新鲜度的识别流
        if not _ensure_camera(45):
            return {"ok": False, "error": "感知端/摄像头不在线（start.ps1 后生效），暂时无法看画面"}
        import time as _t

        deadline = _t.time() + 8
        while _t.time() < deadline:
            p = (VISION_STATE or {}).get("person") or {}
            if p and _now() - p.get("ts", 0) <= 25:
                break
            _t.sleep(1.0)
        else:
            return {"ok": True, "result": "摄像头刚打开，画面里暂时没看到人（再问一次就是新鲜画面了）。"}
    secs = 30 if not p else int(_now() - p.get("ts", 0))
    if not p or secs > 25:
        return {"ok": False, "error": "现在画面里没有人（摄像头视角内无人在场）"}

    found = p.get("name") or "陌生人"
    if name and name not in found:
        return {
            "ok": True,
            "result": (
                f"画面里有一位「{found}」（相似度{round(p.get('similarity',0)*100)}%），"
                f"但不是要找的「{name}」。位置：{'画面' + _pos_cn(p.get('pos_h'))}"
            ),
        }
    return {
        "ok": True,
        "result": (
            f"找到了：画面里是「{found}」（相似度 {round(p.get('similarity',0)*100)}%，检测分 {p.get('detect_score')}）。"
            f"位置：{'画面' + _pos_cn(p.get('pos_h'))}。状态：{'已识别' if p.get('verdict')=='confirmed' else ('疑似' if p.get('verdict')=='suspect' else '陌生人')}"
        ),
    }


def _pos_cn(h):
    if h is None:
        return "中间偏近处（无角度数据）"
    if h < 0.35:
        return "左侧"
    if h > 0.65:
        return "右侧"
    return "中间"


def _now():
    import time

    return time.time()


# ============================================================
# 4) weather：官方 nmc.cn 主源（~120ms）+ wttr.in 备用，并发竞速
#    内置 2522 城市/区县站号表（nmc_cities.json，由 nmc.cn/rest/province
#    全量生成 2026-12，覆盖全国地市县）；30 分钟缓存；总体时限 ≤4.6s
# ============================================================

import time

_W_TTL = 1800          # 缓存 30 分钟
_W_CACHE: dict = {}    # {小写城市: {ts, value}}
_NMC_BASE = "http://www.nmc.cn"
_NMC_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": _NMC_BASE + "/",
    "Accept": "application/json, text/javascript, */*; q=0.01",
}
_NMC_CITY_TABLE = None


def _nmc_cities() -> dict:
    global _NMC_CITY_TABLE
    if _NMC_CITY_TABLE is None:
        p = Path(__file__).with_name("nmc_cities.json")
        try:
            _NMC_CITY_TABLE = json.loads(p.read_text("utf-8"))
        except Exception:
            _NMC_CITY_TABLE = {}
    return _NMC_CITY_TABLE


def _resolve_nmc(city: str):
    """城市名 → nmc 站号；精确 → 剥后缀 → 包含（取最短键）。得 None 则不在表。"""
    t = _nmc_cities()
    c = (city or "").strip()
    if not c:
        return None, None
    hit = t.get(c)
    if hit:
        return hit, c
    for suf in ("市", "县", "区", "盟", "旗", "自治州", "地区"):
        if c.endswith(suf) and len(c) > len(suf):
            hit = t.get(c[: -len(suf)])
            if hit:
                return hit, c[: -len(suf)]
    cand = [k for k in t if c in k or k in c]
    if cand:
        k = min(cand, key=len)
        return t[k], k
    return None, None


def _nz(v):
    """nmc 哨兵遮蔽：9999 / \"-\" / 空均视为缺省，返回 None。"""
    if v is None or v == "" or v == "-" or v == "9999":
        return None
    try:
        f = float(v)
        return None if f >= 9000 else f
    except (TypeError, ValueError):
        return v


def _fmt_nmc(j: dict, city: str) -> str:
    w = j.get("weather") or {}
    wind = j.get("wind") or {}
    sun = j.get("sunriseSunset") or {}
    parts = []
    temp, feel = _nz(w.get("temperature")), _nz(w.get("feelst"))
    hum, rain = _nz(w.get("humidity")), _nz(w.get("rain"))
    if temp is not None:
        s = f"气温 {temp:g}℃"
        if feel is not None:
            s += f"（体感 {feel:g}℃）"
        parts.append(s)
    if hum is not None:
        parts.append(f"湿度 {hum:g}%")
    direct, power, speed = wind.get("direct"), wind.get("power"), _nz(wind.get("speed"))
    if direct and "9999" not in str(direct):
        ws = f"{direct}"
        if power and "9999" not in str(power):
            ws += f"·{power}"
        if speed is not None:
            ws += f" {speed:g}m/s"
        parts.append(ws)
    if rain is not None:
        parts.append("无降水" if rain == 0 else f"降水量 {rain:g}mm")
    sr, ss = sun.get("sunrise"), sun.get("sunset")
    if sr and "9999" not in str(sr):
        parts.append(f"日出 {str(sr)[-5:]} / 日落 {str(ss)[-5:]}")
    pub = j.get("publish_time") or ""
    stat = (j.get("station") or {}).get("city") or city
    body = "，".join(parts) if parts else "实况字段暂缺"
    note = "。该站未上报天气现象文字（晴/雨）与气压，未编造" if _nz(w.get("info")) is None else ""
    return f"{stat}（nmc 实况，{pub}）：{body}{note}"


def _fetch_nmc(code: str, city: str):
    import requests as rq

    try:
        r = rq.get(_NMC_BASE + "/rest/real/" + code, headers=_NMC_HEADERS, timeout=3)
        if r.status_code != 200:
            return {"ok": False, "error": f"nmc 返回 {r.status_code}"}
        j = r.json()
        if not (j.get("weather") or {}).get("temperature"):
            return {"ok": False, "error": "nmc 实况为空"}
        return {"ok": True, "result": _fmt_nmc(j, city), "source": "nmc"}
    except Exception as e:
        return {"ok": False, "error": f"nmc 不可达: {type(e).__name__}"}


def _fetch_wttr(city: str):
    import requests as rq

    try:
        r = rq.get(
            f"https://wttr.in/{city}?format=j1&lang=zh",
            timeout=4.2,
            headers={"User-Agent": "xiaozhuo-agent"},
        )
        if r.status_code != 200:
            return {"ok": False, "error": f"wttr.in 返回 {r.status_code}"}
        j = r.json()
        cur = j.get("current_condition", [{}])[0]
        today = (j.get("weather") or [{}])[0]
        desc = cur.get("lang_zh", [{}])[0].get("value") or cur.get("weatherDesc", [{}])[0].get("value", "")
        return {
            "ok": True,
            "source": "wttr.in",
            "result": (
                f"{city}（wttr.in）：{desc}，气温 {cur.get('temp_C')}℃（体感 {cur.get('FeelsLikeC')}℃），"
                f"湿度 {cur.get('humidity')}%，风 {cur.get('windspeedKmph')}km/h；"
                f"今日 {today.get('mintempC', '')}~{today.get('maxtempC', '')}℃"
            ),
        }
    except Exception as e:
        return {"ok": False, "error": f"wttr.in 不可达: {type(e).__name__}"}


def _tool_weather(city: str = "泸州") -> dict:
    """并发竞速：nmc（有站号表才出赛）vs wttr.in，谁先成功用谁；30 分钟缓存。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    key = (city or "泸州").strip()
    ck = key.lower()
    hit = _W_CACHE.get(ck)
    if hit and _now() - hit["ts"] < _W_TTL:
        out = dict(hit["value"])
        out["cached"] = True
        return out

    code, norm = _resolve_nmc(key)
    results, errors = [], []
    ex = ThreadPoolExecutor(2)
    try:
        futs = []
        if code:
            futs.append(ex.submit(_fetch_nmc, code, norm or key))
        else:
            errors.append(f"「{key}」不在 2522 城市站号表")
        futs.append(ex.submit(_fetch_wttr, key))
        for fut in as_completed(futs, timeout=4.6):
            try:
                v = fut.result()
            except Exception as e:
                errors.append(f"{type(e).__name__}")
                continue
            if v.get("ok"):
                results.append(v)
                break   # 首个成功即离场，不等慢源
            errors.append(v.get("error", ""))
    except Exception:
        errors.append("总超时 4.6s")
    finally:
        ex.shutdown(wait=False)   # 残余线程后台自然结束，不阻塞返回

    if results:
        v = results[0]
        v["city"] = key
        _W_CACHE[ck] = {"ts": _now(), "value": dict(v)}
        if len(_W_CACHE) > 200:  # 防涨
            _W_CACHE.pop(next(iter(_W_CACHE)))
        return v
    return {"ok": False, "error": f"天气源均不可用（{'; '.join(e for e in errors if e)}）。稍后再试，或换个城市名"}


# ============================================================
# 4b) guard_mode：值守布防/撤防（口头控制）
# ============================================================

def _tool_guard_mode(action: str = "status", mode: str = "") -> dict:
    """action: status | arm（布防，mode 可 away|night）| disarm（撤防回家）
    2026-12-08：布防时摄像头保持常开（安防不能有盲区），撤防后回到按需开启。"""
    from src.brain import guard

    if action == "arm":
        m = mode if mode in ("away", "night") else "away"
        g = guard.configure(mode=m)
        _sync_vision_guard(True)
        return {"ok": True, "result": f"已布防（{g['mode_cn']}），摄像头转为常开，陌生人会语音提醒并记录。祝顺利" if m == "night" else f"已布防（{g['mode_cn']}模式），摄像头转为常开。家里有人出现会提醒你，回来后记得说「我回来了」撤防"}
    if action == "disarm":
        g = guard.configure(mode="home")
        _sync_vision_guard(False)
        return {"ok": True, "result": "已撤防（在家模式），摄像头回到按需开启。欢迎回家"}
    g = guard.state()
    al = guard.events(1)
    recent = f"最近一条告警：{al[0]['msg']}（{al[0]['time']}）" if al else "暂无告警记录"
    return {"ok": True, "result": f"值守状态：{g['mode_cn']}（{g['since_cn']} 起），语音提醒{'开' if g['voice_alert'] else '关'}。{recent}"}


def _sync_vision_guard(armed: bool) -> None:
    """布防状态同步到感知端摄像头（布防=常开，撤防=回按需）；同 _ensure_camera 的主循环投递规矩"""
    try:
        from src.brain.api import ws as _ws
        from src.common import protocol

        dev = _ws.hub.first_online()
        if not dev:
            return
        loop = _ws._LOOP
        if not loop or loop.is_closed() or not loop.is_running():
            return
        import asyncio

        asyncio.run_coroutine_threadsafe(
            _ws.hub.send_to(dev, protocol.make(
                protocol.VISION_CONTROL, "brain", {"action": "guard", "armed": bool(armed)})),
            loop,
        ).result(timeout=5)
    except Exception:
        pass  # 感知端不在线时下次布防再同步


# ============================================================
# 4c) guard_history / check_stranger —— 陌生人历史回查 + 实时视线检查
#     数据源：events 审计流（kind=face_recognized 原始识别 / guard_alert 引擎告警）
#     铁律：仅判定结论，无任何图像留存；瞬时单帧如实标注疑似误检，不夸大
# ============================================================

def _fmt_hm(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def _tool_guard_history(hours: float = 24) -> dict:
    """hours: 回看窗口（1~72）。双源：识别流 face_recognized（原始）+ guard_alert（引擎防抖后）。"""
    try:
        hours = min(max(float(hours or 24), 1.0), 72.0)
    except (TypeError, ValueError):
        hours = 24.0
    since = _now() - hours * 3600
    since_hm = _dt.datetime.fromtimestamp(since).strftime("%m-%d %H:%M")

    # 源1：原始识别流里的生脸行（LIKE 预筛 + Python json 复核 verdict，双重防误伤）
    rec_rows: list[tuple] = []
    with_id = []
    try:
        c = db._conn()
        try:
            rec_rows = c.execute(
                "SELECT ts, data FROM events WHERE ts>=? AND kind='face_recognized' "
                "AND (data LIKE '%stranger%' OR data LIKE '%suspect%') ORDER BY ts ASC LIMIT 5000",
                (since,),
            ).fetchall()
            with_id = c.execute(
                "SELECT ts, data FROM events WHERE ts>=? AND kind='guard_alert' ORDER BY ts ASC LIMIT 500",
                (since,),
            ).fetchall()
        finally:
            c.close()
    except Exception as e:
        return {"ok": False, "error": f"审计库读取失败: {type(e).__name__}"}

    faces = []
    for ts, data in rec_rows:
        try:
            d = json.loads(data or "{}")
        except Exception:
            continue
        if d.get("verdict") in ("stranger", "suspect"):
            faces.append((ts, d))
    alerts = []
    for ts, data in with_id:
        try:
            alerts.append((ts, json.loads(data or "{}")))
        except Exception:
            pass

    # 聚类：相邻记录间隔 ≤60s 归为同一出现片段
    eps = []
    for ts, d in faces:
        cur = eps[-1] if eps else None
        if cur and ts - cur["end"] <= 60:
            cur["end"] = ts
            cur["frames"] += 1
            v = d.get("verdict")
            cur["v"][v] = cur["v"].get(v, 0) + 1
            cur["det"] = max(cur["det"], float(d.get("det") or 0))
            cur["sim"] = max(cur["sim"], float(d.get("sim") or 0))
        else:
            eps.append({
                "start": ts, "end": ts, "frames": 1, "det": float(d.get("det") or 0),
                "sim": float(d.get("sim") or 0), "v": {d.get("verdict"): 1},
            })

    lines = [f"【陌生人历史回查 · 近 {hours:g} 小时（{since_hm} 起）】"]
    if not eps:
        lines.append("原始识别流：未检出过陌生人或疑似面孔。")
    else:
        lines.append(f"原始识别流：共 {len(eps)} 个出现片段 ——")
        for i, e in enumerate(eps, 1):
            span = max(e["end"] - e["start"], 0.0)
            vtxt = "/".join(f"{k}×{n}" for k, n in e["v"].items())
            detail = (
                f"{i:>2}. {_fmt_hm(e['start'])} ~ {_fmt_hm(e['end'])}："
                f"持续约 {span:.0f} 秒，{e['frames']} 帧，判定 {vtxt}，检测分最高 {e['det']:.2f}"
            )
            if e["frames"] <= 2 or span < 3:
                detail += " —— 仅一两帧，属识别瞬时不稳（如侧脸/低头/遮挡），未必真的有陌生人"
            lines.append(detail)
    if not alerts:
        lines.append("值守告警：无（该时段未触发过布防告警）。")
    else:
        lines.append(f"值守引擎告警：{len(alerts)} 条 ——")
        for ts, a in alerts:
            lines.append(
                f"   {_fmt_hm(ts)} [{a.get('mode','')}模式] "
                f"{'告警' if a.get('level')=='alert' else '家人通知'}：{a.get('name','')}（{a.get('verdict','')}）"
            )
    lines.append("口径说明：识别流为每秒原始判定（含误检）；引擎告警为防抖后确认的正式事件。均仅存结论，不留任何图像。")
    return {"ok": True, "result": "\n".join(lines)}


def _tool_check_stranger() -> dict:
    """实时视线检查：摄像头默认关——先临时唤起，等 1~2 帧识别流再判定。"""
    from src.brain.api.routes import VISION_STATE

    cam = VISION_STATE.get("camera")
    if (not cam or _now() - (cam.get("ts") or 0) > 12):
        if not _ensure_camera(45):
            return {"ok": False, "error": "感知端/摄像头不在线（start.ps1 后生效），暂时无法看画面"}
        import time as _t

        deadline = _t.time() + 8
        while _t.time() < deadline:
            cam = VISION_STATE.get("camera")
            if cam and _now() - (cam.get("ts") or 0) <= 12 and VISION_STATE.get("person"):
                break
            _t.sleep(1.0)
    cam = VISION_STATE.get("camera")
    if not cam or _now() - (cam.get("ts") or 0) > 12:
        return {"ok": False, "error": "摄像头开了但没回报画面（设备被占/未接），暂时无法看"}
    p = VISION_STATE.get("person")
    if not p or _now() - p.get("ts", 0) > 6:
        return {"ok": True, "result": "刚看过镜头：当前画面里没有人。"}

    sim = round((p.get("similarity") or 0) * 100)
    det = p.get("detect_score")
    v = p.get("verdict")
    if v == "stranger":
        return {"ok": True, "result": f"镜头里有一张未被识别的面孔（陌生人判定，不是任何已注册成员），检测分 {det}，最高相似度 {sim}%（对不上库内成员）。如非预期，请注意现场。"}
    if v == "suspect":
        return {"ok": True, "result": f"镜头里的人疑似「{p.get('name')}」（相似度 {sim}%）但未达确认标准，建议人工看一眼。"}
    return {"ok": True, "result": f"镜头里是「{p.get('name')}」（已确认成员，相似度 {sim}%）。当前画面没有陌生人。"}


# ============================================================
# 4e) code_dir —— 代码库目录导航（只读，给码农小桌/主控找文件用）
# ============================================================

def _tool_code_dir(path: str = "") -> dict:
    from src.brain import code_task

    return code_task.list_code(path or "")


# ============================================================
# 4d) code_edit —— 自我修改工作台入口（授权→预览→确认写盘→同意重启→回滚）
# ============================================================

def _tool_code_edit(phase: str = "status", summary: str = "", ops: list | None = None, token: str = "", path: str = "", offset: int = 0, limit: int = 0) -> dict:
    """
    phase:
      status          查看授权开关与最近任务（含等待确认/等待重启的任务）
      read            读白名单文件（offset/limit 可按行分页，find 锚点用）
      preview         提交修改清单，返回改动预览+预览令牌（需管理页开启授权）
      execute         用户明确同意后，带令牌写盘；返回重启令牌，停在“等重启”
      restart         用户同意重启后，带重启令牌调度重启
      decline_restart 用户说先不重启
      rollback        回滚最近一次已写盘的修改
    """
    from src.brain import code_task

    ph = (phase or "status").strip().lower()
    if ph == "read":
        r = code_task.read_file(path or "", int(offset or 0), int(limit or 0))
        if not r.get("ok"):
            return r
        content = r["content"]
        if offset or limit:
            return {"ok": True, "result": content, "note": (
                f"{r['path']} 分页内容（行号在每行开头，格式 行号|内容）。"
                "find 锚点从可见行里逐字复制，不含行号前缀和竖线。")}
        if len(content) > 5200:
            # 头 60% + 尾 40% 拼接：改文件末尾时 LLM 也看得到结尾锚点
            head, tail = content[:3100], content[-1900:]
            content = head + "\n…（中间段落省略…）\n" + tail
            note = (f"文件较长（共 {r.get('total_lines', '?')} 行），中间段落已省略。"
                    "要改中段的锚点，用 offset/limit 分页读（如 offset=100, limit=80，行号从 1 开始）。"
                    "find 锚点必须取自本回复可见部分。")
        else:
            note = "find 锚点必须逐字取自本回复"
        return {"ok": True, "result": content, "note": f"{r['path']}（{r['bytes']} 字节）。{note}"}
    if ph == "preview":
        return code_task.preview(summary or "", ops or [])
    if ph == "execute":
        return code_task.execute(token or "")
    if ph == "restart":
        return code_task.restart(token or "")
    if ph == "decline_restart":
        return code_task.decline_restart()
    if ph == "rollback":
        return code_task.rollback_latest()
    if ph == "status":
        st = code_task.state()
        # —— 意图自愈：有待办任务时主动交回对应令牌（LLM 偶发漏传参数，可同轮补正）——
        if st["tasks"]:
            t0 = st["tasks"][0]
            if t0["status"] == "waiting_confirm":
                tok = (code_task._TOKENS.get(t0["id"]) or {}).get("preview")
                if tok:
                    return {"ok": True, "result": (
                        f"当前有待确认任务 {t0['id']}：{t0['summary'][:80]}。"
                        f"确认令牌：{tok}。若用户已明确同意执行，用 phase=execute + 该令牌；"
                        f"未同意就继续等用户表态，不要重复 preview，也不要把令牌念给用户。"
                    )}
            elif t0["status"] in ("waiting_restart", "paused_restart"):
                tok = (code_task._TOKENS.get(t0["id"]) or {}).get("restart")
                if tok:
                    return {"ok": True, "result": (
                        f"任务 {t0['id']} 已写盘（{t0['status_cn']}）。"
                        f"重启令牌：{tok}。用户同意重启就 phase=restart + 该令牌；"
                        f"用户说先不用就 phase=decline_restart（改动等下次重启自动生效）。"
                    )}
        cur = {
            "授权": "开" if st["authorized"] else "关",
            "最近任务": st["tasks"][0] if st["tasks"] else None,
        }
        if st.get("pending_report"):
            return {"ok": True, "result": f"最近一次修改结果：{st['pending_report']}"}
        t = cur["最近任务"]
        if t:
            return {"ok": True, "result": (
                f"代码修改授权：{cur['授权']}。最近任务：{t['id']}（{t['status_cn']}）— {t['summary'][:80]}。"
                f"涉及 {len(t.get('files', []))} 个文件。"
            )}
        return {"ok": True, "result": f"代码修改授权：{cur['授权']}。还没有任何修改任务。"}
    return {"ok": False, "error": "phase 取值 status|preview|execute|restart|decline_restart|rollback"}


# ============================================================
# 5) organize_desktop —— dry-run / execute / undo
# ============================================================

def _organize_digest(scope: list, plan: dict) -> str:
    return hashlib.md5(json.dumps({"s": scope, "p": plan}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _organize_dirs() -> list:
    s = _sec_setting()
    dirs = []
    for d in s.get("organize_dirs", ["~/Desktop"]):
        import os

        p = Path(os.path.expanduser(str(d)))
        if p.exists():
            dirs.append(p)
    return dirs


CAT_MAP = {
    "文档": {".doc", ".docx", ".pdf", ".txt", ".md", ".xls", ".xlsx", ".ppt", ".pptx", ".csv"},
    "图片": {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".heic"},
    "视频": {".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv"},
    "音乐": {".mp3", ".flac", ".wav", ".ogg", ".m4a"},
    "压缩包": {".zip", ".rar", ".7z", ".tar", ".gz"},
    "安装包": {".exe", ".msi", ".apk"},
}


def _classify(p: Path) -> str:
    ex = p.suffix.lower()
    for cat, exts in CAT_MAP.items():
        if ex in exts:
            return cat
    return "其他"


def _tool_organize(phase: str = "preview", scope: str = "desktop", token: str = "") -> dict:
    """scope: desktop | downloads | both（受安全授权页目录集约束）"""
    if scope not in ("desktop", "downloads", "both"):
        return {"ok": False, "error": "scope 取值 desktop|downloads|both"}
    dirs = _organize_dirs()
    picked = []
    for d in dirs:
        dl = d.name.lower()
        if (scope in ("desktop", "both") and "desktop" in dl) or (scope in ("downloads", "both") and "download" in dl):
            picked.append(d)
    if not picked:
        return {"ok": False, "error": "安全授权里没有启用对应目录（去管理窗口-安全授权勾选并保存）"}

    s = _sec_setting()
    exclude = set(s.get("organize_exclude", []))
    skip_new_days = 3   # 最近 3 天新建的不动（正在用的文件）

    items = []
    for d in picked:
        for f in sorted(d.iterdir()):
            if not f.is_file():
                continue
            if f.suffix.lower() in exclude or f.name in exclude or f.name.startswith("."):
                continue
            try:
                import time as _t

                if _t.time() - f.stat().st_mtime < skip_new_days * 86400:
                    continue
                if (datetime.datetime.now() - datetime.datetime.fromtimestamp(f.stat().st_ctime)).days < skip_new_days:
                    continue
            except Exception:
                pass
            cat = _classify(f)
            items.append({
                "src": str(f), "name": f.name, "cat": cat,
                "dir": picked[0].name if picked else "",
                "dst": str(picked[0] / "整理" / cat / f.name),
            })
    plan = {"move": items[:80], "total": len(items)}

    if phase != "execute":
        # dry-run：给摘要 + 一次性令牌
        digest = _organize_digest(scope, {"n": len(items), "first": items[0]["src"] if items else ""})
        tok = issue_token("organize_desktop", digest)
        preview = [
            {"file": i["name"], "to": i["cat"], "size_kb": _try_kb(i["src"])}
            for i in items[:12]
        ]
        return {
            "ok": True,
            "phase": "preview",
            "result": json.dumps({
                "count": len(items),
                "sample": preview,
                "token": tok,
                "hint": f"预览完成：共 {len(items)} 个文件待归类。将 token 传回来并以 phase=execute 执行；用户口头确认后才能执行",
            }, ensure_ascii=False),
        }

    # execute：消费令牌 + 兜底回收站式移动（移动不可逆?——移动可逆，但落到“整理”子目录；
    # manifest 记录 src→dst 支持撤销）
    digest = _organize_digest(scope, {"n": len(items), "first": items[0]["src"] if items else ""})
    ok, msg = spend_token("organize_desktop", digest, token or "")
    if not ok:
        return {"ok": False, "error": msg}

    moved, manifest = 0, []
    for it in items[:80]:
        try:
            src = Path(it["src"])
            dst = Path(it["dst"])
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():   # 重名加序号
                dst = dst.with_name(f"{dst.stem}_{int(_now()*1000)%99999}{dst.suffix}")
            src.rename(dst)
            manifest.append({"src": str(src), "dst": str(dst)})
            moved += 1
        except Exception as e:
            db.log_event("organize_err", {"f": it["src"], "e": str(e)[:80]})
    # 写 manifest（可撤销）
    if manifest:
        mid = int(_now() * 1000) % 1000000
        mf = db.get_setting("organize_manifests", [])
        mf.append({"id": mid, "ts": _now(), "moves": manifest})
        db.set_setting("organize_manifests", mf[-20:])
    db.log_event("organize_executed", {"scope": scope, "moved": moved})
    return {"ok": True, "phase": "execute", "result": f"已整理 {moved} 个文件到「整理/」分类目录，说\"撤销刚才的整理\"可还原"}


def _tool_undo_organize() -> dict:
    mf = db.get_setting("organize_manifests", [])
    if not mf:
        return {"ok": False, "error": "没有可撤销的整理记录"}
    last = mf[-1]
    back = 0
    for mv in last.get("moves", []):
        try:
            s, d = Path(mv["src"]), Path(mv["dst"])
            if d.exists():
                s.parent.mkdir(parents=True, exist_ok=True)
                if s.exists():
                    s = s.with_name(f"{s.stem}_还原{int(_now()*1000)%9999}{s.suffix}")
                d.rename(s)
                back += 1
        except Exception:
            pass
    mf.pop()
    db.set_setting("organize_manifests", mf)
    db.log_event("organize_undone", {"restored": back})
    return {"ok": True, "result": f"已还原 {back} 个文件到原位置"}


def _try_kb(p) -> int:
    try:
        return Path(p).stat().st_size // 1024
    except Exception:
        return 0


# ============================================================
# 6) clean_disk —— 白名单 + dry-run + 回收站
# ============================================================

CLEAN_TARGETS = {
    "temp": ("系统临时目录 %TEMP%", lambda: [Path(__import__("os").environ.get("TEMP", ""))] if __import__("os").environ.get("TEMP") else []),
    "browser_cache": ("浏览器缓存", lambda: _browser_cache_dirs()),
    "thumbnails": ("缩略图缓存", lambda: [Path.home() / "AppData" / "Local" / "Microsoft" / "Windows" / "Explorer"]),
}


def _browser_cache_dirs() -> list:
    base = Path.home() / "AppData" / "Local"
    out = []
    for bid in ("Google/Chrome/User Data/Default/Cache", "Google/Chrome/User Data/Default/Code Cache",
                "Microsoft/Edge/User Data/Default/Cache", "Microsoft/Edge/User Data/Default/Code Cache"):
        p = base / bid
        if p.exists():
            out.append(p)
    return out


def _clean_digest(target: str, n: int) -> str:
    return hashlib.md5(f"{target}:{n}".encode()).hexdigest()[:16]


def _tool_clean(phase: str = "preview", target: str = "temp", token: str = "") -> dict:
    s = _sec_setting()
    enabled = (s.get("clean_targets") or {})
    allowed = {k for k, v in enabled.items() if v}
    if target not in CLEAN_TARGETS or target not in allowed:
        return {"ok": False, "error": f"「{target}」未在安全授权中启用（管理窗口-安全授权勾选后保存）"}

    label, dirs_fn = CLEAN_TARGETS[target]
    dirs = [d for d in dirs_fn() if d and d.exists()]
    if not dirs:
        return {"ok": False, "error": f"{label}：没有可清理的目录"}

    # 扫描（只统计，不动文件）
    files, total = [], 0
    for d in dirs:
        for f in sorted(d.rglob("*")):
            if f.is_file():
                try:
                    sz = f.stat().st_size
                except Exception:
                    continue
                total += sz
                files.append(str(f))
                if len(files) >= 400:
                    break
        if len(files) >= 400:
            break

    n = len(files)
    gb = total / 1024 ** 3
    if phase != "execute":
        digest = _clean_digest(target, n)
        tok = issue_token("clean_disk", digest)
        return {
            "ok": True, "phase": "preview",
            "result": json.dumps({
                "target": label, "files": n, "size_gb": round(gb, 2),
                "token": tok,
                "hint": "预览完成（文件数/体积）。待用户确认后传 token 以 phase=execute 执行；删除进回收站",
            }, ensure_ascii=False),
        }

    ok, msg = spend_token("clean_disk", _clean_digest(target, n), token or "")
    if not ok:
        return {"ok": False, "error": msg}

    # 删除 = 回收站（send2trees 缺失时以系统回收站 API 兜底：微软.VisualBasic FileSystem）
    deleted, freed, errs = 0, 0, 0
    for fp in files:
        try:
            sz = Path(fp).stat().st_size
        except Exception:
            continue
        if _to_recycle_bin(fp):
            deleted += 1
            freed += sz
        else:
            errs += 1
    db.log_event("clean_executed", {"target": target, "deleted": deleted, "freed_mb": freed // 1048576, "errs": errs})
    return {"ok": True, "phase": "execute", "result": f"已清理 {deleted} 个文件，释放 {freed//1048576}MB（已进回收站，可从回收站找回）"}


def _to_recycle_bin(path_str: str) -> bool:
    """进回收站——不是直接删。双重实现兜底。"""
    try:
        import send2trash  # type: ignore

        send2trash.send2trash(path_str)
        return True
    except ImportError:
        pass
    except Exception:
        return False
    try:
        import Microsoft.VisualBasic  # type: ignore
        from Microsoft.VisualBasic import FileIO  # type: ignore

        FileIO.FileSystem.DeleteFile(
            path_str, FileIO.UIOption.OnlyErrorDialogs,
            FileIO.RecycleOption.SendToRecycleBin,
        )
        return True
    except Exception:
        return False


# ============================================================
# 6b) download_file —— 用户授权的网络下载（任务闭环的执行手段）
#     安全：仅 http(s)；扩展名白名单（拒绝可执行/脚本）；≤200MB 流式；
#           重名不覆盖；默认存 ~/Downloads/xiaozhuo/
# ============================================================

_DL_EXT_OK = {".mp3", ".flac", ".wav", ".m4a", ".ogg", ".jpg", ".jpeg", ".png",
              ".gif", ".webp", ".pdf", ".txt", ".md", ".csv", ".json", ".zip", ".7z", ".rar"}
_DL_MAX = 200 * 1024 * 1024


def _tool_download_file(url: str = "", dest_dir: str = "", filename: str = "") -> dict:
    """用户明确要求下载某个链接时用（如：给直链下歌到曲库）。"""
    import requests as rq

    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return {"ok": False, "error": "只支持 http/https 链接，把完整链接发给我"}
    name = (filename or url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "download.bin").strip()
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext not in _DL_EXT_OK:
        return {"ok": False, "error": (
            f"「{ext or name}」不在可下载格式里（支持音乐/图片/文档/压缩包等常规格式；"
            "exe/msi 可执行文件不代下，怕病毒，建议你手动去官网下载）"
        )}
    dd = (dest_dir or "").strip()
    if dd in ("music", "music/", "曲库"):
        from src.common.paths import PROJECT_ROOT

        d = PROJECT_ROOT / "music"
    else:
        d = Path((dd or "~/Downloads/xiaozhuo").replace("\\", "/")).expanduser()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return {"ok": False, "error": f"目标目录建不了: {e}"}
    # 重名不覆盖
    final = d / name
    i = 1
    while final.exists():
        final = d / f"{Path(name).stem}({i}){Path(name).suffix}"
        i += 1
    try:
        with rq.get(url, stream=True, timeout=(10, 30),
                    headers={"User-Agent": "xiaozhuo-agent"}, allow_redirects=True) as r:
            if r.status_code != 200:
                return {"ok": False, "error": f"下载失败：服务器返回 {r.status_code}"}
            size = 0
            with open(final, "wb") as f:
                for chunk in r.iter_content(1024 * 256):
                    size += len(chunk)
                    if size > _DL_MAX:
                        f.close()
                        final.unlink(missing_ok=True)
                        return {"ok": False, "error": "超过 200MB 上限，已中止"}
                    f.write(chunk)
    except Exception as e:
        final.unlink(missing_ok=True)
        return {"ok": False, "error": f"下载失败: {type(e).__name__}（检查链接能不能直接打开）"}
    db.log_event("downloaded_file", {"name": final.name, "mb": size // 1048576, "to": str(d)})
    return {"ok": True, "result": f"已下载「{final.name}」（{size // 1048576}MB）到 {final.parent}，可以直接用了"}


register(
    "download_file", "下载网络文件到本机（用户明确要求时用，比如给直链下载音乐到曲库 music/、下载图片文档）。常规格式白名单内、≤200MB、重名不覆盖；exe 可执行文件不代下",
    {"url": "完整直链 http(s)", "dest_dir": "保存目录（音乐传 music/，默认 ~/Downloads/xiaozhuo/）", "filename": "文件名，可空=取链接尾段"},
    _tool_download_file, dangerous=False, timeout=600,   # 大文件慢网
)


# ============================================================
# 7) 注册（模块导入即注册，chat.py import 时生效）
# ============================================================

register(
    "play_music", "播放本地曲库的音乐（music/ 文件夹）。用户说放歌/来点音乐/放某首歌时用",
    {"query": "歌名或关键词，可为空", "action": "play|list|stop，默认play", "shuffle": "随机，true/false"},
    _tool_play_music,
)


def _tool_set_tts_speed(speed: float = 0, delta: float = 0) -> dict:
    """调节小桌说话语速（2026-12-11）。speed 绝对值 / delta 相对增减，二选一。"""
    from src.brain.engines import tts_engine

    cur = tts_engine.get_speed()
    try:
        if delta:
            new = tts_engine.set_speed(cur + float(delta))
        elif speed:
            new = tts_engine.set_speed(float(speed))
        else:
            return {"ok": True, "result": (
                f"当前语速 {cur}（1.0 常速，0.5~2.0）。调快传 delta=0.1~0.2 或 speed=目标值；"
                f"「恢复正常」传 speed=1.0。")}
    except (TypeError, ValueError):
        return {"ok": False, "error": "speed/delta 需要是数字"}
    db.log_event("tts_speed_set", {"from": cur, "to": new})
    return {"ok": True, "result": f"语速已从 {cur} 调到 {new}，下一句话立即生效。用新语速向用户说一句话确认效果。"}


register(
    "set_tts_speed",
    "调节小桌说话的语速（2026-12-11）：用户说「说快一点/慢一点/语速恢复正常/你说话太慢了」时用。"
    "speed=目标语速（0.5~2.0，1.0 常速，1.2 稍快，0.8 稍慢）；或 delta=相对增减（如 0.1、-0.1）。"
    "调完下一句立即生效，务必说句话让用户听听新语速合不合适。",
    {"speed": "目标语速 0.5~2.0，可空", "delta": "相对增减如 0.1/-0.1，可空；与 speed 二选一"},
    _tool_set_tts_speed, timeout=10,
)
register(
    "tell_story", "让小桌自己写故事讲给用户（长篇幅许可获取）",
    {"theme": "主题", "audience": "受众，如：3岁孩子", "length": "短|中|长"},
    _tool_tell_story,
)
register(
    "find_person",
    "看摄像头画面里现在有谁、在什么位置。摄像头默认关闭，此工具会自动临时打开（约45秒后自动关，不影响你）。"
    "用户问「我是谁/她是谁/他是谁/现在有谁/看看谁在/帮我找下××」时必用",
    {"name": "要找的称呼，可空=看在场有谁"},
    _tool_find_person,
)
register(
    "weather", "查询城市实况天气（nmc 官方站 2522 城市毫秒级，wttr.in 兜底，免密钥）",
    {"city": "城市名，支持市/县/区全称或简称，默认泸州"},
    _tool_weather,
)
register(
    "guard_mode", "值守模式开关：用户说「我要出门了/布防/看好家」→ arm（白天默认away，说「我要睡了/晚安」也 arm 且 mode=night）；说「我回来了/到家了/撤防」→ disarm；问「值守状态」→ status",
    {"action": "arm|disarm|status", "mode": "布防目标模式 away|night，默认 away"},
    _tool_guard_mode,
)
register(
    "guard_history", "回查陌生人出现的历史记录（审计库）。用户问「今天/昨晚/最近有没有陌生人来过」「上次陌生人什么时候」「查一下历史值守记录」时必用",
    {"hours": "回看小时数：默认24，可到72；问今天=24、最近三天=72"},
    _tool_guard_history,
)
register(
    "check_stranger",
    "立即看当前镜头画面有没有陌生人（实时视线检查）。摄像头默认关闭，此工具会自动临时打开（约45秒后自动关）。"
    "用户说「看看现在镜头里/现在家里有生人吗/帮我看看周围/当前画面」时必用",
    {},
    _tool_check_stranger,
)
register(
    "code_edit", "修改小桌自己的代码（Phase7 自我修改）。流程固定：phase=preview 拿清单+令牌→复述给用户要确认→用户同意后 phase=execute+token 写盘→**必须单独问用户是否现在重启**，同意才 phase=restart+返回的重启令牌，用户说先不用则 phase=decline_restart。用户要求撤销时 phase=rollback。read 阶段支持 offset/limit 按行分页（行长这样：123|内容，锚点不带行号前缀）；长文件改中段必须先分页读到锚点原文。改前可先用 code_dir 定位。授权开关在管理窗口「编程」页。",
    {"phase": "status|read|preview|execute|restart|decline_restart|rollback",
     "summary": "本次修改目的（一句话）",
     "ops": "改动列表 [{file, mode: replace|create, find, new, note?, replace_all?}]，find 为文件里逐字一致的锚点",
     "token": "preview/execute/restart 阶段的令牌",
     "path": "read 阶段要读的白名单文件路径",
     "offset": "read 分页起始行号（1 起，可选）；需读中段时用",
     "limit": "read 分页行数（可选，默认 150，最大 400）"},
    _tool_code_edit, dangerous=True, timeout=120,   # execute 写盘+健康检查
)
register(
    "code_dir", "查看小桌自身代码库的目录结构（只读导航）。不知道目标文件在哪、或想了解代码库组成时先用它；path 空列四大入口，也可写如 src/brain、src/brain/tools、src/sensor 列对应子树。文件路径一律相对项目根目录（如 src/brain/chat.py）。",
    {"path": "要列的目录（可空=入口概览）"},
    _tool_code_dir, dangerous=False,
)
register(
    "organize_desktop", "整理桌面/下载目录的文件（按类型归类到「整理」文件夹）。危险操作：必须先 phase=preview 获得token，用户确认后才能 phase=execute",
    {"phase": "preview|execute", "scope": "desktop|downloads|both", "token": "preview 返回的确认令牌，execute 必填"},
    _tool_organize, dangerous=True, timeout=180,
)
register(
    "undo_organize", "撤销最近一次文件整理（还原到原位置）",
    {},
    _tool_undo_organize, dangerous=False,
)
register(
    "clean_disk", "清理磁盘垃圾（仅限安全授权启用的项目）。危险操作：必须先 preview 获得token，用户确认后才能 execute；删除进回收站",
    {"phase": "preview|execute", "target": "temp|browser_cache|thumbnails", "token": "preview 返回的确认令牌，execute 必填"},
    _tool_clean, dangerous=True, timeout=180,
)
