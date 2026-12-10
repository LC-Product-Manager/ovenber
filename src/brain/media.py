# -*- coding: utf-8 -*-
"""媒体播放状态（2026-12-10 P0 对话优先协议）。

为什么要有它：感知端停播是本地行为（barge-in 秒停），大脑得知道「刚才在放什么、
被谁停了」，才能在回答完后按协议问「要不要继续放」。这是对话优先协议第 4 条
（答完先问是否继续放）的数据底座。

状态流：
    play_music / netease play 成功 → set_playing()
    感知端唤醒打断（WAKE_EVENT barge=true）→ mark_paused()
    用户说别放了 / 主动停止 → stop()
    chat.py 组装系统提示时 → prompt_block() 注入 LLM 上下文
"""
from __future__ import annotations

import time

from src.brain import db

_KEY = "media_state"


def set_playing(name: str, artist: str = "", source: str = "") -> None:
    db.set_setting(_KEY, {
        "playing": True, "name": name, "artist": artist, "source": source,
        "paused_by": "", "ts": time.time(),
    })


def mark_paused(by: str = "用户唤醒") -> dict:
    """barge-in 时调用：把 playing 翻成暂停态。未在播放则原样返回。"""
    st = get_state()
    if not st or not st.get("playing"):
        return st or {}
    st["playing"] = False
    st["paused_by"] = by
    db.set_setting(_KEY, st)
    return st


def mark_resumed() -> None:
    """用户同意续播后，恢复播放态（清暂停标记）。"""
    st = get_state()
    if st:
        st["playing"] = True
        st["paused_by"] = ""
        db.set_setting(_KEY, st)


def stop() -> None:
    db.set_setting(_KEY, {})


def get_state() -> dict:
    return db.get_setting(_KEY, {}) or {}


def prompt_block() -> str:
    """注入系统提示的媒体状态段（chat.py 调用）。"""
    st = get_state()
    if not st:
        return ""
    name = st.get("name", "")
    artist = st.get("artist", "")
    if st.get("playing"):
        return (f"\n【当前媒体】正在播放「{name}」（{artist or '来源:' + str(st.get('source', ''))}）。"
                f"用户说「这歌/刚才那首」就是指它；要停就停、要换就走换歌流程。\n")
    if st.get("paused_by"):
        return (f"\n【当前媒体】刚才在播「{name}」（{artist}），因{st.get('paused_by')}已暂停。"
                f"回答完用户的问题后，先问一句「要不要继续放《{name}》」——用户说好才恢复"
                f"（调 play_music 或 netease_music play 重播该曲，成功后心里记着它又是在播状态）；"
                f"用户没回应这个话题就不要自作主张续播。若用户说的是换歌/别放了，按用户说的办。\n")
    return ""
