"""编排层错误码（P5-C4 写死的四个失败原因 + P6-Agent 页三个透传码）。

只暴露固定错误码与固定英文原因，**不携带**请求/模型输出内容：
- ``STEP_LIMIT``：计划步骤超过 6 步；
- ``TIMEOUT``：单步 >60s 或整会话 >120s；
- ``TOOL_FAILED``：必需工具（A internal API）调用失败；
- ``SCHEMA_INVALID``：模型产物 JSON 校验失败。

P6-Agent 页（契约 §5.2）新增三个**透传码**，来自 A 的业务拒绝，必须保真而不是吞成
``TOOL_FAILED``（否则页面会把"额度用完"显示成"读取材料失败"）：
- ``AGENT_QUOTA_EXCEEDED``：A chat 返回 429（本月任务+对话共享额度已满）；
- ``MODEL_UNAVAILABLE``：A chat 返回 503 MODEL_UNAVAILABLE（部署无可用云端模型）；
- ``BYOK_UNAVAILABLE``：A chat 返回 503 BYOK_UNAVAILABLE（用户 Key 不可用，不回退平台）。

任务归属/鉴权等 A 侧错误在 ``app.a_client`` 里映射到 ``TIMEOUT`` / ``TOOL_FAILED`` /
``TASK_NOT_FOUND``，避免把 A 的响应正文（可能是材料）带进 B 的日志与数据库。
"""

from __future__ import annotations

STEP_LIMIT = "STEP_LIMIT"
TIMEOUT = "TIMEOUT"
TOOL_FAILED = "TOOL_FAILED"
SCHEMA_INVALID = "SCHEMA_INVALID"

AGENT_QUOTA_EXCEEDED = "AGENT_QUOTA_EXCEEDED"
MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
BYOK_UNAVAILABLE = "BYOK_UNAVAILABLE"

#: 需要原样透传成会话 error_code 的码（其余 A 失败仍归 TOOL_FAILED / TIMEOUT）。
PASSTHROUGH_CODES: tuple[str, ...] = (
    AGENT_QUOTA_EXCEEDED,
    MODEL_UNAVAILABLE,
    BYOK_UNAVAILABLE,
)

ERROR_REASONS: dict[str, str] = {
    STEP_LIMIT: "plan exceeded the 6-step limit",
    TIMEOUT: "session or step exceeded the time budget",
    TOOL_FAILED: "a required tool call failed",
    SCHEMA_INVALID: "model output failed schema validation",
    AGENT_QUOTA_EXCEEDED: "the monthly agent quota is exhausted",
    MODEL_UNAVAILABLE: "no cloud model is available in this deployment",
    BYOK_UNAVAILABLE: "the user's model key is unavailable",
}


class OrchestrationFailure(RuntimeError):
    """编排失败基类：``code`` 必须是上面错误码之一。"""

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


class PassthroughFailure(OrchestrationFailure):
    """A 的业务拒绝（额度/模型/Key）：错误码按实例的 ``code`` 原样透传。"""

    def __init__(self, code: str) -> None:
        if code not in PASSTHROUGH_CODES:
            raise ValueError(f"not a passthrough code: {code}")
        self.code = code
        super().__init__(ERROR_REASONS[code])


def reason_for(code: str | None) -> str | None:
    """错误码 → 固定原因；未知码返回 ``None``（不把异常原文透给 CLI/API）。"""
    return ERROR_REASONS.get(code or "")