# -*- coding: utf-8 -*-
"""open_app 工具：打开本机白名单应用 / 网址 / 网页搜索。

安全设计（2026-12-04 小桌自装，守门员审定）：
    · 应用走固定 allowlist（名字 → 各平台命令参数），用户输入只做查表 key，
      绝不拼进命令，禁 shell=True
    · 网址仅接受 http(s):// 前缀或「无空格且含点」的域名形态，webbrowser 打开
    · 搜索用 bing.com/search?q=URL 编码词
    · 不在白名单/不像网址 → 如实说明并列可选项，不猜不装
"""
from __future__ import annotations

import platform
import subprocess
import webbrowser

from src.brain.tools.registry import register

# 白名单：名字 → 各平台启动命令（列表形式，不做 shell 拼接）
_APP_ALLOWLIST = {
    "记事本": {"win32": ["notepad.exe"], "darwin": ["open", "-a", "TextEdit"], "linux": ["gedit"]},
    "计算器": {"win32": ["calc.exe"], "darwin": ["open", "-a", "Calculator"], "linux": ["gnome-calculator"]},
    "画图": {"win32": ["mspaint.exe"], "darwin": ["open", "-a", "Preview"], "linux": ["gimp"]},
    "文件管理器": {"win32": ["explorer.exe"], "darwin": ["open", "."], "linux": ["xdg-open", "."]},
    "浏览器": {"win32": ["cmd", "/c", "start", "", "https://www.bing.com"], "darwin": ["open", "https://www.bing.com"], "linux": ["xdg-open", "https://www.bing.com"]},
}

_SYS_KEY = {"Windows": "win32", "Darwin": "darwin", "Linux": "linux"}


def _tool_open_app(name: str = "", query: str = "") -> dict:
    """name：应用名（白名单）或网址/域名；query 非空 = 用浏览器搜索该词。"""
    name = (name or "").strip()
    query = (query or "").strip()

    try:
        # —— 1) 搜索：bing 网页搜索（query 优先）——
        if query:
            from urllib.parse import quote

            url = "https://www.bing.com/search?q=" + quote(query, safe="")
            webbrowser.open(url)
            return {"ok": True, "result": f"好嘞，浏览器里帮你搜「{query}」"}

        # —— 2) 白名单应用 ——
        if name in _APP_ALLOWLIST:
            cmd = _APP_ALLOWLIST[name].get(_SYS_KEY.get(platform.system(), "linux"))
            if not cmd:
                return {"ok": False, "error": f"「{name}」在 {platform.system()} 上还没配打开方式"}
            # Linux 系浏览器类命令走 xdg-open（列表命令本身安全）；Windows 走 Popen
            subprocess.Popen(cmd, shell=False)
            return {"ok": True, "result": f"好嘞，这就打开「{name}」"}

        # —— 3) 网址/域名：http(s) 前缀，或无空格含点 ——
        looks_url = name.startswith(("http://", "https://")) or (("." in name) and (" " not in name))
        if looks_url:
            url = name if name.startswith(("http://", "https://")) else "https://" + name
            webbrowser.open(url)
            return {"ok": True, "result": f"已在浏览器打开 {url}"}

        # —— 4) 如实说不认识 ——
        return {"ok": False, "error": (
            f"「{name or '?'}」不在应用白名单里，我不猜着打开。"
            f"可用：{'、'.join(_APP_ALLOWLIST)}；也可以直接说「打开 baidu.com」或「搜一下古蔺天气」"
        )}
    except Exception as e:
        return {"ok": False, "error": f"打开失败：{type(e).__name__}: {e}"}


register(
    "open_app", "打开本机应用或网址/搜索网页。说「打开记事本/计算器/画图/文件管理器/浏览器」或「打开 baidu.com」或「帮我搜××」时用。应用仅限白名单（不执行任意程序）",
    {"name": "应用名（白名单内）或网址/域名", "query": "要搜索的词，非空时走浏览器搜索"},
    _tool_open_app, dangerous=False,
)
