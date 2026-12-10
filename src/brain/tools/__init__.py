"""Agent 工具层：注册表 + 调用协议 + 安全层。

调用协议（ReAct JSON，模型无关——deepseek-reasoner 不支持 Function Calling 的兼容方案）：
    LLM 在回复中输出 [[TOOL]] {"tool": "...", "args": {...}} [[/TOOL]]
    → 框架剥离、执行、把结果作为 tool_result 回填上下文 → LLM 生成最终答复
    → 用户无感知，只见自然语言 + 工具气泡

安全层（高危工具强制，代码级不可绕过）：
    1. organize/clean 一律 dry-run 先行，执行需一次性令牌
    2. 删除 = 回收站（send2trash），绝不直接删
    3. 目录/清理项白名单来自安全授权页（db settings）
    4. 全部操作写 events 审计 + manifest（可撤销）

导入本包即在 registry 注册全部内置工具。
"""
from src.brain.tools import builtin  # noqa: F401  触发注册
from src.brain.tools import external  # noqa: F401  web_search / fetch_url
from src.brain.tools import netease_music  # noqa: F401  网易云音乐 weapi 直连（2026-12-10）
from src.brain.tools import followup  # noqa: F401  ask_followup 追问超时自动推进（2026-12-10 T4）
from src.brain.tools import exec_tools  # noqa: F401  run_python / shell_exec / file_search / browser（2026-12-10）
from src.brain.tools import task_tools  # noqa: F401  任务流工具组
from src.brain.tools import memory_tools  # noqa: F401  remember / recall / forget
from src.brain.tools import agent_tools  # noqa: F401  dispatch_agent
from src.brain.tools.registry import (  # noqa: F401
    TOOLS,
    call_tool,
    execute,
    extract_blocks,
    issue_token,
    pending,
    spend_token,
    tool_manifest,
    tool_specs,
)
