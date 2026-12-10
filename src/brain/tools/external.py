"""外部能力工具（Step 4+）：web_search（多Provider路由）+ fetch_url（双引擎读网页）。

web_search Provider 路由（有 Key 且有效者优先）：
    1. bocha   —— 博查AI开放平台（国产，国内直达；open.bochaai.com 申请 Key）
    2. serpapi —— SerpApi（Google 结构化结果，serpapi.com；免费档 250次/月）
    3. 无可用 Provider → 返回诚实指引（绝不用编造结果兜底）

fetch_url 双引擎：
    引擎A：直接抓取目标网页（requests + UA + 标签清洗），通用性最好
    引擎B：r.jina.ai（免Key，输出纯文本更干净；网络可达时）
    A 失败/内容过少 → 试 B → 仍失败如实报错
"""
from __future__ import annotations

import json
import time

from src.brain import db
from src.brain.tools.registry import register
from src.common.crypto import unprotect


def _get_key(provider: str) -> str:
    ck = db.get_setting("capability_keys", {}) or {}
    enc = ck.get(provider, "")
    return unprotect(enc) if isinstance(enc, str) else ""


# ============================================================
# web_search：博查 / SerpApi 路由 + 免Key网页降级（搜狗→360）
# ============================================================

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
       "Accept-Language": "zh-CN,zh;q=0.9"}


def _search_webpage_sogou(query: str, count: int) -> dict:
    """搜狗网页搜索（免Key，国内直达，结果链接直出；风控间歇，调用方自动重试/换引擎）。"""
    import re
    import requests as rq

    try:
        r = rq.get("https://www.sogou.com/web", params={"query": query}, headers=_UA, timeout=12)
    except Exception as e:
        return {"ok": False, "error": f"搜狗不可达 {type(e).__name__}"}
    html = r.text or ""      # requests 按 header 自动识别编码（搜狗常见 gb2312/GBK）
    if r.status_code != 200 or "antispider" in r.url or len(html) < 5000:
        return {"ok": False, "error": f"搜狗 HTTP {r.status_code}（可能触发风控，稍后自恢复）"}
    items = re.findall(r'<h3[^>]*>\s*<a[^>]*href="(http[^"]+)"[^>]*>(.*?)</a>', html, re.S)
    real_items = []
    for href, title in items[:count]:
        title = re.sub(r"<[^>]+>", "", title).strip()
        if not title:
            continue
        real = href
        if "sogou.com/link" in href:      # 跳转链 → 跟随取真实地址（不下正文）
            try:
                rr = rq.get(href, headers=_UA, timeout=6, stream=True, allow_redirects=True)
                real = rr.url
                rr.close()
            except Exception:
                continue                   # 跳转失败该条丢弃
        if real.startswith("http") and "sogou.com" not in real:
            real_items.append((title, real))
    if not real_items:
        return {"ok": False, "error": "搜狗未解析出结果"}
    return {"ok": True, "engine": "网页搜索·搜狗(免Key)",
            "results": [f"{t[:60]}|{u}" for t, u in real_items]}


def _search_webpage_360(query: str, count: int) -> dict:
    """360 搜索（免Key备用；结果链接是 so.com/link 跳转，跟随一次取真实地址）。"""
    import re

    import requests as rq

    r = rq.get("https://www.so.com/s", params={"q": query}, headers=_UA, timeout=12)
    html = r.text or ""
    if r.status_code != 200 or len(html) < 5000:
        return {"ok": False, "error": f"360 HTTP {r.status_code}"}
    items = re.findall(r'<h3[^>]*>\s*<a[^>]*href="(http[^"]+)"[^>]*>(.*?)</a>', html, re.S)
    out = []
    for href, title in items[:count]:
        title = re.sub(r"<[^>]+>", "", title).strip()
        if not title:
            continue
        real = href
        if "so.com/link" in href:
            try:
                rr = rq.get(href, headers=_UA, timeout=6, stream=True, allow_redirects=True)
                real = rr.url
                rr.close()
            except Exception:
                pass
        if real.startswith("http") and "so.com/link" not in real:
            out.append(f"{title[:60]}|{real}")
    if not out:
        return {"ok": False, "error": "360 未解析出结果"}
    return {"ok": True, "engine": "网页搜索·360(免Key)", "results": out}


