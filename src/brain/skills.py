"""技能系统（Phase 1 · Step 8；2026-12-07 增对话式安装）：SKILL.md 目录 + 按需加载 + 一句话安装。

结构：skills/<名字>/SKILL.md，front-matter 三行键值：
    name:        技能名
    description: 一句话说明
    trigger:     什么场景该用（给 LLM 的匹配依据）

加载策略：目录（名字+触发场景）常驻对话提示，正文由 LLM 调 load_skill 工具按需取回，
不占常驻上下文。启停状态存 db setting "skills_state"。

安装（对话式，2026-12-07）：用户在对话里给 GitHub 地址或直接贴 SKILL.md 内容 →
    install_skill 工具自动拉取 → 查看校验（front-matter + 内容摘要）→ 落盘 → 立即可用。
    目录每轮动态扫描，装完不需要重启。
"""
from __future__ import annotations

import re
from pathlib import Path

from src.brain import db
from src.common.paths import PROJECT_ROOT

SKILLS_DIR = PROJECT_ROOT / "skills"
_MAX_SKILL_BYTES = 100 * 1024      # 技能正文上限 100KB（防拉回超大文本）


def _parse_skill(path: Path) -> dict | None:
    try:
        text = path.read_text("utf-8")
    except Exception:
        return None
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    meta: dict[str, str] = {}
    if m:
        for ln in m.group(1).split("\n"):
            if ":" in ln:
                k, v = ln.split(":", 1)
                meta[k.strip().lower()] = v.strip()
    body = text[m.end():].strip() if m else text.strip()
    if not meta.get("name"):
        return None
    return {
        "name": meta["name"],
        "description": meta.get("description", "")[:120],
        "trigger": meta.get("trigger", "")[:150],
        "body_len": len(body),
        "body": body,
    }


def catalog() -> list[dict]:
    """扫描 skills/ 目录 + 启停过滤。返回目录（不含正文，body 只留长度）。"""
    st = db.get_setting("skills_state")
    disabled = set(st.get("disabled", [])) if isinstance(st, dict) else set()
    out = []
    if not SKILLS_DIR.exists():
        return out
    for d in sorted(SKILLS_DIR.iterdir()):
        f = d / "SKILL.md"
        if not d.is_dir() or not f.exists():
            continue
        s = _parse_skill(f)
        if not s or s["name"] in disabled:
            continue
        s.pop("body")
        out.append(s)
    return out


def get_body(name: str) -> str | None:
    """按技能名取正文（供 load_skill 工具）。"""
    for d in SKILLS_DIR.iterdir() if SKILLS_DIR.exists() else []:
        f = d / "SKILL.md"
        if not f.exists():
            continue
        s = _parse_skill(f)
        if s and s["name"] == name:
            return s["body"]
    return None


def prompt_block() -> str:
    """注入 system prompt 的技能目录区。"""
    cat = catalog()
    if not cat:
        return ""
    lines = [
        "\n【技能】（用户请求匹配某技能的触发场景时，先调 load_skill 工具取回该技能的完整指令，再严格按指令执行；技能只是工作方法指导，工具照常调用）："
    ]
    for s in cat:
        lines.append(f"- {s['name']}：{s['trigger'] or s['description']}")
    return "\n".join(lines) + "\n"


def state() -> dict:
    st = db.get_setting("skills_state")
    disabled = set(st.get("disabled", [])) if isinstance(st, dict) else set()
    all_skills = []
    if SKILLS_DIR.exists():
        for d in sorted(SKILLS_DIR.iterdir()):
            f = d / "SKILL.md"
            if d.is_dir() and f.exists():
                s = _parse_skill(f)
                if s:
                    s.pop("body")
                    s["enabled"] = s["name"] not in disabled
                    all_skills.append(s)
    return {"skills": all_skills}


def set_enabled(name: str, enabled: bool) -> dict:
    st = db.get_setting("skills_state")
    st = st if isinstance(st, dict) else {"disabled": []}
    dis = set(st.get("disabled", []))
    if enabled:
        dis.discard(name)
    else:
        dis.add(name)
    st["disabled"] = sorted(dis)
    db.set_setting("skills_state", st)
    db.log_event("skill_toggled", {"name": name, "enabled": bool(enabled)})
    return {"ok": True}


# ---------- 对话式安装（2026-12-07） ----------

_NAME_SAFE = re.compile(r"[^\w\u4e00-\u9fff-]+", re.U)   # 名字只留 字母数字/中文/下划线/连字符


def _sanitize_name(raw: str) -> str:
    n = _NAME_SAFE.sub("-", (raw or "").strip())[:40].strip("-")
    return n


