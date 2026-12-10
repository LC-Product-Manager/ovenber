# -*- coding: utf-8 -*-
"""长期记忆（Phase 1 · Step 12，2026-12-07）。

定位：跨会话记住用户的事实/偏好/安排。与 user_profiles 的分工——
    user_profiles：管理页手动编辑的整段档案（保留不动）
    memories：对话中由小桌自动/手动积累的条目化记忆（本模块）

纪律：
    · 记忆绑定说话人（identity_id；空串=全局记忆，未识别时也生效）
    · 绝不记密码/密钥类信息（remember 入口硬拦截）
    · 每人上限 500 条，超量按最久未访问淘汰
    · 上下文（当前说话人）由 chat.run() 在每轮开始时设置
"""
from __future__ import annotations

import re
import time

from src.brain import db

MAX_PER_USER = 500                    # 每人记忆条数上限
SNAPSHOT_INJECT_CAP = 600             # 注入提示词的记忆文本上限（字符）
FORBIDDEN_PAT = re.compile(r"(密码|口令|验证码|支付密码|银行卡号|身份证号|apikey|api_key|token[:：])", re.I)

# 当前说话人上下文（进程内全局；chat.py 每轮设置）
_CTX: dict = {"identity_id": "", "name": ""}

CATEGORY_CN = {
    "fact": "事实", "preference": "偏好", "schedule": "安排",
    "name": "称呼", "other": "其他",
}


def set_current_speaker(identity_id: str, name: str) -> None:
    _CTX["identity_id"] = identity_id or ""
    _CTX["name"] = name or ""


def current_speaker() -> dict:
    return dict(_CTX)


def _norm_iid(identity_id: str | None) -> str:
    return (identity_id or "").strip()


def _hash(text: str) -> str:
    import hashlib

    return hashlib.md5((text or "").strip().encode("utf-8")).hexdigest()


def _tomb(conn, iid: str, name: str, content: str) -> None:
    """写入记忆墓碑：30 分钟内拦住同内容/同名自动重记（防“删了又长回来”）"""
    try:
        conn.execute(
            "INSERT INTO memory_tombstones(identity_id, name, content, content_hash, del_ts) "
            "VALUES(?,?,?,?,?)",
            (iid, (name or "")[:60], content, _hash(content), time.time()),
        )
    except Exception:
        pass  # 旧库无表时静默跳过（db.init 已建表，正常运行不会走到）


# ---------- 写入 ----------

