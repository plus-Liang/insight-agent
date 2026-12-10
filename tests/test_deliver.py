"""P5-C6：候选交付（app/deliver.py）——稳定 id / 请求体 / 错误映射 / 无候选不调用。"""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from app.a_client import AAuthError, ABadResponseError, AClientError, ATimeoutError
from app.deliver import (
    MAX_ITEMS,
    agent_item_id,
    build_candidates,
    deliver_session,
    post_candidates,
)
from app.orchestrator.store import Store

TOKEN = "unit-test-token-0123456789abcdef"
BASE_URL = "http://a.internal"


def _client(handler) -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------- 稳定 id / 组装


def test_agent_item_id_is_stable_and_input_sensitive() -> None:
    first = agent_item_id("9", "sess-1", "a1")
    assert first == agent_item_id("9", "sess-1", "a1")
    assert len(first) == 64
    assert first == hashlib.sha256("9|sess-1|a1".encode("utf-8")).hexdigest()
    assert first != agent_item_id("9", "sess-2", "a1")
    assert first != agent_item_id("8", "sess-1", "a1")
    assert first != agent_item_id("9", "sess-1", "a2")


def test_build_candidates_keeps_contract_fields_and_drops_unsourced() -> None:
    action_items = [
        {
            "id": "a1",
            "who": "张三",
            "what": "提交预算",
            "when": "周五",
            "source_turn": 3,
            "source_task_id": None,
            "confidence": 0.9,
            "transcript": "绝不能发给 A 的正文",
            "extra": "dropped",
        },
        {
            "id": "a2",
            "who": None,
            "what": "整理清单",
            "when": None,
            "source_turn": None,
            "source_task_id": "7",
            "confidence": 0.7,
        },
        {  # 无来源 → 丢弃（A 侧也会丢，双保险）
            "id": "bad",
            "what": "无来源事项",
            "source_turn": None,
            "source_task_id": None,
        },
        {"id": "no-what", "source_turn": 1},
        "not-a-dict",
    ]

    items = build_candidates(task_id="9", session_id="sess-1", action_items=action_items)

    assert len(items) == 2
    assert set(items[0]) == {
        "agent_item_id",
        "who",
        "what",
        "when",
        "source_turn",
        "source_task_id",
        "confidence",
    }
    assert items[0]["agent_item_id"] == agent_item_id("9", "sess-1", "a1")
    assert items[0]["what"] == "提交预算"
    assert items[0]["source_turn"] == 3
    assert items[1]["source_task_id"] == "7"
    assert "transcript" not in json.dumps(items, ensure_ascii=False)
    assert "绝不能发给 A 的正文" not in json.dumps(items, ensure_ascii=False)


def test_build_candidates_caps_at_fifty() -> None:
    action_items = [
        {"id": f"a{i}", "what": f"事项{i}", "source_turn": 1} for i in range(MAX_ITEMS + 10)
    ]
    items = build_candidates(task_id="9", session_id="s", action_items=action_items)
    assert len(items) == MAX_ITEMS


def test_build_candidates_empty_or_bad_input_returns_empty() -> None:
    assert build_candidates(task_id="9", session_id="s", action_items=None) == []
    assert build_candidates(task_id="9", session_id="s", action_items="nope") == []


# ---------------------------------------------------------------- HTTP 请求体 / 错误映射


def test_post_candidates_sends_headers_and_contract_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"stored": 2})

    items = build_candidates(
        task_id="9",
        session_id="sess-1",
        action_items=[
            {"id": "a1", "who": "张三", "what": "提交预算", "when": "周五", "source_turn": 3},
            {"id": "a2", "what": "整理清单", "source_task_id": "7"},
        ],
    )
    client = _client(handler)
    try:
        result = post_candidates(
            base_url=BASE_URL,
            token=TOKEN,
            user_id="2",
            task_id="9",
            session_id="sess-1",
            items=items,
            http_client=client,
        )
    finally:
        client.close()

    assert result.posted == 2
    assert result.stored == 2
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == "/api/v1/internal/agent/candidates"
    assert request.headers["X-Agent-Token"] == TOKEN
    assert request.headers["X-User-Id"] == "2"
    body = json.loads(request.content)
    assert body["user_id"] == 2
    assert body["task_id"] == 9
    assert body["session_id"] == "sess-1"
    assert len(body["items"]) == 2
    assert body["items"][0]["what"] == "提交预算"
    # token 不进入请求体/日志文本
    assert TOKEN not in request.content.decode("utf-8")