def _summarize(content: str, meta: dict, body: str) -> str:
    head = body[:160].replace("\n", " ")
    more = "…" if len(body) > 160 else ""
    lines = [
        f"技能「{meta['name']}」已装好，文件：skills/{meta['name']}/SKILL.md（{len(body)} 字）。",
        f"说明：{meta.get('description', '（无）')}",
        f"触发场景：{meta.get('trigger', '（无）')}",
        f"内容开头：{head}{more}",
        "安装后下一轮对话自动生效（无需重启）。请把技能做什么、什么场景会触发，用自己的话讲给用户听；"
        "正文细节他要看的话你可以 load_skill 取全文。",
    ]
    return "\n".join(lines)


def install_from_content(content: str, source: str = "对话粘贴") -> dict:
    """SKILL.md 全文 → 校验 → 落盘 skills/<name>/ → 默认启用。"""
    text = (content or "").strip()
    if not text:
        return {"ok": False, "error": "内容为空——把 SKILL.md 全文（含 --- 头部的 front-matter）发我"}
    if len(text.encode("utf-8", "ignore")) > _MAX_SKILL_BYTES:
        return {"ok": False, "error": f"内容超过 {_MAX_SKILL_BYTES // 1024}KB 上限，先精简再装"}
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", text, re.S)
    if not m:
        return {"ok": False, "error": (
            "缺 front-matter：SKILL.md 开头必须是三行键值（---\\nname: 技能名\\ndescription: 一句话说明\\n"
            "trigger: 触发场景\\n---），把完整文件发我，或给我 GitHub 地址我自己去取")}
    meta: dict[str, str] = {}
    for ln in m.group(1).split("\n"):
        if ":" in ln:
            k, v = ln.split(":", 1)
            meta[k.strip().lower()] = v.strip()
    body = text[m.end():].strip()
    if not meta.get("name"):
        return {"ok": False, "error": "front-matter 里没有 name（技能名）——补一行 name: xxx 再发我"}
    if len(body) < 20:
        return {"ok": False, "error": "正文太短（front-matter 之下是执行指令正文，得有点实际内容）"}
    name = _sanitize_name(meta["name"])
    if not name:
        return {"ok": False, "error": "技能名清洗后为空（只支持中文/字母/数字/下划线/连字符）"}
    meta["name"] = name
    if not meta.get("description"):
        meta["description"] = body.split("\n")[0][:80]     # 没写就用首行
    if not meta.get("trigger"):
        meta["trigger"] = meta["description"][:60]
    # 落盘
    d = SKILLS_DIR / name
    d.mkdir(parents=True, exist_ok=True)
    replaced = (d / "SKILL.md").exists()
    (d / "SKILL.md").write_text(text, "utf-8")
    # 确保启用（把同名技能从 disabled 摘掉）
    set_enabled(name, True)
    db.log_event("skill_installed", {"name": name, "source": source[:40], "bytes": len(text.encode("utf-8"))})
    result = _summarize(text, meta, body)
    if replaced:
        result += "\n（注意：原已有同名技能，本次已覆盖为新版）"
    return {"ok": True, "result": result, "name": name}


