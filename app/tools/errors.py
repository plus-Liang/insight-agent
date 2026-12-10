"""工具层错误码：与编排层 ``app.orchestrator.errors`` 保持同一字符串口径。

工具不在这里捕获 A 客户端的异常：``AClientError.code`` 已经是 ``TOOL_FAILED`` /
``TIMEOUT``，由编排或 MCP 统一映射；本模块只负责入参/内部错误，消息不含材料内容。
"""

from __future__ import annotations

TOOL_FAILED = "TOOL_FAILED"
TIMEOUT = "TIMEOUT"


class ToolError(RuntimeError):
    """工具内部失败；默认映射为 ``TOOL_FAILED``。"""

    code = TOOL_FAILED


class ToolInputError(ToolError):
    """工具入参缺失/非法（例如 material 里没有 task_id/user_id）。"""