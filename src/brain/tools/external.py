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

from src.brain import db
from src.brain.tools.registry import register
from src.common.crypto import unprotect


def _get_key(provider: str) -> str:
    ck = db.get_setting("capability_keys", {}) or {}
    enc = ck.get(provider, "")
    return unprotect(enc) if isinstance(enc, str) else ""


# ============================================================
# web_search：博查 / SerpApi 路由
# ============================================================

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
                "result": f"[{r['engine']}] 搜索「{query}」共 {len(r['results'])} 条：\n{lines}\n"
                          f"可把某条 URL 交给 fetch_url 读全文。",
            }
        if "need" in r:
            attempted.append(f"{name}未配置Key")
        else:
            attempted.append(f"{name}失败: {r.get('error','')}")
    return {
        "ok": False,
        "error": (
            f"搜索暂不可用（{'; '.join(attempted)}）。启用方法：管理窗口「模型接入」页底部的"
            f"「外部能力 Key」→ 填博查 Key（open.bochaai.com 免费开通；国内可达性最好）或 SerpApi Key"
            f"（serpapi.com 每月250次免费）。在此之前我不会编造搜索结果。"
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
    "web_search", "互联网搜索（实时信息：新闻/股价/新版本等）。优先博查，其次SerpApi；未配置Key会返回开通指引",
    {"query": "搜索词（必填）", "freshness": "noLimit|oneDay|oneWeek|oneMonth|oneYear", "count": "条数默认6"},
    _tool_web_search,
)
register(
    "fetch_url", "读取网页正文（搜索结果的后续阅读，或用户给的任何链接)",
    {"url": "http(s) 链接", "max_chars": "返回字符上限默认1600"},
    _tool_fetch_url,
)