def _search_bocha(query, freshness, count) -> dict:
    import requests as rq

    key = _get_key("bocha")
    if not key:
        return {"ok": False, "need": "bocha"}
    r = rq.post(
        "https://api.bochaai.com/v1/web-search",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={"query": query, "summary": True, "freshness": freshness, "count": count},
        timeout=12,
    )
    if r.status_code != 200:
        return {"ok": False, "error": f"博查返回 {r.status_code}（检查 Key/余额）"}
    data = (r.json() or {}).get("data") or {}
    pages = ((data.get("webPages") or {}).get("value")) or []
    out = [f"{i.get('name','')}|{i.get('url','')}|{(i.get('summary') or '')[:120]}|{i.get('siteName','')} {i.get('datePublished','')}" for i in pages[:count]]
    return {"ok": True, "engine": "bocha", "results": out}


def _search_serpapi(query, freshness, count) -> dict:
    import requests as rq

    key = _get_key("serpapi")
    if not key:
        return {"ok": False, "need": "serpapi"}
    params = {"q": query, "api_key": key, "num": count}
    if freshness in ("oneDay",):
        params["tbs"] = "qdr:d"
    elif freshness in ("oneWeek",):
        params["tbs"] = "qdr:w"
    r = rq.get("https://serpapi.com/search.json", params=params, timeout=15)
    if r.status_code != 200:
        return {"ok": False, "error": f"SerpApi 返回 {r.status_code}（Key/额度）"}
    j = r.json() or {}
    organic = j.get("organic_results") or []
    out = [
        f"{o.get('title','')}|{o.get('link','')}|{(o.get('snippet') or '')[:120]}"
        for o in organic[:count]
    ]
    return {"ok": True, "engine": "serpapi", "results": out}


def _tool_web_search(query: str, freshness: str = "noLimit", count: int = 6) -> dict:
    if not query or not query.strip():
        return {"ok": False, "error": "搜索词为空"}
    attempted = []
    for fn, name in ((_search_bocha, "博查"), (_search_serpapi, "SerpApi")):
        try:
            r = fn(query, freshness, count)
        except Exception as e:
            attempted.append(f"{name}异常({type(e).__name__})")
            continue
        if r.get("ok"):
            lines = "\n".join(f"{i+1}. {t}" for i, t in enumerate(r["results"]))
            return {
                "ok": True,
                "result": f"[{r['engine']}] 搜索「{query}」共 {len(r['results'])} 条：{lines}\n"
                          f"可把某条 URL 交给 fetch_url 读全文（找音频/下载直链用 extract_links）。",
            }
        if "need" in r:
            attempted.append(f"{name}未配置Key")
        else:
            attempted.append(f"{name}失败: {r.get('error','')}")
    # —— 免Key网页降级：搜狗 → 360（不需要任何配置；引擎间歇风控，失败换下一个）——
    for fn in (_search_webpage_sogou, _search_webpage_360):
        try:
            r = fn(query, count)
        except Exception as e:
            attempted.append(f"网页降级{type(e).__name__}")
            continue
        if r.get("ok"):
            lines = "\n".join(f"{i+1}. {t}" for i, t in enumerate(r["results"]))
            return {
                "ok": True,
                "result": f"[{r['engine']}] 搜索「{query}」共 {len(r['results'])} 条：{lines}\n"
                          f"找下载直链（mp3等）可把某条 URL 交给 extract_links 提取；读正文用 fetch_url。",
            }
        # 引擎抖动时重试一次（隔 1.5s）
        time.sleep(1.5)
        try:
            r = fn(query, count)
            if r.get("ok"):
                lines = "\n".join(f"{i+1}. {t}" for i, t in enumerate(r["results"]))
                return {
                    "ok": True,
                    "result": f"[{r['engine']}] 搜索「{query}」共 {len(r['results'])} 条：{lines}\n"
                              f"找下载直链（mp3等）可把某条 URL 交给 extract_links 提取；读正文用 fetch_url。",
                }
        except Exception:
            pass
        attempted.append("网页降级失败: " + r.get("error", ""))
    return {
        "ok": False,
        "error": (
            f"搜索全部失败（{'; '.join(attempted[:4])}）——搜狗/360网页搜索也打不开，可能网络问题，稍后再试。"
        ),
    }


