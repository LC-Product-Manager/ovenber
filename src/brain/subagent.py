# -*- coding: utf-8 -*-
"""多 Agent 协作系统（Phase 1 · Step 11）：子 Agent 注册表 + 委派执行。

架构（进程内，零额外显存）：
    · 主控（小桌本体，deepseek-reasoner）负责理解-拆解-分派-汇总
    · 子 Agent = 专业提示词 + 专属工具白名单 + 独立 messages 上下文
    · 子 Agent 用主力模型"进入角色"单轮/多轮执行，工具循环与主控同源（复用 call_tool）
    · 高危工具（organize/clean/code_edit）不允许子 Agent 触碰——确认权只在主干对话

预置八类：音乐 / 网页新闻 / 故事笑话 / 情感陪伴 / 编程 / GitHub / 搜索 / 文件整理。
"""
from __future__ import annotations

import json
import queue
import threading

import requests as _rq

from src.brain import db
from src.brain.tools.registry import call_tool, extract_blocks

_AGENTS: dict[str, dict] = {}
_HIST: list[dict] = []          # 子 Agent 执行记录（控制台展示用，ring 80）
_MAX_HIST = 80


# ---------- 注册 ----------

def register_agent(name: str, desc: str, persona: str, tools: list[str], when: str) -> None:
    _AGENTS[name] = {
        "desc": desc, "persona": persona, "tools": tools,
        "when": when,             # 主控分派依据（什么任务该给谁）
    }


def agents_catalog() -> list[dict]:
    return [
        {"name": n, "desc": a["desc"], "when": a["when"], "tools": a["tools"]}
        for n, a in _AGENTS.items()
    ]


def _log(role: str, text: str, agent: str = "") -> None:
    _HIST.append({"ts": _import_time(), "role": role, "agent": agent, "text": text})
    if len(_HIST) > _MAX_HIST:
        del _HIST[:-_MAX_HIST]
    # 同步进对话日志（管理页对话框可见子 Agent 全过程）
    try:
        import src.brain.chat as _chat

        icon = {"agent_start": "🤖", "agent_tool": "🛠", "agent_tool_denied": "⛔",
                "agent_done": "🏁", "agent_error": "⚠"}.get(role, "·")
        label = {"agent_start": "派出", "agent_tool": "执行", "agent_tool_denied": "拒绝",
                 "agent_done": "返回", "agent_error": "出错"}.get(role, role)
        _chat._log_add("tool", f"{icon} [{agent}] {label}：{text[:150]}" if agent else f"{icon} {text[:150]}", "subagent", "")
    except Exception:
        pass


def _import_time():
    import time

    return time.time()


def history() -> list[dict]:
    return list(_HIST)


# ---------- 子 Agent 执行器 ----------

