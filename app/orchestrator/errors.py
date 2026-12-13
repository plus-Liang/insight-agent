"""编排层错误码（P5-C4 写死的四个失败原因）。

只暴露固定错误码与固定英文原因，**不携带**请求/模型输出内容：
- ``STEP_LIMIT``：计划步骤超过 6 步；
- ``TIMEOUT``：单步 >60s 或整会话 >120s；
- ``TOOL_FAILED``：必需工具（A internal API）调用失败；
- ``SCHEMA_INVALID``：模型产物 JSON 校验失败。

任务归属/鉴权等 A 侧错误在 ``app.a_client`` 里映射到 ``TIMEOUT`` 或 ``TOOL_FAILED``，
避免把 A 的响应正文（可能是材料）带进 B 的日志与数据库。
"""

from __future__ import annotations

STEP_LIMIT = "STEP_LIMIT"
TIMEOUT = "TIMEOUT"
TOOL_FAILED = "TOOL_FAILED"
SCHEMA_INVALID = "SCHEMA_INVALID"

ERROR_REASONS: dict[str, str] = {
    STEP_LIMIT: "plan exceeded the 6-step limit",
    TIMEOUT: "session or step exceeded the time budget",
    TOOL_FAILED: "a required tool call failed",
    SCHEMA_INVALID: "model output failed schema validation",
}


class OrchestrationFailure(RuntimeError):
    """编排失败基类：``code`` 必须是上面四个错误码之一。"""

    code = TOOL_FAILED

    def __init__(self, message: str = "") -> None:
        super().__init__(message or ERROR_REASONS.get(self.code, self.code))


class StepLimitError(OrchestrationFailure):
    code = STEP_LIMIT


class SessionTimeoutError(OrchestrationFailure):
    code = TIMEOUT


class StepTimeoutError(OrchestrationFailure):
    code = TIMEOUT


class ToolFailureError(OrchestrationFailure):
    code = TOOL_FAILED


def reason_for(code: str | None) -> str | None:
    """错误码 → 固定原因；未知码返回 ``None``（不把异常原文透给 CLI）。"""
    return ERROR_REASONS.get(code or "")