def _gh_candidates(url: str) -> list[str]:
    """GitHub 地址 → 逐个可尝试的 raw 地址（分支 main/master 兜底）。"""
    u = (url or "").strip()
    if "github.com" not in u:
        return [u] if u.startswith("http") else []     # 非 GitHub 的直链原样试
    u = u.split("#")[0].rstrip("/")
    # blob：文件页 → raw 直接换
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$", u)
    if m:
        return [f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}/{m.group(4)}"]
    # tree：目录页 → 该目录下 SKILL.md
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+)(?:/tree/([^/]+)/(.*))?$", u)
    if m:
        owner, repo, branch, path = m.group(1), m.group(2), m.group(3), m.group(4) or ""
        branches = [branch] if branch else ["main", "master"]
        return [f"https://raw.githubusercontent.com/{owner}/{repo}/{b}/{path + '/' if path else ''}SKILL.md" for b in branches]
    # 仓库根
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?$", u)
    if m:
        return [f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{b}/SKILL.md" for b in ("main", "master")]
    return []


def install_from_url(url: str) -> dict:
    """GitHub 地址（仓库/目录/文件页均可）或任意直链 → 拉 SKILL.md → 安装。"""
    u = (url or "").strip()
    if not u.startswith("http"):
        return {"ok": False, "error": "这不是网址。把 GitHub 仓库/文件页地址发我，或直接把 SKILL.md 全文贴给我"}
    import requests as _rq

    last_err = ""
    for cand in _gh_candidates(u):
        try:
            r = _rq.get(cand, timeout=(6, 25))
            if r.status_code == 200:
                text = r.content.decode("utf-8-sig", "ignore")
                res = install_from_content(text, source=f"url:{cand[:80]}")
                if res.get("ok"):
                    res["fetched_from"] = cand
                return res
            last_err = f"{cand[:70]} → HTTP {r.status_code}"
        except Exception as e:
            last_err = f"{cand[:70]} → {type(e).__name__}"
    db.log_event("skill_fetch_failed", {"url": u[:100], "err": last_err[:80]})
    return {"ok": False, "error": (
        f"取不下来（{last_err}）。常见原因：①仓库里没有 SKILL.md 文件 ②分支不叫 main/master ③网络间歇阻断。"
        "解决办法：打开仓库把 SKILL.md 内容复制直接贴给我，或给我该文件的 raw 直链")}


def remove(name: str) -> dict:
    """卸载技能：目录移到 .temp/uninstalled_skills/（可救回，不硬删）。"""
    n = _sanitize_name(name)
    d = SKILLS_DIR / n
    if not d.exists():
        return {"ok": False, "error": f"没有「{n}」这个技能"}
    import shutil
    import time as _t

    dst = PROJECT_ROOT / ".temp" / "uninstalled_skills" / f"{n}-{int(_t.time())}"
    dst.mkdir(parents=True, exist_ok=True)
    shutil.move(str(d), str(dst / n))
    db.log_event("skill_removed", {"name": n, "backup": str(dst)})
    return {"ok": True, "result": f"技能「{n}」已卸载（备份在 .temp/uninstalled_skills，想反悔我可以找回）。"}


def register_tools() -> None:
    """注册技能工具：load_skill / install_skill / uninstall_skill（幂等）。"""
    from src.brain.tools.registry import _registry, register

    if "install_skill" not in _registry:

        def _tool_install_skill(url: str = "", content: str = "") -> dict:
            """用户给技能来源时装技能：优先 url；没 url 就把 content 当 SKILL.md 全文装。"""
            u = (url or "").strip()
            c = (content or "").strip()
            if u:
                return install_from_url(u)
            if c:
                return install_from_content(c, source="对话粘贴")
            return {"ok": False, "error": "给我 GitHub 地址（url）或 SKILL.md 全文（content）其一"}

        register(
            "install_skill", "安装一个技能（对话式装技能）：用户给 GitHub 仓库/目录/文件页地址、raw 直链，"
            "或直接贴 SKILL.md 全文时调用。装完立即生效（无需重启），把技能的功能和触发场景讲给用户听",
            {"url": "GitHub 地址或任意直链（可选）", "content": "SKILL.md 全文含 --- front-matter（可选，与 url 二选一）"},
            _tool_install_skill, dangerous=False,
        )

    if "uninstall_skill" not in _registry:

        def _tool_uninstall_skill(name: str = "") -> dict:
            n = (name or "").strip()
            if not n:
                return {"ok": True, "result": "当前技能：" + "、".join(s["name"] for s in state()["skills"])}

            return remove(n)

        register(
            "uninstall_skill", "卸载一个技能（用户说删掉/不要某技能时用；名字从 load_skill 清单或技能目录里取）",
            {"name": "技能名（空=列出当前技能清单）"},
            _tool_uninstall_skill, dangerous=False,
        )

    if "load_skill" in _registry:
        return

    def _tool_load_skill(name: str = "") -> dict:
        name = (name or "").strip()
        if not name:
            cat = catalog()
            return {"ok": True, "result": "可用技能：" + "、".join(s["name"] for s in cat) if cat else "（没有已启用的技能）"}
        body = get_body(name)
        if body is None:
            return {"ok": False, "error": f"没有「{name}」这个技能（说 load_skill 不带参数可看清单）"}
        return {"ok": True, "result": (
            f"【技能：{name}】完整指令如下，严格按此执行：\n{body}\n\n"
            "【执行铁律·本回合生效】技能已装载但尚未执行——现在禁止回复用户、禁止下结论：\n"
            "① 本回合你必须立即调用技能流程里第 1 步的工具（哪怕你以为结果明显，比如曲库可能是空的），"
            "把技能规定的每一步走完、拿到实际工具结果之后，才允许组织最终回复；\n"
            "② 禁止凭先验猜测拒绝任务（比如凭歌名猜测版权/付费，没实际搜索就拒绝）；"
            "要不要拒绝，只能基于你实际调工具查到的内容判定；\n"
            "③ 禁止说「我先看看/正在去找」然后不调工具就结束本回合——用户会以为你在干活，实际什么都没发生。"
        )[:7000]}

    from src.brain.tools.registry import register

    register(
        "load_skill", "取回一个技能的完整执行指令。对话里出现技能匹配场景、或系统提示要求启用某技能时调用",
        {"name": "技能名（从技能目录里选）"},
        _tool_load_skill, dangerous=False,
    )
