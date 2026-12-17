"""B → A 内网 internal API 的最小客户端（P5-C4 只做这 4 个调用）。

边界：
- 只发 ``X-Agent-Token`` + ``X-User-Id``，不接触模型 Key、不直连模型厂商；
- 错误映射明确：超时 → ``ATimeoutError(code=TIMEOUT)``，401/403 → ``AAuthError``，
  其它 4xx/5xx/坏 JSON → ``AClientError/ABadResponseError(code=TOOL_FAILED)``；
- **P6-Agent 页（契约 §5.2）**：A 的业务拒绝必须保真，不能一律吞成 ``TOOL_FAILED``——
  404 → ``ATaskNotFoundError(code=TASK_NOT_FOUND)``；429 或 body.code=AGENT_QUOTA_EXCEEDED →
  ``AQuotaError``；503 且 body.code=MODEL_UNAVAILABLE / BYOK_UNAVAILABLE → 同名错误类。
  只读 A 的 ``{code,message}`` 里的 **code**，不把 message/正文带进异常文本；
- 异常消息不含 token、响应正文或请求消息（避免把材料带进日志）。

运行时预算（与 runner 一致）：单次 A HTTP 调用默认 60s（连接 5s），
chat 请求 ``max_tokens`` 默认/上限 8192（配合 A 侧放宽，避免 flash 推理 token 被截断）。

A 侧契约（P5-C1/C2，字段 snake_case）：
- ``GET /api/v1/internal/agent/tasks/{id}``
- ``GET /api/v1/internal/agent/tasks/{id}/result``
- ``GET /api/v1/internal/agent/tasks/{id}/siblings?limit=N``（N=1..5）
- ``POST /api/v1/internal/agent/chat``
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

DEFAULT_TIMEOUT_S = 60.0
CONNECT_TIMEOUT_S = 5.0
MAX_TOKENS = 8192
MAX_TEMPERATURE = 0.7


class AClientError(RuntimeError):
    """调用 A 失败；``code`` 供编排层映射到 TOOL_FAILED / TIMEOUT。"""

    code = "TOOL_FAILED"


class ATimeoutError(AClientError):
    code = "TIMEOUT"


class AAuthError(AClientError):
    code = "TOOL_FAILED"


class ABadResponseError(AClientError):
    code = "TOOL_FAILED"


# ---------------- P6-Agent 页：A 的业务拒绝保真（契约 §5.2） ----------------


class ATaskNotFoundError(AClientError):
    """A 返回 404：任务不存在/不属于该用户/在回收站（A 不泄露存在性）。"""

    code = "TASK_NOT_FOUND"


class AQuotaError(AClientError):
    """A 返回 429（或 body.code=AGENT_QUOTA_EXCEEDED）：本月 Agent 额度已用完。"""

    code = "AGENT_QUOTA_EXCEEDED"


class AModelUnavailableError(AClientError):
    """A 返回 503 + body.code=MODEL_UNAVAILABLE：部署没有可用云端模型。"""

    code = "MODEL_UNAVAILABLE"


class AByokUnavailableError(AClientError):
    """A 返回 503 + body.code=BYOK_UNAVAILABLE：用户 Key 不可用且不回退平台 Key。"""

    code = "BYOK_UNAVAILABLE"


#: 需要原样透传成会话 ``error_code`` 的 A 业务码（其余仍归 TOOL_FAILED/TIMEOUT）。
PASSTHROUGH_CODES = (
    AQuotaError.code,
    AModelUnavailableError.code,
    AByokUnavailableError.code,
)


def _error_code_of(response: httpx.Response) -> str | None:
    """只读 A 错误响应里的 ``code`` 字段；坏 JSON/缺字段 → None（绝不回显正文）。"""
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    code = payload.get("code")
    return code if isinstance(code, str) and code.strip() else None


@dataclass(frozen=True)
class ChatResult:
    content: str
    model: str
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        total = self.usage.get("total_tokens")
        if isinstance(total, int):
            return max(0, total)
        prompt = self.usage.get("prompt_tokens")
        completion = self.usage.get("completion_tokens")
        if isinstance(prompt, int) and isinstance(completion, int):
            return max(0, prompt) + max(0, completion)
        return 0


def _int_id(value: str | int, name: str) -> int:
    if isinstance(value, bool):
        raise AClientError(f"{name} must be a positive integer")
    if isinstance(value, int):
        if value > 0:
            return value
        raise AClientError(f"{name} must be a positive integer")
    text = str(value).strip()
    if text.isdigit() and int(text) > 0:
        return int(text)
    raise AClientError(f"{name} must be a positive integer")


class AInternalClient:
    """最小 internal client；``http_client`` 可注入（测试用 MockTransport）。"""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
        http_client: httpx.Client | None = None,
    ) -> None:
        if http_client is None:
            if not base_url:
                raise AClientError("A base_url is required")
            http_client = httpx.Client(
                base_url=base_url.rstrip("/"),
                timeout=httpx.Timeout(timeout, connect=min(CONNECT_TIMEOUT_S, timeout)),
            )
            owns_client = True
        else:
            owns_client = False
        self._client = http_client
        self._token = (token or "").strip()
        self._owns_client = owns_client

    # ---------------- lifecycle ----------------

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "AInternalClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ---------------- transport ----------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        user_id: str | int,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        headers = {"X-User-Id": str(user_id), "Accept": "application/json"}
        if self._token:
            headers["X-Agent-Token"] = self._token
        try:
            response = self._client.request(method, path, headers=headers, json=json_body, params=params)
        except httpx.TimeoutException:
            raise ATimeoutError("A internal API timed out") from None
        except httpx.HTTPError:
            raise AClientError("A internal API is unreachable") from None

        status = response.status_code
        if status in (401, 403):
            raise AAuthError(f"A internal API rejected the service credentials (status={status})")
        if status == 404:
            # 任务不存在/不属于该 user/在回收站：A 用同一个 404，B 不猜测存在性
            raise ATaskNotFoundError("A internal API says the task does not exist for this user")
        if status == 429:
            raise AQuotaError("A rejected the call: the monthly agent quota is exhausted")
        if status == 503:
            code = _error_code_of(response)
            if code == AModelUnavailableError.code:
                raise AModelUnavailableError("A reports no cloud model is available")
            if code == AByokUnavailableError.code:
                raise AByokUnavailableError("A reports the user's model key is unavailable")
            raise AClientError(f"A internal API is unavailable (status={status})")
        if status >= 400:
            # 其它 4xx/5xx：仍按通用失败处理（body.code 不参与会话错误码）
            raise AClientError(f"A internal API returned an error (status={status})")
        try:
            return response.json()
        except ValueError:
            raise ABadResponseError("A internal API returned a non-JSON body") from None

    # ---------------- endpoints ----------------

    def get_task(self, task_id: str | int, user_id: str | int) -> dict[str, Any]:
        """P6-Agent 页：只读任务元数据（status/scene/display_name/…，无 transcript）。"""
        safe_id = quote(str(task_id), safe="")
        payload = self._request("GET", f"/api/v1/internal/agent/tasks/{safe_id}", user_id=user_id)
        if not isinstance(payload, dict):
            raise ABadResponseError("A internal task payload must be a JSON object")
        return payload

    def get_material(self, task_id: str | int, user_id: str | int) -> dict[str, Any]:
        """任务元数据 + 结构化结果（A 的 result 端点本身就无 transcript 字段）。"""
        task = self.get_task(task_id, user_id)
        safe_id = quote(str(task_id), safe="")
        result = self._request("GET", f"/api/v1/internal/agent/tasks/{safe_id}/result", user_id=user_id)
        if not isinstance(result, dict):
            raise ABadResponseError("A internal result payload must be a JSON object")
        return {"task": task, "result": result}

    def get_segments(
        self, task_id: str | int, user_id: str | int, *, from_index: int = 1, count: int = 20
    ) -> dict[str, Any]:
        """D-370 受控读原文：读任务的一段片段窗口（A 侧 ≤20 段 / 4KB）。

        返回 ``{"task_id","from","count","total","segments":[{text,speaker,line,start,end}],
        "truncated","has_more"}``；只读本人任务，越权由 A 返 404。
        """
        safe_id = quote(str(task_id), safe="")
        safe_from = max(1, int(from_index))
        safe_count = max(1, min(20, int(count)))
        payload = self._request(
            "GET",
            f"/api/v1/internal/agent/tasks/{safe_id}/segments",
            user_id=user_id,
            params={"from": safe_from, "count": safe_count},
        )
        if not isinstance(payload, dict):
            raise ABadResponseError("A internal segments payload must be a JSON object")
        return payload

    def list_siblings(
        self, task_id: str | int, user_id: str | int, *, limit: int = 5
    ) -> list[dict[str, Any]]:
        """同标签最近 N 条（A 侧限制 1..5）。"""
        safe_limit = max(1, min(5, int(limit)))
        safe_id = quote(str(task_id), safe="")
        payload = self._request(
            "GET",
            f"/api/v1/internal/agent/tasks/{safe_id}/siblings",
            user_id=user_id,
            params={"limit": safe_limit},
        )
        if not isinstance(payload, list):
            raise ABadResponseError("A internal siblings payload must be a JSON array")
        return [item for item in payload if isinstance(item, dict)]

    def chat(
        self,
        *,
        user_id: str | int,
        task_id: str | int,
        messages: list[dict[str, str]],
        max_tokens: int = MAX_TOKENS,
        temperature: float = 0.2,
    ) -> ChatResult:
        """走 A 的内部 LLM 代理；B 不接触模型 Key。"""
        body = {
            "user_id": _int_id(user_id, "user_id"),
            "task_id": _int_id(task_id, "task_id"),
            "messages": messages,
            "max_tokens": max(1, min(MAX_TOKENS, int(max_tokens))),
            "temperature": max(0.0, min(MAX_TEMPERATURE, float(temperature))),
        }
        payload = self._request("POST", "/api/v1/internal/agent/chat", user_id=user_id, json_body=body)
        if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
            raise ABadResponseError("A internal chat payload must contain string content")
        usage = payload.get("usage")
        return ChatResult(
            content=payload["content"],
            model=str(payload.get("model") or ""),
            usage=usage if isinstance(usage, dict) else {},
        )