# ============================================================
# fetch_url：读网页（A 直抓 → B jina）
# ============================================================

_TAG_BLOCK = ("script", "style", "noscript", "svg", "iframe")


def _strip_html(html: str) -> str:
    import re

    for t in _TAG_BLOCK:
        html = re.sub(rf"<{t}[^>]*>.*?</{t}>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"\s+", " ", text)
    # 常见实体
    for a, b in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"')):
        text = text.replace(a, b)
    return text.strip()


def _title_of(html: str) -> str:
    import re

    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return _strip_html(m.group(1))[:80] if m else ""


def _fetch_direct(url: str, timeout=12) -> tuple[bool, str, str]:
    import requests as rq

    r = rq.get(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
                 "Accept-Language": "zh-CN,zh;q=0.9"},
        timeout=timeout,
        verify=True,
    )
    enc = "utf-8"
    if r.encoding is None or r.encoding.lower() in ("iso-8859-1", "ascii"):
        ct = r.headers.get("Content-Type", "") or ""
        for e in ("utf-8", "gbk", "gb2312"):
            if e in ct.lower():
                enc = e
                break
    html = r.content.decode(enc, "ignore")
    title = _title_of(html)
    text = _strip_html(html)
    if r.status_code != 200:
        return False, "", f"HTTP {r.status_code}"
    if len(text) < 120:
        return False, title, "正文过少（疑似反爬或SPA页面）"
    return True, title, text


def _fetch_jina(url: str, timeout=15) -> tuple[bool, str, str]:
    import requests as rq

    r = rq.get(
        f"https://r.jina.ai/{url}",
        headers={"User-Agent": "xiaozhuo-agent"},
        timeout=timeout,
    )
    if r.status_code != 200:
        return False, "", f"jina HTTP {r.status_code}"
    text = (r.text or "").strip()
    if len(text) < 120:
        return False, "", "jina 返回过短"
    first = text.splitlines()
    title = next((l.strip("# ").strip() for l in first if l.strip()), "")[:80]
    return True, title, text


# ============================================================
# extract_links：抓网页原文 → 提取链接（可按后缀过滤）
# ============================================================

def _tool_extract_links(url: str, ext: str = "", max_n: int = 15) -> dict:
    """从网页源码提取 http 链接；ext 非空只留该后缀（如 mp3）。"""
    import re

    import requests as rq

    u = (url or "").strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        return {"ok": False, "error": "URL 需 http/https 开头"}
    try:
        r = rq.get(u, headers=_UA, timeout=12)
        html = r.content.decode("utf-8", "ignore")
    except Exception as e:
        return {"ok": False, "error": f"抓取失败: {type(e).__name__}（检查链接或网络）"}
    # 状态码异常但带内容时仍尝试解析（有些站点 500 却返回正常正文）；完全没内容才放弃
    if not html or len(html) < 200:
        return {"ok": False, "error": f"HTTP {r.status_code} 且页面为空"}
    from urllib.parse import urljoin

    # 提取 href/src 里的链接（含相对路径），归一成绝对 URL
    cands = re.findall(r"""(?:href|src)\s*=\s*[\"']([^\"'#]+)[\"']""", html)
    links, seen = [], set()
    ext_l = (ext or "").strip().lstrip(".").lower()
    for l in cands:
        low = l.lower().split("?")[0]
        if ext_l:
            if not low.endswith("." + ext_l):
                continue
        else:
            if not low.startswith(("http://", "https://", "/")) or low.endswith((".css", ".js", ".gif", ".ico", ".svg", ".png", ".jpg", ".webp")):
                continue
        if l.startswith("//"):
            abs_l = "https:" + l
        elif l.startswith("http"):
            abs_l = l
        else:
            abs_l = urljoin(u, l)          # 根相对/页相对 → 绝对
        if abs_l not in seen and abs_l.startswith("http"):
            seen.add(abs_l)
            links.append(abs_l)
    if not links:
        return {"ok": False, "error": (
            f"页面抓到了（{len(html)//1024}KB），但没找到{'.' + ext_l if ext_l else '任何'}链接。"
            "换一个结果页再试，或用 fetch_url 读正文人工找。"
        )}
    head = "\n".join(links[:max_n])
    return {"ok": True, "result": f"共 {len(links)} 条链接（前 {min(max_n, len(links))} 条）：\n{head}"}


