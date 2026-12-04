"""技能系统（Phase 1 · Step 8）：SKILL.md 目录 + 按需加载。

结构：skills/<名字>/SKILL.md，front-matter 三行键值：
    name:        技能名
    description: 一句话说明
    trigger:     什么场景该用（给 LLM 的匹配依据）

加载策略：目录（名字+触发场景）常驻对话提示，正文由 LLM 调 load_skill 工具按需取回，
不占常驻上下文。启停状态存 db setting "skills_state"。
"""
from __future__ import annotations

import re
from pathlib import Path

from src.brain import db
from src.common.paths import PROJECT_ROOT

SKILLS_DIR = PROJECT_ROOT / "skills"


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


def register_tools() -> None:
    """注册 load_skill 工具（幂等）。"""
    from src.brain.tools.registry import _registry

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
        return {"ok": True, "result": f"【技能：{name}】完整指令如下，严格按此执行：\n{body}"[:6000]}

    from src.brain.tools.registry import register

    register(
        "load_skill", "取回一个技能的完整执行指令。对话里出现技能匹配场景、或系统提示要求启用某技能时调用",
        {"name": "技能名（从技能目录里选）"},
        _tool_load_skill, dangerous=False,
    )