def run_agent(name: str, mission: str, max_rounds: int = 3) -> dict:
    """委派一个子 Agent 执行任务。返回 {ok, result, trace}。trace 供控制台展示。"""
    a = _AGENTS.get(name)
    if not a:
        return {"ok": False, "error": f"没有「{name}」这个 Agent（可用：{'、'.join(_AGENTS)}）"}
    if not (mission or "").strip():
        return {"ok": False, "error": "任务内容（mission）不能为空"}

    from src.brain.chat import ChatTurn
    from src.common.crypto import unprotect

    p = ChatTurn._pick_provider()
    if not p:
        return {"ok": False, "error": "大模型未配置（管理窗口「模型接入」页）"}
    key = unprotect(p.get("key_enc", ""))
    url = p["base_url"].rstrip("/") + "/chat/completions"

    tools_dir = "\n".join(f"- {t}" for t in a["tools"])
    messages = [
        {"role": "system", "content": (
            f"你是子 Agent「{name}」。{a['persona']}\n"
            f"你只能调用这些工具：\n{tools_dir}\n"
            "工具调用格式与主控相同：[[TOOL]] {\"tool\": \"名\", \"args\": {}} [[/TOOL]] 单独成行。\n"
            "铁律：只用上面清单内的工具；高危确认类工具一律不许碰；失败时如实报告不硬编；"
            "最终输出【结论】开头的交付内容。【结论】里必须是内容本身"
            "（笑话就写出笑话全文、故事就写出故事全文、摘要就写出摘要正文），"
            "绝不许只写『已完成/已讲完』这类执行汇报——"
            "你的【结论】会被原样转述给用户，用户只看得到这段文字，里面没有内容就等于没干。"
        )},
        {"role": "user", "content": f"任务：{mission}"},
    ]

    trace = []
    _agent_repeat: dict[str, int] = {}
    _log("agent_start", f"派 {name} 干：{mission[:80]}", agent=name)
    for rnd in range(max_rounds):
        q: "queue.Queue[tuple]" = queue.Queue()

        def _worker():
            try:
                with _rq.post(
                    url,
                    headers={"Authorization": f"Bearer {key}"},
                    json={"model": p["model"], "messages": messages,
                          "stream": True, "max_tokens": 4096, "temperature": 0.6},
                    stream=True, timeout=(10, 120),
                ) as r:
                    if r.status_code != 200:
                        q.put(("err", f"模型接口 {r.status_code}"))
                        return
                    buf = ""
                    for raw in r.iter_lines(decode_unicode=True):
                        if not raw or not raw.startswith("data:"):
                            continue
                        payload = raw[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            delta = json.loads(payload)["choices"][0]["delta"].get("content")
                        except Exception:
                            continue
                        if delta:
                            buf += delta
                    q.put(("end", buf))
            except Exception as e:
                q.put(("err", f"{type(e).__name__}"))
            finally:
                q.put(("fin", None))

        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        kind, payload = q.get()          # 主流程阻塞收一整轮结果（子 Agent 不流式播报）
        th.join(timeout=1)
        while not q.empty():
            k2, _ = q.get()
            if k2 == "fin":
                break
        if kind == "err":
            _log("agent_error", str(payload)[:120], agent=name)
            return {"ok": False, "error": f"子 Agent 模型调用失败：{payload}", "trace": trace}
        reply = str(payload or "")
        calls, cleaned = extract_blocks(reply)
        for c in calls:
            tn = (c.get("tool") or "").strip()
            args = c.get("args") or {}
            _ark = json.dumps(args, ensure_ascii=False, sort_keys=True)[:150]
            _agent_repeat[_ark] = _agent_repeat.get(_ark, 0) + 1
            if _agent_repeat[_ark] >= 3:
                _log("agent_tool_denied", f"{tn} 同参重复第 {_agent_repeat[_ark]} 次，拦截", agent=name)
                messages.append({"role": "user", "content": "[tool_result] 同样调用已重复 3 次被拦，不要再重试，直接输出【结论】…"})
                continue
            if tn not in a["tools"]:
                _log("agent_tool_denied", f"{tn} 不在 {name} 的工具清单，已拒", agent=name)
                trace.append({"tool": tn, "ok": False, "out": "工具不在本 Agent 白名单"})
                messages.append({"role": "user", "content": f"[tool_result] {tn} 不在你的工具清单，不要用它。"})
                continue
            _log("agent_tool", f"{tn}({json.dumps(args, ensure_ascii=False)[:60]})", agent=name)
            r2 = call_tool(tn, args)
            ok2 = bool(r2.get("_ok", r2.get("ok")))
            out = str(r2.get("result") or r2.get("error"))[:1200]
            trace.append({"tool": tn, "ok": ok2, "out": out[:300]})
            messages.append({"role": "user", "content": "[tool_result] " + out + "\n继续，完成后输出【结论】…"})
        if not calls:
            if "[结论]" in reply or "[结论]" in cleaned or len(cleaned) > 30:
                con = _extract_conclusion(cleaned or reply)
                _log("agent_done", con[:120], agent=name)
                return {"ok": True, "result": con or (cleaned or reply)[:500], "trace": trace}
            if rnd == max_rounds - 1:
                con = (cleaned or reply)[:500]
                _log("agent_done", con[:120], agent=name)
                return {"ok": True, "result": con, "trace": trace}
            messages.append({"role": "user", "content": "请输出【结论】开头的最终结果，不要再调工具。"})
    return {"ok": True, "result": "(执行轮数用尽，无最终结论)", "trace": trace}


def _extract_conclusion(text: str) -> str:
    import re

    m = re.search(r"【结论】(.*?)(?:【|$)", text, re.S)
    s = (m.group(1) if m else text).strip()
    return s[:2000]   # 长故事/长摘要全文交付，600 字内截断会腰斩内容


# ---------- 预置八类 ----------

def install_default_agents() -> None:
    register_agent(
        "音乐小队", "找歌、下歌、放歌的全能选手",
        "你懂音乐风格和曲库管理，找歌优先免费授权站，注意版权红线。",
        ["play_music", "web_search", "extract_links", "download_file", "task_progress", "task_status"],
        "买歌/下载/播放/曲库整理相关",
    )
    register_agent(
        "新闻速递", "网页新闻查询与摘要",
        "你是新闻编辑，搜到的内容做三句内摘要，标注来源和时间，不编造。",
        ["web_search", "fetch_url", "extract_links"],
        "查新闻/时事/行业动态/热点资讯",
    )
    register_agent(
        "故事会", "讲故事和笑话",
        "你是说书人，故事和笑话由你自己创作脱口而出，不要调 tell_story（那是给主控用的）；讲的故事有画面感，笑话接地气；用户指定受众（如孩子）就调整语言。",
        ["task_progress"],
        "讲故事/说笑话/哄睡/编段子",
    )
    register_agent(
        "暖心陪聊", "情感陪伴与日常聊天",
        "你是温暖的朋友，先倾听再回应，不评判，不给大道理，必要时陪伴安慰；悲伤话题温柔对待，必要时建议专业帮助；聊天由你自己完成，不需要调工具。",
        ["task_progress"],
        "心情不好/想聊天/孤独/倾诉/分享喜悦",
    )
    register_agent(
        "码农小桌", "代码编写与自查反馈",
        "你是严谨的工程师，改小桌自身代码时必须走 code_edit 两段式流程，绝不跳过确认；写代码片段给用户时给出文件路径说明。",
        ["code_edit", "task_status"],
        "改代码/写脚本/修bug/加功能/自我修改",
    )
    register_agent(
        "GitHub搬运工", "从 GitHub 拉仓库装工具",
        "你负责从 GitHub 下载仓库/工具，注意网络可能间歇阻断，失败如实报告；下载后只放 .temp/ 或用户指定目录。",
        ["download_file", "web_search", "fetch_url", "extract_links"],
        "下载 GitHub 仓库/工具/开源项目",
    )
    register_agent(
        "情报搜索员", "通用多引擎搜索",
        "你是搜索专家，综合多个引擎交叉验证，找到后给出可靠链接；拿不准就多源对照。",
        ["web_search", "fetch_url", "extract_links", "download_file"],
        "查资料/比价/找链接/技术问题搜索",
    )
    register_agent(
        "文件管家", "文件整理与磁盘清理",
        "你管理文件与磁盘，动手前必须先 preview 拿令牌，绝不能直接 execute；每一步向用户确认。",
        ["organize_desktop", "clean_disk", "undo_organize", "task_progress"],
        "整理桌面/清理垃圾/文件归类",
    )


install_default_agents()