register(
    "extract_links", "提取网页里的链接清单（找歌曲/文件下载直链用）。web_search 搜到资源页后把 URL 给我，配合 ext=mp3 等后缀过滤能直接捞出可下载直链，交给 download_file 下载",
    {"url": "网页链接", "ext": "只要该后缀的链接，如 mp3/flac/pdf，空=全部", "max_n": "返回条数默认15"},
    _tool_extract_links,
)


def _tool_fetch_url(url: str, max_chars: int = 1600) -> dict:
    u = (url or "").strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        return {"ok": False, "error": "URL 需 http/https 开头"}
    # 引擎A：直抓
    try:
        ok, title, text = _fetch_direct(u)
        engine = "direct"
    except Exception as e:
        ok, title, text = False, "", f"直抓异常 {type(e).__name__}"
        engine = "direct"
    # 引擎B：jina（可达时质量更好）
    if not ok:
        try:
            ok, title, text = _fetch_jina(u)
            engine = "jina"
        except Exception:
            ok = False
    if not ok:
        reason = text or "不可达"
        return {"ok": False, "error": f"抓取失败（{reason}）：站点可能反爬、需登录或网络不通。可换条链接，或稍后再试。"}
    snippet = text[:max_chars]
    db.log_event("fetch_url", {"url": u[:100], "engine": engine, "len": len(text)})
    return {
        "ok": True,
        "result": f"《{title or u}》（引擎{engine}，全文{len(text)}字符，截取）：{snippet}…",
    }


register(
    "web_search", "互联网搜索（免Key可用：自动走搜狗/360网页搜索；配上博查Key则用高质量接口）。找下载资源（歌曲/文件）配合 extract_links 提直链，找音频时搜「资源名 直链或下载 filetype:mp3」效果更好",
    {"query": "搜索词（必填）", "freshness": "noLimit|oneDay|oneWeek|oneMonth|oneYear", "count": "条数默认6"},
    _tool_web_search, timeout=90,   # 多引擎+降级重试链最长 ~70s
)
register(
    "fetch_url", "读取网页正文（搜索结果的后续阅读，或用户给的任何链接)",
    {"url": "http(s) 链接", "max_chars": "返回字符上限默认1600"},
    _tool_fetch_url,
)


# ============================================================
# self_diag：自诊断（排查自身问题的物资基础，2026-12-09）
# 用户让小桌"自己排查原因"时用：网络→服务→日志→事件→Key 五路体检
# ============================================================

_RUN_LOGS = ("pet.out.log", "sensor-audio.log", "sensor-auto.log", "brain-auto.log")


def _diag_net() -> list[str]:
    """网络连通体检：能拿到 HTTP 响应即可达（状态码语义不影响连通判定）"""
    import requests as rq

    out = []
    for name, url in (("百度", "https://www.baidu.com"), ("腾讯", "https://www.qq.com"),
                      ("博查接口", "https://api.bochaai.com")):
        t0 = time.time()
        try:
            r = rq.head(url, timeout=6, allow_redirects=True)
            ms = int((time.time() - t0) * 1000)
            out.append(f"· {name}: 可达（HTTP {r.status_code}，{ms}ms）")
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            out.append(f"· {name}: 不可达（{type(e).__name__}，{ms}ms）← 断网/DNS/防火墙重点怀疑对象")
    return out


def _diag_services() -> list[str]:
    """服务/设备体检：感知端、三进程存活、外设状态"""
    import os

    from src.brain.api.ws import hub
    from src.common.paths import RUN_DIR

    out = []
    for d in (hub.summary() or []):
        st = d.get("st") or {}
        if d.get("online"):
            out.append(f"· 感知端({d['device_id']})：在线（audio={st.get('audio')}，vision={st.get('vision')}）")
        else:
            out.append(f"· 感知端({d.get('device_id')})：已掉线（最后心跳 {d.get('last_seen')}）")
    if not out:
        out.append("· 感知端：从本进程启动以来从未连接过（语音播报/摄像头不可用）")
    # 三进程存活（pid 文件 + 系统 pid 检测）
    try:
        import psutil

        for nm in ("brain", "sensor", "pet"):
            try:
                with open(os.path.join(RUN_DIR, nm + ".pid"), encoding="utf-8") as f:
                    pid = int(f.read().strip())
                alive = psutil.pid_exists(pid)
                out.append(f"· {nm} 进程 pid={pid}：{'存活' if alive else '已死（pid 失效）'}")
            except Exception:
                out.append(f"· {nm} 进程：无 pid 文件")
    except Exception:
        pass
    return out


