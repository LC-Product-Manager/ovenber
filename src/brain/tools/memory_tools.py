# -*- coding: utf-8 -*-
"""长期记忆工具（2026-12-07）：LLM 在对话中主动记忆/查询/遗忘。

仅主控可用（子 Agent 白名单不含这三个，防止越权读写记忆）。
说话人身份由 memory._CTX 提供（chat.py 每轮设置）——未识别用户也能用（落到全局记忆）。
"""
from __future__ import annotations

from src.brain import memory
from src.brain.tools.registry import register


def _tool_remember(content: str = "", category: str = "fact", name: str = "") -> dict:
    """把用户的持久事实/偏好/安排存入长期记忆（跨会话有效）。"""
    r = memory.remember(content, category, name)
    if r.get("ok"):
        r["result"] += "。不用专门宣布已记住，自然继续对话即可。"
    return r


def _tool_recall(keyword: str = "", limit: int = 10) -> dict:
    """查长期记忆：keyword 空则列最近的；带编号，forget 可用编号删。"""
    return memory.recall(keyword, limit)


def _tool_forget(keyword: str = "", mid: int = 0) -> dict:
    """按编号或关键词删除长期记忆（用户要求忘记时用）。"""
    return memory.forget(keyword, mid)


register(
    "remember", "把用户的持久事实/偏好/安排写入长期记忆（跨重启有效）。category: fact事实/preference偏好/schedule安排/name称呼",
    {"content": "一句话事实（含主语、时间等要素）", "category": "fact|preference|schedule|name|other（默认fact）",
     "name": "可选短语键（如：称呼、老家）；同名会被更新"},
    _tool_remember,
)
register(
    "recall", "查长期记忆（跨会话记忆）。keyword 空列最近全部，带编号",
    {"keyword": "关键词（可空）", "limit": "条数上限，默认10"},
    _tool_recall,
)
register(
    "forget", "删除长期记忆：用户明确说忘记/别记时用",
    {"keyword": "按关键词模糊删（可空）", "mid": "按 recall 列出的编号精确删（优先）"},
    _tool_forget,
)