def test_no_items_makes_no_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应被调用
        raise AssertionError("no request expected when there are no candidates")

    client = _client(handler)
    try:
        result = post_candidates(
            base_url=BASE_URL,
            token=TOKEN,
            user_id="1",
            task_id="9",
            session_id="s",
            items=[],
            http_client=client,
        )
    finally:
        client.close()
    assert (result.posted, result.stored) == (0, 0)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (500, AClientError),
        (400, AClientError),
        (429, AClientError),
        (401, AAuthError),
        (403, AAuthError),
    ],
)
def test_http_errors_map_to_explicit_types(status, expected) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="server exploded: secret-body")

    client = _client(handler)
    try:
        with pytest.raises(expected) as excinfo:
            post_candidates(
                base_url=BASE_URL,
                token=TOKEN,
                user_id="1",
                task_id="9",
                session_id="s",
                items=build_candidates(
                    task_id="9", session_id="s", action_items=[{"id": "a1", "what": "x", "source_turn": 1}]
                ),
                http_client=client,
            )
    finally:
        client.close()
    message = str(excinfo.value)
    assert TOKEN not in message
    assert "secret-body" not in message


def test_timeout_maps_to_atimeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = _client(handler)
    try:
        with pytest.raises(ATimeoutError):
            post_candidates(
                base_url=BASE_URL,
                token=TOKEN,
                user_id="1",
                task_id="9",
                session_id="s",
                items=build_candidates(
                    task_id="9", session_id="s", action_items=[{"id": "a1", "what": "x", "source_turn": 1}]
                ),
                http_client=client,
            )
    finally:
        client.close()


def test_bad_json_or_missing_stored_is_bad_response() -> None:
    for response in (
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"stored": "2"}),
        httpx.Response(200, json={"stored": -1}),
        httpx.Response(200, json=[]),
    ):
        def handler(request: httpx.Request, response=response) -> httpx.Response:
            return response

        client = _client(handler)
        try:
            with pytest.raises(ABadResponseError):
                post_candidates(
                    base_url=BASE_URL,
                    token=TOKEN,
                    user_id="1",
                    task_id="9",
                    session_id="s",
                    items=build_candidates(
                        task_id="9", session_id="s",
                        action_items=[{"id": "a1", "what": "x", "source_turn": 1}],
                    ),
                    http_client=client,
                )
        finally:
            client.close()


def test_missing_token_fails_fast_without_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request expected without a service token")

    client = _client(handler)
    try:
        with pytest.raises(AAuthError):
            post_candidates(
                base_url=BASE_URL,
                token="",
                user_id="1",
                task_id="9",
                session_id="s",
                items=build_candidates(
                    task_id="9", session_id="s", action_items=[{"id": "a1", "what": "x", "source_turn": 1}]
                ),
                http_client=client,
            )
    finally:
        client.close()


# ---------------------------------------------------------------- 从 run_meta.artifact 交付


def test_deliver_session_reads_artifact_and_posts(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    store.create_session("sess-1", "1", "9", "action_items")
    store.set_meta(
        "sess-1",
        "artifact",
        json.dumps(
            {
                "summary": "摘要",
                "action_items": [
                    {"id": "a1", "who": "张三", "what": "提交预算", "when": "周五", "source_turn": 2},
                    {"id": "a2", "what": "整理清单", "source_task_id": "7"},
                ],
                "notes": [],
            },
            ensure_ascii=False,
        ),
    )
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"stored": 2})

    client = _client(handler)
    try:
        result = deliver_session(
            store,
            session_id="sess-1",
            user_id="1",
            task_id="9",
            base_url=BASE_URL,
            token=TOKEN,
            http_client=client,
        )
    finally:
        client.close()

    assert result.posted == 2
    assert result.stored == 2
    assert [item["what"] for item in captured["body"]["items"]] == ["提交预算", "整理清单"]
    assert captured["body"]["session_id"] == "sess-1"


def test_deliver_session_without_artifact_makes_no_request(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    store.create_session("sess-failed", "1", "9", "action_items")
    store.finish("sess-failed", "failed", "TOOL_FAILED")

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("failed session must not trigger a candidates POST")

    client = _client(handler)
    try:
        result = deliver_session(
            store,
            session_id="sess-failed",
            user_id="1",
            task_id="9",
            base_url=BASE_URL,
            token=TOKEN,
            http_client=client,
        )
    finally:
        client.close()
    assert (result.posted, result.stored) == (0, 0)