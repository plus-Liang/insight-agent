"""工具层：五个独立工具，可单测、可被编排与 MCP 复用。

- ``get_material``：A 的 task + result，只保留结构化字段（无 transcript）；
- ``list_siblings``：同标签近 5 条，只带**未完成** todos 并补 ``source_task_id``；
- ``search_related``：P6-C2 同场景 BM25 检索，取 top 5 related（失败由编排回退 siblings）；
- ``extract_actions``：走 A 内部 LLM 代理，产物仍过 C4 同款 schema/零编造校验；
- ``report_usage``：从 step/run_meta 汇总本会话 token，**不写 A**。

工具只依赖注入的 A 客户端/仓储（duck typing），不读环境、不落正文、不建持久索引。
"""

from app.tools.actions import ExtractActionsResult, ExtractActionsSchemaError, ExtractActionsTool
from app.tools.answer import AnswerQuestionResult, AnswerQuestionSchemaError, AnswerQuestionTool
from app.tools.errors import TIMEOUT, TOOL_FAILED, ToolError, ToolInputError
from app.tools.material import GetMaterialTool
from app.tools.retrieval import SearchRelatedTool
from app.tools.siblings import ListSiblingsTool
from app.tools.usage import ReportUsageTool, UsageReport

__all__ = [
    "TIMEOUT",
    "TOOL_FAILED",
    "AnswerQuestionResult",
    "AnswerQuestionSchemaError",
    "AnswerQuestionTool",
    "ExtractActionsResult",
    "ExtractActionsSchemaError",
    "ExtractActionsTool",
    "GetMaterialTool",
    "ListSiblingsTool",
    "ReportUsageTool",
    "SearchRelatedTool",
    "ToolError",
    "ToolInputError",
    "UsageReport",
]