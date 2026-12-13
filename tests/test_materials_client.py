"""P6-C1 材料客户端：路径/头/白名单解析、错误映射、无 token、无 transcript。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.a_client import AAuthError, AClientError, ABadResponseError, ATimeoutError
from app.config import ConfigError
from app.retrieval.materials import MaterialsClient

TOKEN = "unit-test-token-0123456789abcdef"

FULL_ITEM = {
    "task_id": 926,
    "scene": "meeting",
    "summary": "项目周会摘要",
    "keypoints": [{"title": "排期", "detail": "下周一交付"}],
    "snippets": [{"text": "客户提到延迟", "start": 0, "end": 6}],
    "todos": [{"action": "发送周报", "owner": "张三", "deadline": "周五", "done": False}],
    "updated_at": "2026-12-11T10:00:00Z",
}


def _client(handler) -> MaterialsClient:
    http = httpx.Client(base_url="http://a.internal", transport=httpx.MockTransport(handler))
    return MaterialsClient(token=TOKEN, http_client=http)


def test_get_materials_sends_contract_request_and_parses_fields() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"items": [dict(FULL_ITEM)]})

    client = _client(handler)
    try:
        items = client.get_materials("meeting", user_id=2, limit=5)
    finally:
        client.close()

    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/api/v1/internal/agent/materials"
    assert dict(request.url.params) == {"scene": "meeting", "limit": "5"}
    assert request.headers["X-Agent-Token"] == TOKEN
    assert request.headers["X-User-Id"] == "2"
    assert items == [FULL_ITEM]


def test_material_without_transcript_parses_and_transcript_is_dropped() -> None:
    payload = dict(FULL_ITEM)
    payload["transcript"] = "秘密原文"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [payload]})

    client = _client(handler)
    try:
        items = client.get_materials("meeting", user_id=2)
    finally:
        client.close()

    assert len(items) == 1
    assert set(items[0]) == {
        "task_id",
        "scene",
        "summary",
        "keypoints",
        "snippets",
        "todos",
        "updated_at",
    }
    assert "transcript" not in items[0]

    # 响应本来就没有 transcript 时同样不崩
    def bare_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"items": [{"task_id": 1, "scene": "meeting", "summary": "只有摘要"}]},
        )

    client = _client(bare_handler)
    try:
        bare = client.get_materials("meeting", user_id=2)
    finally:
        client.close()
    assert bare[0]["keypoints"] == []
    assert bare[0]["snippets"] == []
    assert bare[0]["todos"] == []
    assert bare[0]["updated_at"] == ""


def test_invalid_entries_are_skipped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [
                    {"task_id": "926", "scene": "meeting", "summary": "字符串 id 可解析"},
                    {"scene": "meeting", "summary": "缺 task_id"},
                    "junk",
                ]
            },
        )

    client = _client(handler)
    try:
        items = client.get_materials("meeting", user_id=2)
    finally:
        client.close()

    assert [item["task_id"] for item in items] == [926]


def test_limit_is_bounded_before_sending() -> None:
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.params["limit"])
        return httpx.Response(200, json={"items": []})

    client = _client(handler)
    try:
        client.get_materials("meeting", user_id=2, limit=999)
        client.get_materials("meeting", user_id=2, limit=0)
    finally:
        client.close()

    assert captured == ["100", "1"]


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, AAuthError), (403, AAuthError), (500, AClientError)],
)
def test_http_errors_map_without_leaking_body_or_token(status: int, expected: type[Exception]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="secret transcript body")

    client = _client(handler)
    try:
        with pytest.raises(expected) as excinfo:
            client.get_materials("meeting", user_id=2)
    finally:
        client.close()

    message = str(excinfo.value)
    assert TOKEN not in message
    assert "secret transcript" not in message
    assert isinstance(excinfo.value, AClientError)


def test_timeout_maps_to_timeout_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client = _client(handler)
    try:
        with pytest.raises(ATimeoutError) as excinfo:
            client.get_materials("meeting", user_id=2)
    finally:
        client.close()

    assert excinfo.value.code == "TIMEOUT"


@pytest.mark.parametrize(
    "payload",
    [
        "<html>not json</html>",
        {"items": "not-a-list"},
        {"items": [{"task_id": 1}], "extra": "ok"},  # 仍是合法对象，仅确认不崩
    ],
)
def test_bad_payload_mapping(payload) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(payload, str):
            return httpx.Response(200, text=payload)
        return httpx.Response(200, json=payload)

    client = _client(handler)
    try:
        if isinstance(payload, str) or not isinstance(payload.get("items"), list):
            with pytest.raises(ABadResponseError):
                client.get_materials("meeting", user_id=2)
        else:
            assert client.get_materials("meeting", user_id=2)[0]["scene"] == ""
    finally:
        client.close()


def test_missing_token_raises_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_INTERNAL_TOKEN", raising=False)

    with pytest.raises(ConfigError) as excinfo:
        MaterialsClient(base_url="http://a.internal")

    assert "AGENT_INTERNAL_TOKEN" in str(excinfo.value)


def test_empty_explicit_token_raises_config_error() -> None:
    with pytest.raises(ConfigError):
        MaterialsClient(base_url="http://a.internal", token="   ")


def test_blank_scene_and_user_are_rejected_before_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应被调用
        raise AssertionError("must not call A with an invalid scene/user")

    client = _client(handler)
    try:
        with pytest.raises(AClientError):
            client.get_materials("", user_id=2)
        with pytest.raises(AClientError):
            client.get_materials("meeting", user_id="  ")
    finally:
        client.close()