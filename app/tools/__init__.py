"""P5-C5 工具层：四个独立工具，可单测、可被编排与 MCP 复用。

- ``get_material``：A 的 task + result，只保留结构化字段（无 transcript）；
- ``list_siblings``：同标签近 5 条，只带**未完成** todos 并补 ``source_task_id``；
- ``extract_actions``：走 A 内部 LLM 代理，产物仍过 C4 同款 schema/零编造校验；
- ``report_usage``：从 step/run_meta 汇总本会话 token，**不写 A**。

工具只依赖注入的 A 客户端/仓储（duck typing），不读环境、不落正文、不建索引。
"""

from app.tools.actions import ExtractActionsResult, ExtractActionsSchemaError, ExtractActionsTool
from app.tools.errors import TIMEOUT, TOOL_FAILED, ToolError, ToolInputError
from app.tools.material import GetMaterialTool
from app.tools.siblings import ListSiblingsTool
from app.tools.usage import ReportUsageTool, UsageReport

__all__ = [
    "TIMEOUT",
    "TOOL_FAILED",
    "ExtractActionsResult",
    "ExtractActionsSchemaError",
    "ExtractActionsTool",
    "GetMaterialTool",
    "ListSiblingsTool",
    "ReportUsageTool",
    "ToolError",
    "ToolInputError",
    "UsageReport",
]