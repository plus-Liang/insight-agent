"""工具层：只保留「问材料（ask）」链路需要的三个工具，可单测、可被编排与 MCP 复用。

- ``get_material``：A 的 task + result，只保留结构化字段（无 transcript）；
- ``answer_question``：走 A 内部 LLM 代理，1..5 条材料 → 带 ``sources`` 的答案；
- ``report_usage``：从 step/run_meta 汇总本会话 token，**不写 A**。

工具只依赖注入的 A 客户端/仓储（duck typing），不读环境、不落正文、不建持久索引。
"""

from app.tools.answer import AnswerQuestionResult, AnswerQuestionSchemaError, AnswerQuestionTool
from app.tools.errors import TIMEOUT, TOOL_FAILED, ToolError, ToolInputError
from app.tools.material import GetMaterialTool
from app.tools.usage import ReportUsageTool, UsageReport

__all__ = [
    "TIMEOUT",
    "TOOL_FAILED",
    "AnswerQuestionResult",
    "AnswerQuestionSchemaError",
    "AnswerQuestionTool",
    "GetMaterialTool",
    "ReportUsageTool",
    "ToolError",
    "ToolInputError",
    "UsageReport",
]