def remember(content: str, category: str = "fact", name: str = "", identity_id: str | None = None) -> dict:
    """记住一条。同 identity + 同 name（或无 name 时同 content）→ 更新而非重复插入。
    防复活：与近期（30 分钟）刚被用户删除的完全同内容/同名条目 → 拒绝重记（用户要的）。"""
    content = (content or "").strip()
    if not content:
        return {"ok": False, "error": "content 不能为空"}
    if len(content) > 300:
        content = content[:300]
    if FORBIDDEN_PAT.search(content):
        return {"ok": False, "error": "这条像是密码/证件号等敏感信息，我不往长期记忆里存。请换一句不含敏感内容的事实。"}
    if category not in CATEGORY_CN:
        category = "other"
    name = (name or "").strip()[:60]
    iid = _norm_iid(identity_id if identity_id is not None else _CTX["identity_id"])
    now = time.time()

    # 防复活：刚被用户删除的同内容条目，不自动记回（同名不同内容=用户更新说法，放行；
    # 30 分钟后自动失效，避免永久挡住用户真想重记的）
    try:
        c = db._conn()
        try:
            row = c.execute(
                "SELECT 1 FROM memory_tombstones WHERE del_ts>? AND content_hash=? LIMIT 1",
                (now - 1800, _hash(content)),
            ).fetchone()
        finally:
            c.close()
        if row:
            return {"ok": False, "error": "这条刚被用户删除过，我不自动记回。需要的话请用户明确要求重新记住。"}
    except Exception:
        pass  # tombstone 表不存在（旧库未迁移）时放行

    c = db._conn()
    try:
        # 去重：有 name 按 name 匹配（当作可更新的键），否则按 content 精确匹配
        if name:
            row = c.execute(
                "SELECT id FROM memories WHERE identity_id=? AND name=? ORDER BY updated_at DESC LIMIT 1",
                (iid, name),
            ).fetchone()
        else:
            row = c.execute(
                "SELECT id FROM memories WHERE identity_id=? AND content=? ORDER BY updated_at DESC LIMIT 1",
                (iid, content),
            ).fetchone()
        if row:
            with c:
                c.execute(
                    "UPDATE memories SET content=?, category=?, updated_at=?, hits=hits+1 WHERE id=?",
                    (content, category, now, row[0]),
                )
            db.log_event("memory_update", {"id": row[0], "name": name or content[:40]})
            return {"ok": True, "result": f"已更新记忆「{(name or content)[:40]}」", "mid": row[0], "updated": True}
        with c:
            cur = c.execute(
                "INSERT INTO memories(identity_id, category, name, content, created_at, updated_at, hits) "
                "VALUES(?,?,?,?,?,?,0)",
                (iid, category, name, content, now, now),
            )
            mid = int(cur.lastrowid)
        # 每人超量淘汰：按 updated_at 最旧的删
        with c:
            n = c.execute("SELECT COUNT(*) FROM memories WHERE identity_id=?", (iid,)).fetchone()[0]
            if n > MAX_PER_USER:
                c.execute(
                    "DELETE FROM memories WHERE id IN ("
                    "  SELECT id FROM memories WHERE identity_id=? ORDER BY updated_at ASC LIMIT ?)",
                    (iid, n - MAX_PER_USER),
                )
    finally:
        c.close()
    db.log_event("memory_add", {"id": mid, "iid": iid, "cat": category, "text": content[:60]})
    return {"ok": True, "result": f"已记住「{(name or content)[:40]}」", "mid": mid, "updated": False}


def forget(keyword: str = "", mid: int = 0, identity_id: str | None = None) -> dict:
    """删除记忆：mid 精确删；keyword 模糊匹配 content/name 删（限本人或全局）。
    删除时写墓碑（tombstone）——30 分钟内阻止同内容被自动记回（防复活）。"""
    iid = _norm_iid(identity_id if identity_id is not None else _CTX["identity_id"])
    c = db._conn()
    try:
        if mid:
            row = c.execute("SELECT id, content, name FROM memories WHERE id=?", (mid,)).fetchone()
            if not row:
                return {"ok": False, "error": f"没有 id={mid} 的记忆"}
            with c:
                c.execute("DELETE FROM memories WHERE id=?", (mid,))
                _tomb(c, iid, row[2] or "", row[1] or "")
            db.log_event("memory_del", {"id": mid, "by": "mid"})
            return {"ok": True, "result": f"已删除记忆「{(row[1] or '')[:40]}」", "deleted": 1}
        kw = (keyword or "").strip()
        if not kw:
            return {"ok": False, "error": "请给 keyword 关键词或 mid 编号（可先 recall 列出来看编号）"}
        with c:
            rows = c.execute(
                "SELECT id, content, name FROM memories "
                "WHERE identity_id IN (?, '') AND (content LIKE ? OR name LIKE ?)",
                (iid, f"%{kw}%", f"%{kw}%"),
            ).fetchall()
            cur = c.execute(
                "DELETE FROM memories WHERE identity_id IN (?, '') AND (content LIKE ? OR name LIKE ?)",
                (iid, f"%{kw}%", f"%{kw}%"),
            )
            n = cur.rowcount or 0
            for r in rows:
                _tomb(c, iid, r[2] or "", r[1] or "")
    finally:
        c.close()
    if not n:
        return {"ok": True, "result": f"没找到含「{kw[:30]}」的记忆（本人或全局范围内）", "deleted": 0}
    db.log_event("memory_del", {"kw": kw[:40], "n": n})
    return {"ok": True, "result": f"已删除 {n} 条含「{kw[:30]}」的记忆", "deleted": n}


# ---------- 查询 ----------

