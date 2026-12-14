"""A internal 最小客户端：路径/头/chat 请求体，以及超时/鉴权/坏响应的明确映射。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.a_client import (
    CONNECT_TIMEOUT_S,
    DEFAULT_TIMEOUT_S,
    MAX_TOKENS,
    PASSTHROUGH_CODES,
    AAuthError,
    AByokUnavailableError,
    AClientError,
    ABadResponseError,
    AInternalClient,
    AModelUnavailableError,
    AQuotaError,
    ATaskNotFoundError,
    ATimeoutError,
)

TOKEN = "unit-test-token-0123456789abcdef"


def _client(handler) -> AInternalClient:
    http = httpx.Client(base_url="http://a.internal", transport=httpx.MockTransport(handler))
    return AInternalClient(token=TOKEN, http_client=http)


def test_get_material_combines_task_and_result_and_sends_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/result"):
            return httpx.Response(200, json={"task_id": 9, "summary": "s", "todos": []})
        return httpx.Response(200, json={"task_id": 9, "status": "DONE", "scene": "meeting"})

    client = _client(handler)
    try:
        material = client.get_material("9", "2")
    finally:
        client.close()

    assert material["task"]["scene"] == "meeting"
    assert material["result"]["summary"] == "s"
    assert [request.url.path for request in seen] == [
        "/api/v1/internal/agent/tasks/9",
        "/api/v1/internal/agent/tasks/9/result",
    ]
    for request in seen:
        assert request.headers["X-Agent-Token"] == TOKEN
        assert request.headers["X-User-Id"] == "2"


def test_list_siblings_caps_limit_and_returns_objects() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.url.params))
        return httpx.Response(200, json=[{"task_id": 7}, "junk", {"task_id": 6}])

    client = _client(handler)
    try:
        siblings = client.list_siblings("9", "2", limit=99)
    finally:
        client.close()

    assert captured == {"limit": "5"}
    assert [item["task_id"] for item in siblings] == [7, 6]


def test_chat_builds_bounded_body_and_parses_usage() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "content": '{"summary": "s"}',
                "model": "deepseek-flash",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "funded_by": "platform",
            },
        )

    client = _client(handler)
    try:
        result = client.chat(
            user_id="2",
            task_id="9",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=99999,
            temperature=5,
        )
    finally:
        client.close()

    assert captured["path"] == "/api/v1/internal/agent/chat"
    body = captured["body"]
    assert body["user_id"] == 2 and body["task_id"] == 9
    assert body["max_tokens"] == 8192
    assert body["temperature"] == 0.7
    assert result.total_tokens == 15
    assert result.model == "deepseek-flash"


def test_default_runtime_budget_is_60s_and_8192_tokens() -> None:
    """P5-C7 放宽：HTTP 默认 60s（连接 5s）、chat max_tokens 默认/上限 8192。"""
    assert DEFAULT_TIMEOUT_S == 60.0
    assert CONNECT_TIMEOUT_S == 5.0
    assert MAX_TOKENS == 8192

    client = AInternalClient("http://a.internal", TOKEN)
    try:
        assert client._client.timeout.read == 60.0
        assert client._client.timeout.connect == 5.0
    finally:
        client.close()


@pytest.mark.parametrize(("requested", "expected"), [(8192, 8192), (8193, 8192), (1, 1)])
def test_chat_max_tokens_boundary(requested: int, expected: int) -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"content": "ok", "usage": {}})

    client = _client(handler)
    try:
        client.chat(
            user_id="1",
            task_id="1",
            messages=[{"role": "user", "content": "x"}],
            max_tokens=requested,
        )
    finally:
        client.close()
    assert captured["body"]["max_tokens"] == expected


def test_chat_falls_back_to_prompt_plus_completion() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"content": "x", "usage": {"prompt_tokens": 3, "completion_tokens": 4}},
        )

    client = _client(handler)
    try:
        assert client.chat(user_id="1", task_id="1", messages=[{"role": "user", "content": "x"}]).total_tokens == 7
    finally:
        client.close()


def test_timeout_maps_to_timeout_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client = _client(handler)
    try:
        with pytest.raises(ATimeoutError) as excinfo:
            client.get_material("9", "2")
    finally:
        client.close()
    assert excinfo.value.code == "TIMEOUT"


@pytest.mark.parametrize(("status", "expected"), [(401, AAuthError), (403, AAuthError), (500, AClientError)])
def test_http_errors_map_without_echoing_body(status: int, expected: type[Exception]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="secret body transcript")

    client = _client(handler)
    try:
        with pytest.raises(expected) as excinfo:
            client.get_material("9", "2")
    finally:
        client.close()
    assert TOKEN not in str(excinfo.value)
    assert "secret body" not in str(excinfo.value)


def test_bad_json_maps_to_bad_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    client = _client(handler)
    try:
        with pytest.raises(ABadResponseError):
            client.get_material("9", "2")
    finally:
        client.close()


def test_chat_rejects_non_numeric_task_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应被调用
        raise AssertionError("must not call A for an invalid id")

    client = _client(handler)
    try:
        with pytest.raises(AClientError):
            client.chat(user_id="1", task_id="task-x", messages=[{"role": "user", "content": "x"}])
    finally:
        client.close()


# ---------------------------------------------------------------- P6-Agent 页：错误保真


def test_get_task_reads_metadata_endpoint_with_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"task_id": 9, "status": "DONE", "scene": "meeting"})

    client = _client(handler)
    try:
        task = client.get_task("9", "2")
    finally:
        client.close()

    assert task["status"] == "DONE"
    assert [request.url.path for request in seen] == ["/api/v1/internal/agent/tasks/9"]
    assert seen[0].headers["X-Agent-Token"] == TOKEN
    assert seen[0].headers["X-User-Id"] == "2"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (404, {"code": "TASK_NOT_FOUND", "message": "UPSTREAM_SECRET_TEXT"}, ATaskNotFoundError),
        (429, {"code": "AGENT_QUOTA_EXCEEDED", "message": "UPSTREAM_SECRET_TEXT"}, AQuotaError),
        (503, {"code": "MODEL_UNAVAILABLE", "message": "UPSTREAM_SECRET_TEXT"}, AModelUnavailableError),
        (503, {"code": "BYOK_UNAVAILABLE", "message": "UPSTREAM_SECRET_TEXT"}, AByokUnavailableError),
        (503, {"code": "SOMETHING_ELSE", "message": "UPSTREAM_SECRET_TEXT"}, AClientError),
        (500, {"code": "INTERNAL_ERROR", "message": "UPSTREAM_SECRET_TEXT"}, AClientError),
    ],
)
def test_business_rejections_are_classified_by_status_and_code(status, body, expected) -> None:
    """契约 §5.2：A 的额度/模型/Key 拒绝必须保真，不能吞成 TOOL_FAILED。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    client = _client(handler)
    try:
        with pytest.raises(expected) as excinfo:
            client.chat(user_id="1", task_id="1", messages=[{"role": "user", "content": "x"}])
    finally:
        client.close()

    if expected is AClientError:
        assert type(excinfo.value) is AClientError
    assert excinfo.value.code in {"TASK_NOT_FOUND", "AGENT_QUOTA_EXCEEDED", "MODEL_UNAVAILABLE",
                                  "BYOK_UNAVAILABLE", "TOOL_FAILED"}
    assert body["message"] not in str(excinfo.value)  # 不回显 A 的 message 字段


def test_passthrough_codes_are_exactly_the_three_business_codes() -> None:
    from app.orchestrator.errors import PASSTHROUGH_CODES as ORCHESTRATOR_CODES

    assert PASSTHROUGH_CODES == ("AGENT_QUOTA_EXCEEDED", "MODEL_UNAVAILABLE", "BYOK_UNAVAILABLE")
    # 两处定义必须同步（a_client 决定"哪些 A 错误被分类"，errors 决定"哪些码被透传"）
    assert ORCHESTRATOR_CODES == PASSTHROUGH_CODES


def test_error_code_parsing_tolerates_non_json_error_bodies() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="<html>gateway</html>")

    client = _client(handler)
    try:
        with pytest.raises(AClientError) as excinfo:
            client.get_task("9", "2")
    finally:
        client.close()
    assert type(excinfo.value) is AClientError
    assert "gateway" not in str(excinfo.value)