def _diag_logs(lines: int = 20, which: str = "") -> list[str]:
    """运行日志尾部（报错在此）"""
    import os

    from src.common.paths import RUN_DIR

    out = []
    for f in _RUN_LOGS:
        if which and which not in f:
            continue
        p = os.path.join(RUN_DIR, f)
        try:
            raw = open(p, "rb").read()          # 日志编码自适应：utf-8 优先，GBK 日志回退 gb18030
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("gb18030", "replace")
            tail = [l for l in text.splitlines() if l.strip()][-lines:]
            if tail:
                out.append(f"— {f} 尾部 —\n" + "\n".join(tail))
        except Exception:
            pass
    if not out:
        out.append("（没有可读日志）")
    return out


def _diag_events(kind: str = "", limit: int = 20) -> list[str]:
    """事件库（最近发生了什么的铁证）"""
    import datetime

    out = []
    try:
        c = db._conn()
        q = "SELECT ts, kind, substr(data,1,110) FROM events"
        args = []
        if kind:
            q += " WHERE kind LIKE ?"
            args = [f"%{kind}%"]
        q += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        rows = c.execute(q, args).fetchall()
        c.close()
        for ts, k, d in rows:
            t = datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")
            out.append(f"[{t}] {k}: {d}")
        if not rows:
            out.append("（无匹配事件）")
    except Exception as e:
        out.append(f"读事件失败: {e}")
    return out


def _diag_keys() -> list[str]:
    """Key 配置体检（只报有无，不泄明文）"""
    ck = db.get_setting("capability_keys", {}) or {}
    if not ck:
        return ["· 未配置任何 Key（博查/SerpApi 搜索都是免Key降级模式）"]
    out = []
    for k in ("bocha", "serpapi"):
        if ck.get(k):
            # 真实性检测交给上一回调用记录，这里只报配置存在
            out.append(f"· {k}: 已配置（约{len(str(ck[k]))//3}字符密文）")
        else:
            out.append(f"· {k}: 未配置")
    for k in ck:
        if k not in ("bocha", "serpapi"):
            out.append(f"· {k}: 已配置")
    return out


def _tool_self_diag(scope: str = "all", kind: str = "", lines: int = 15) -> dict:
    """自身体检：scope=net网络/services服务/logs日志/events事件/keys密钥/all全部"""
    scope = (scope or "all").strip().lower()
    parts = {
        "net": ("网络连通", _diag_net()),
        "services": ("服务与设备", _diag_services()),
        "keys": ("Key配置", _diag_keys()),
    }
    sections = []
    for sc, (title, rows) in parts.items():
        if scope in ("all", sc):
            sections.append(f"【{title}】\n" + "\n".join(rows))
    if scope in ("all", "logs"):
        sections.append("【运行日志·尾部" + (f"（筛选{kind}）" if kind else "") + "】\n"
                        + "\n".join(_diag_logs(lines, kind)))
    if scope in ("all", "events"):
        sections.append("【事件记录" + (f"（筛选{kind}）" if kind else "") + "】\n"
                        + "\n".join(_diag_events(kind, 20)))
    if not sections:
        return {"ok": False, "error": "scope 取值：net/services/logs/events/keys/all"}
    return {
        "ok": True,
        "result": "自诊断报告：\n" + ("\n\n".join(sections))[:5200]
                  + "\n（诊断完毕：基于以上事实定位原因，能自行修的简单修改直接修，复杂的走任务流给方案）",
    }


register(
    "self_diag", "自身系统体检（用户让『自己排查原因/为什么失败/检查一下自己』时必用）。硬件软件全覆盖：网络连通(net)、服务与设备在线(services)、运行日志报错(logs)、事件历史(events)、Key配置(keys)、all=全部。基于报告事实定位原因，别凭空猜",
    {"scope": "net|services|logs|events|keys|all（默认all）", "kind": "筛选日志/事件关键词（可空）",
     "lines": "日志尾部行数默认15"},
    _tool_self_diag,
)
