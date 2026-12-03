"""安全操作薄层（占位：真正的强制逻辑在 builtin/registry 里，本文件供 __init__ 聚合导出）。"""
from src.brain.tools.registry import issue_token, spend_token  # noqa: F401


def confirm_token(*a, **kw):  # 兼容旧名
    return issue_token(*a, **kw)


def get_confirmations() -> list:
    from src.brain.tools.registry import pending

    return pending()
