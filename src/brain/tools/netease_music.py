# -*- coding: utf-8 -*-
"""网易云音乐 SDK（自研 weapi 直连，2026-12-10）

背景：pyncm 已停更删库、PyPI 下架；本模块按公开的 web weapi 协议自实现，
全链路已实测（2026-12-10）：游客登录 → 搜索 → 拿 128k mp3 直链 → 下载验证。

链路（全部走 https://music.163.com/weapi/…，AES+RSA 混合加密）：
    1. 游客登录 /weapi/register/anonimous（deviceId 固定 "pyncm!" 最稳，拿 MUSIC_A cookie）
    2. 搜索    /weapi/search/get（type=1 歌曲；cloudsearch/get/web 已对游客返回 50000005）
    3. 直链    /weapi/song/enhance/player/url（br=128000 → 128k mp3 整首；320k 会顶到
               播放链 12MB 上限，不用；VIP 歌 fee=1 游客态 url=None 无试听）

产品语义：
    - action=search       搜索返回歌单列表（含 fee 标注：0/8=可下载 1=VIP 需账号）
    - action=download     按 song_id 下载 mp3 到 music/ 曲库（重名不覆盖、流式、≤30MB）
    - action=grab         一步到位：搜索→挑第一首可下载的→入库（LLM 找歌主路径）
依赖：requests + pycryptodome（.venv 均已有），零新增。
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import threading
import time
from pathlib import Path

import requests as rq
from Crypto.Cipher import AES

from src.brain import db
from src.brain.tools.registry import register
from src.common.paths import PROJECT_ROOT

HOST = "https://music.163.com"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
_BR = 128000                       # 128k mp3：整首 ~4MB，播放链 12MB 上限内
_MAX_MB = 30                       # 单曲下载上限（超限视为异常响应）

# ---- weapi 三件套（公开协议固定常量，与所有第三方实现同源）----
_RSA_N = int(
    "00e0b509f6259df8642dbc35662901477df22677ec152b5ff68ace615bb7b725152b3ab17a876aea8a5aa76"
    "d2e417629ec4ee341f56135fccf695280104e0312ecbda92557c93870114af6c9d05c4f7f0c3685b7a46bee"
    "255932575cce10b424d813cfe4875d3e82047b97ddef52741d546b8e289dc6935b3ece0462db0a22b8e7", 16)
_AES_KEY = b"0CoJUm6Qyw8W8jud"
_AES_IV = b"0102030405060708"
_BASE62 = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_XOR_KEY = b"3go8&$8*3*3h0k(2)2"   # 游客 deviceId 混淆键（cloudmusic.dll 逻辑）


def _pad(s: bytes) -> bytes:
    n = 16 - len(s) % 16
    return s + bytes([n]) * n


def _weapi(payload: dict) -> dict:
    """weapi 加密：AES(key,fixed-key) → AES(random-key) → RSA(random-key)。"""
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    secret = "".join(random.choice(_BASE62) for _ in range(16))
    p1 = base64.b64encode(AES.new(_AES_KEY, AES.MODE_CBC, _AES_IV).encrypt(_pad(text)))
    p2 = base64.b64encode(AES.new(secret.encode(), AES.MODE_CBC, _AES_IV).encrypt(_pad(p1)))
    m = int.from_bytes(secret[::-1].encode(), "big")
    return {"params": p2.decode(), "encSecKey": format(pow(m, 65537, _RSA_N), "0>256x")}


def _dll_id(devid: str) -> str:
    xored = bytes(c ^ _XOR_KEY[i % len(_XOR_KEY)] for i, c in enumerate(devid.encode()))
    return base64.b64encode(hashlib.md5(xored).digest()).decode()


# ============================================================
# 游客会话（模块级单例；登录失败/失效自动重登，线程安全）
# ============================================================

class _GuestSession:
    def __init__(self):
        self._s: rq.Session | None = None
        self._ts = 0.0
        self._lock = threading.Lock()

    def _ensure(self) -> rq.Session:
        """返回已登录的 session；session 存活期内复用（省一次登录往返）。"""
        with self._lock:
            if self._s and time.time() - self._ts < 3600:
                return self._s
            s = rq.Session()
            s.headers.update({"User-Agent": _UA, "Referer": HOST,
                              "Content-Type": "application/x-www-form-urlencoded",
                              "X-Real-IP": "118.88.88.88"})   # 防海外 460 风控，国内无害
            s.get(HOST, timeout=10)                             # 预热拿 NMTID
            devid = "pyncm!"                                    # 实测稳定值
            username = base64.b64encode(f"{devid} {_dll_id(devid)}".encode()).decode()
            r = s.post(HOST + "/weapi/register/anonimous",
                       data=_weapi({"username": username, "csrf_token": ""}), timeout=15)
            code = (r.json() or {}).get("code")
            if code != 200:
                raise RuntimeError(f"游客登录失败 code={code}")
            self._s, self._ts = s, time.time()
            db.log_event("netease_login", {"code": code})
            return s

    def post(self, path: str, payload: dict) -> dict:
        """带自动重登的 weapi POST：401/301/cookie 失效时重登一次再试。"""
        for attempt in (1, 2):
            s = self._ensure()
            r = s.post(HOST + path, data=_weapi({**payload, "csrf_token": ""}), timeout=15)
            try:
                j = r.json()
            except Exception:
                raise RuntimeError(f"网易接口非 JSON 响应（HTTP {r.status_code}）")
            # 冷知识：session 失效常见 301（未登录）/401/-2（cookie 过期）
            if j.get("code") not in (301, 401, -2) or attempt == 2:
                return j
            with self._lock:                                    # 丢弃旧 session 强制重登
                self._s, self._ts = None, 0.0
        return {}


_g = _GuestSession()


# ============================================================
# 核心动作
# ============================================================

def _fmt_song(x: dict) -> dict:
    artists = x.get("ar") or x.get("artists") or []
    fee = x.get("fee")
    return {
        "id": x.get("id"),
        "name": x.get("name"),
        "artist": "/".join(a.get("name", "?") for a in artists[:3]),
        "album": (x.get("al") or x.get("album") or {}).get("name", ""),
        "duration_s": round(x.get("dt", 0) / 1000),
        "fee": fee,
        "fee_cn": {0: "免费", 1: "VIP需账号", 4: "付费专辑", 8: "非会员可听(低音质)"}.get(fee, str(fee)),
    }


def nc_search(query: str, limit: int = 8) -> dict:
    j = _g.post("/weapi/search/get", {"s": query, "type": 1, "limit": min(int(limit or 8), 20), "offset": 0})
    if j.get("code") != 200:
        return {"ok": False, "error": f"搜索失败 code={j.get('code')}（网络抖动或风控，稍后再试）"}
    songs = (j.get("result") or {}).get("songs") or []
    if not songs:
        return {"ok": False, "error": f"网易没有搜到「{query}」相关歌曲（关键词换个写法试试）"}
    return {"ok": True, "result": json.dumps(
        {"keyword": query, "count": len(songs),
         "songs": [_fmt_song(x) for x in songs[:limit]]}, ensure_ascii=False)}


def _pick_free(songs: list[dict], query: str = "") -> dict | None:
    """优选可下载曲目：优先 fee=0（纯免费），次选 fee=8（非会员可听）；VIP(1)/付费专辑(4) 不选。
    同 fee 组内：优先歌名精确等于关键词主体（排除 remix/beat/翻唱花活版），其次歌名包含。"""
    kw = next((w for w in (query or "").split() if w), "")
    clean = lambda s: s.replace("\u200b", "").replace(" ", "").strip("\"'\u201c\u201d“”‘’")
    for fee_ok in (0, 8):
        cand = [x for x in songs if x.get("fee") == fee_ok]
        if not cand:
            continue
        for x in cand:
            if clean(x.get("name") or "") == clean(kw):        # 名字精确＝关键词主体
                return x
        for x in cand:
            if kw and kw in (x.get("name") or ""):             # 名字含关键词
                return x
        return cand[0]                                          # 组内按搜索相关度序
    return None


def nc_url(song_id: int) -> dict:
    """拿播放直链（128k mp3）。VIP 歌游客态 url=None。"""
    j = _g.post("/weapi/song/enhance/player/url", {"ids": [int(song_id)], "br": _BR})
    if j.get("code") != 200:
        return {"ok": False, "error": f"取直链失败 code={j.get('code')}"}
    d = (j.get("data") or [{}])[0]
    if not d.get("url"):
        fee = d.get("fee")
        if fee == 1:
            return {"ok": False, "error": "这是 VIP 歌曲，游客身份拿不到音频（免费音源已试过）"}
        return {"ok": False, "error": f"该歌无可用音源（br={d.get('br')} fee={fee}）"}
    return {"ok": True, "url": d["url"], "size": d.get("size"), "type": d.get("type")}


def _safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", s).strip()[:80] or "song"


def nc_download(song_id: int, name: str = "", artist: str = "") -> dict:
    """下载整首 mp3 到 music/ 曲库，返回可直接播放的文件信息。"""
    u = nc_url(song_id)
    if not u.get("ok"):
        return u
    if (u.get("type") or "mp3") != "mp3":
        return {"ok": False, "error": f"该歌音源是 {u.get('type')} 格式（播放链暂只认 mp3/wav/flac，跳过）"}
    d = PROJECT_ROOT / "music"
    d.mkdir(parents=True, exist_ok=True)
    stem = _safe_name(f"{name}_{artist}" if artist else name) or f"netease_{song_id}"
    final = d / f"{stem}.mp3"
    i = 1
    while final.exists():                                        # 重名不覆盖
        final = d / f"{stem}({i}).mp3"
        i += 1
    try:
        with rq.get(u["url"], stream=True, timeout=(10, 60),
                    headers={"User-Agent": _UA}) as r:
            if r.status_code != 200:
                return {"ok": False, "error": f"下载失败：音源服务器返回 {r.status_code}"}
            size = 0
            with open(final, "wb") as f:
                for chunk in r.iter_content(1024 * 256):
                    size += len(chunk)
                    if size > _MAX_MB * 1024 * 1024:
                        f.close()
                        final.unlink(missing_ok=True)
                        return {"ok": False, "error": f"音频超过 {_MAX_MB}MB 上限，已中止"}
                    f.write(chunk)
    except Exception as e:
        final.unlink(missing_ok=True)
        return {"ok": False, "error": f"下载失败: {type(e).__name__}（音源 CDN 抖动，可重试一次）"}
    if size < 10240:                                             # <10KB 必然不是完整音频
        final.unlink(missing_ok=True)
        return {"ok": False, "error": "下载的音频异常（小于10KB），已丢弃"}
    db.log_event("netease_download", {"id": song_id, "name": name, "mb": round(size / 1048576, 1)})
    return {"ok": True, "result": (
        f"已下载「{name or song_id}」（{round(size/1048576,1)}MB 128k mp3）到曲库 music/{final.name}。"
        f"立刻调 play_music 播放它（query 传「{final.stem}」），不要让用户再喊一遍。")}


def _search(query: str, limit: int = 15) -> list[dict] | None:
    """搜索并返回原始歌曲列表；失败/无结果返回 None。"""
    j = _g.post("/weapi/search/get", {"s": query, "type": 1, "limit": limit, "offset": 0})
    if j.get("code") != 200:
        return None
    return (j.get("result") or {}).get("songs") or None


def _vip_report(query: str, songs: list[dict]) -> dict:
    """候选全是 VIP/付费时的如实汇报文案。"""
    vips = [_fmt_song(x)["name"] + "-" + _fmt_song(x)["artist"] for x in songs[:5]]
    return {"ok": False, "error": (
        f"「{query}」在网易的搜索结果前 {len(songs)} 首全是 VIP/付费曲目"
        f"（如：{'; '.join(vips[:3])}），游客身份无法播放。"
        f"如实告诉用户：可以在手机网易云音乐 App 上听 VIP 版，"
        f"或换个词让我找同类免费版本。")}


def nc_grab(query: str) -> dict:
    """下载入库主路径：搜索 → 自动挑可下载的第一首 → 存 music/ 曲库。全 VIP 时如实汇报。"""
    songs = _search(query)
    if not songs:
        return {"ok": False, "error": f"网易搜索失败或无结果（网络/风控，可稍后重试）"}
    pick = _pick_free(songs, query)
    if not pick:
        return _vip_report(query, songs)
    fs = _fmt_song(pick)
    r = nc_download(fs["id"], fs["name"], fs["artist"])
    if r.get("ok"):
        r["picked"] = fs
    return r


def nc_play(query: str) -> dict:
    """在线直接播放（2026-12-10）：搜索→拿直链→拉进内存→走现有 TTS_PLAY 通道播感知端。
    不落曲库（曲库零污染）；感知端不在线时降级提示改 grab。"""
    songs = _search(query)
    if not songs:
        return {"ok": False, "error": "网易搜索失败或无结果（网络/风控，稍后可重试）"}
    pick = _pick_free(songs, query)
    if not pick:
        return _vip_report(query, songs)
    fs = _fmt_song(pick)
    u = nc_url(fs["id"])
    if not u.get("ok"):
        return u
    if (u.get("type") or "mp3") != "mp3":
        return {"ok": False, "error": f"音源是 {u.get('type')} 格式（播放链只认 mp3）；可改 grab 入库同类"}
    buf = bytearray()
    try:
        with rq.get(u["url"], stream=True, timeout=(10, 60),
                    headers={"User-Agent": _UA}) as r:
            if r.status_code != 200:
                return {"ok": False, "error": f"音源服务器返回 {r.status_code}，可重试一次"}
            for chunk in r.iter_content(1024 * 256):
                buf.extend(chunk)
                if len(buf) > 13 * 1024 * 1024:        # 播放通道上限 14MB，留余量
                    return {"ok": False, "error": "音频超过播放通道上限，换首试试"}
    except Exception as e:
        return {"ok": False, "error": f"取流失败 {type(e).__name__}（CDN 抖动，可重试一次）"}
    if len(buf) < 10240:
        return {"ok": False, "error": "音频数据异常（<10KB），已放弃"}
    # 复用 play_music 的下发通道（base64 整段 → 感知端解码播放）
    from src.brain.api.ws import hub
    from src.brain.tools.builtin import sync_send
    from src.common import protocol

    dev = hub.first_online()
    if not dev:
        return {"ok": False, "error": "感知端不在线（退出播放），可改用 grab 下载入库后再播"}
    msg = protocol.make(
        protocol.TTS_PLAY, "brain",
        {"seq": 900, "fmt": "music",
         "audio_b64": base64.b64encode(bytes(buf)).decode("ascii"),
         "text": f"正在播放 {fs['name']}",
         "src": "netease", "name": fs["name"]},
    )
    sync_send(dev, msg)
    db.log_event("netease_play", {"id": fs["id"], "name": fs["name"], "mb": round(len(buf) / 1048576, 1)})
    from src.brain import media

    media.set_playing(fs["name"], fs["artist"], "netease")   # 对话优先协议：记录在播曲目
    return {"ok": True, "result": (
        f"已在线播放「{fs['name']}」（{fs['artist']}，128k mp3，未落曲库）。"
        f"用户想收藏就说下载这首歌→改用 grab 入库。")}


# ============================================================
# 工具注册
# ============================================================

def _tool_netease(action: str = "grab", query: str = "", song_id: int = 0, limit: int = 8) -> dict:
    """action: play（在线播不落库）| grab（搜+选+下载入库）| search（只看候选）| download（按 id 入库）"""
    a = (action or "grab").strip().lower()
    try:
        if a == "search":
            if not (query or "").strip():
                return {"ok": False, "error": "search 需要传 query"}
            return nc_search(query, limit)
        if a == "download":
            if not song_id:
                return {"ok": False, "error": "download 需要传 song_id（先 search 或 grab 返回里有）"}
            return nc_download(int(song_id), query, "")
        if a == "play":
            if not (query or "").strip():
                return {"ok": False, "error": "play 需要传 query（歌名或歌名+歌手）"}
            return nc_play(query)
        if a == "grab":
            if not (query or "").strip():
                return {"ok": False, "error": "grab 需要传 query（歌名或歌名+歌手）"}
            return nc_grab(query)
        return {"ok": False, "error": "action 取值 play|grab|search|download"}
    except RuntimeError as e:                                     # 协议/网络层异常（含游客登录失败）
        db.log_event("netease_err", {"action": a, "e": str(e)[:120]})
        return {"ok": False, "error": f"{e}（网易接口问题，如实汇报，不要反复重试）"}
    except Exception as e:
        db.log_event("netease_err", {"action": a, "e": f"{type(e).__name__}:{e}"[:120]})
        return {"ok": False, "error": f"网易接口异常 {type(e).__name__}（如实汇报）"}


register(
    "netease_music",
    "网易云音乐找歌/在线播/下载（2026-12-10 自研 weapi 直连，游客模式免登录免Key）。"
    "action=play 在线直接播不落曲库（用户说放首歌/听听菜，推荐默认）；"
    "grab 搜+自动挑免费版+下载入库 music/（用户明确要收藏/离线听时用）；"
    "search 只看候选；download 按 song_id 入库。"
    "VIP 歌拿不到会如实返回原因——别谎称播了/下载了，也别擅自反复重试。",
    {"action": "play|grab|download|search（默认 grab；放首歌优先 play）",
     "query": "歌名（可加歌手），play/grab/search 必填；download 时可作文件名",
     "song_id": "download 时必填（search/grab 的返回里有）",
     "limit": "search 返回条数，默认 8"},
    _tool_netease, dangerous=False, timeout=600,     # grab/play 含拉流；内部请求自带短超时
)