def recall(keyword: str = "", limit: int = 10, identity_id: str | None = None) -> dict:
    """查记忆：keyword 为空返回最近全部。命中顺带累加 hits（活跃度；不刷 updated_at）。
    2026-12-09 修复：未识别说话人（iid 空）时返回全部（本地个人助手，控制台本就全量可见，
    未识别时多为本人打字，按全局过滤会把其他归属的记忆全部藏住——实测 4 条只见 1 条）。"""
    iid = _norm_iid(identity_id if identity_id is not None else _CTX["identity_id"])
    limit = max(1, min(int(limit or 10), 50))
    kw = (keyword or "").strip()
    c = db._conn()
    try:
        if iid:
            scope = "identity_id IN (?, '')"
            args = [iid]
        else:
            scope = "1=1"                      # 未识别 → 全部可见
            args = []
        if kw:
            rows = c.execute(
                "SELECT m.id, m.category, m.name, m.content, m.updated_at, "
                "COALESCE(i.name,'') FROM memories m LEFT JOIN identities i ON i.id=m.identity_id "
                f"WHERE ({scope}) AND (m.content LIKE ? OR m.name LIKE ?) "
                "ORDER BY m.updated_at DESC LIMIT ?",
                (*args, f"%{kw}%", f"%{kw}%", limit),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT m.id, m.category, m.name, m.content, m.updated_at, "
                "COALESCE(i.name,'') FROM memories m LEFT JOIN identities i ON i.id=m.identity_id "
                f"WHERE ({scope}) ORDER BY m.updated_at DESC LIMIT ?",
                (*args, limit),
            ).fetchall()
        if rows:
            with c:
                c.executemany("UPDATE memories SET hits=hits+1 WHERE id=?",
                              [(r[0],) for r in rows])
    finally:
        c.close()
    if not rows:
        who = f"「{current_speaker()['name']}」" if current_speaker()["name"] else "本机"
        return {"ok": True, "result": f"{who}还没有相关记忆" + (f"（关键词「{kw[:20]}」）" if kw else "")}
    lines = []
    for r in rows:
        tag = CATEGORY_CN.get(r[1], r[1])
        nm = f"[{r[2]}] " if r[2] else ""
        own = f"（{r[5]}）" if r[5] else "（全局）"
        t = time.strftime("%m-%d", time.localtime(r[4]))
        lines.append(f"#{r[0]} ({tag}·{t}) {nm}{r[3]}{own}")
    return {"ok": True, "result": "记忆条目：\n" + "\n".join(lines), "count": len(rows)}


# ---------- 注入提示词 ----------

def snapshot_for(identity_id: str | None = None, cap: int = SNAPSHOT_INJECT_CAP) -> str:
    """把本人的记忆（事实/称呼优先，按活跃度+新旧排序）格式化为注入文本；空记忆返回空串。
    2026-12-09 修复：未识别说话人（iid 空）时注入全部记忆（不再只注全局——实测
    未识别时 4 条记忆只注 1 条，小桌对用户已存的事实“失忆”）。"""
    iid = _norm_iid(identity_id if identity_id is not None else _CTX["identity_id"])
    c = db._conn()
    try:
        if iid:
            rows = c.execute(
                "SELECT category, name, content FROM memories "
                "WHERE identity_id IN (?, '') "
                "ORDER BY CASE category WHEN 'name' THEN 0 WHEN 'preference' THEN 1 "
                "         WHEN 'fact' THEN 2 ELSE 3 END, updated_at DESC LIMIT 40",
                (iid,),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT category, name, content FROM memories "
                "ORDER BY CASE category WHEN 'name' THEN 0 WHEN 'preference' THEN 1 "
                "         WHEN 'fact' THEN 2 ELSE 3 END, updated_at DESC LIMIT 40",
            ).fetchall()
    finally:
        c.close()
    if not rows:
        return ""
    lines, total = [], 0
    for cat, nm, ct in rows:
        nm = f"[{nm}]" if nm else ""
        seg = f"{CATEGORY_CN.get(cat, cat)} {nm}{ct}"
        if total + len(seg) > cap:
            break
        lines.append(seg)
        total += len(seg)
    if not lines:
        lines = [f"{CATEGORY_CN.get(rows[0][0], rows[0][0])} {(rows[0][1] or '')}{rows[0][2]}"[:cap]]
    return "【长期记忆·关于TA】" + "；".join(lines)
