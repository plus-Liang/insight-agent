"""P3b 知识库问答：B 侧 HTTP 契约 + 检索/作答/缓存边界。

覆盖卡面验收：
- 无材料 / 无命中 → 明确「知识库里没有找到直接依据」，**不调模型**、不编 sources；
- 跨用户隔离（每问只拉 X-User-Id 的材料 + body.user_id 必须一致）；
- 上下文白名单（只有 summary/keypoints/todos/snippets(+title)，不读 transcript）；
- sources 去重 + 只认本次 top 5；
- 同用户同问题幂等缓存（第二次不调模型）；
- A/B 错误码（鉴权、400、A 不可用/超时、额度/模型不可用）；
- 不写回（不出现 candidates/todos 路径）。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.a_client import (
    AAuthError,
    AModelUnavailableError,
    AQuotaError,
    ATimeoutError,
)
from app.config import reset_settings_cache
from app.knowledge.service import (
    NO_BASIS_ANSWER,
    NO_MATERIAL_ANSWER,
    KnowledgeService,
)
from app.knowledge.rerank import RERANK_TEMPLATE_MARKER, RerankError, parse_rerank_ids
from app.main import app
from app.retrieval.materials import MaterialsClient

REPO_ROOT = Path(__file__).resolve().parents[1]
TOKEN = "unit-test-token-0123456789abcdef"
USER = 7
OTHER_USER = 8
PATH = "/api/v1/knowledge/ask"


# ---------------------------------------------------------------- 替身


@dataclass(frozen=True)
class FakeChatResponse:
    content: str
    total_tokens: int = 123
    model: str = "fake-model"


class FakeMaterials:
    """记录调用参数的材料客户端替身；``error`` 非空时抛出对应 A 异常。"""

    def __init__(
        self,
        items: list[dict[str, Any]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.items = items or []
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def __enter__(self) -> "FakeMaterials":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def get_recent(self, *, user_id: Any, limit: int = 50, q: str | None = None) -> list[dict[str, Any]]:
        self.calls.append({"user_id": str(user_id), "limit": limit, "q": q})
        if self.error is not None:
            raise self.error
        return list(self.items)


class FakeChat:
    """记录 messages 的对话客户端替身；``error`` 非空时抛出对应 A 异常。

    ``rerank_content`` / ``rerank_error`` 只对 rerank 请求生效（按 system 提示词指纹区分），
    便于在同一测试里分别控制「rerank 一次调用」与「作答调用」。
    """

    def __init__(
        self,
        content: str = "答案",
        *,
        total_tokens: int = 123,
        error: Exception | None = None,
        rerank_content: str | None = None,
        rerank_tokens: int = 50,
        rerank_error: Exception | None = None,
    ) -> None:
        self.content = content
        self.total_tokens = total_tokens
        self.error = error
        self.rerank_content = rerank_content
        self.rerank_tokens = rerank_tokens
        self.rerank_error = rerank_error
        self.calls: list[dict[str, Any]] = []

    def __enter__(self) -> "FakeChat":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def chat(
        self, *, user_id: Any, task_id: Any, messages: list[dict[str, str]]
    ) -> FakeChatResponse:
        self.calls.append({"user_id": str(user_id), "task_id": task_id, "messages": messages})
        is_rerank = bool(messages) and RERANK_TEMPLATE_MARKER in messages[0].get("content", "")
        if is_rerank and self.rerank_error is not None:
            raise self.rerank_error
        if self.error is not None:
            raise self.error
        if is_rerank and self.rerank_content is not None:
            return FakeChatResponse(content=self.rerank_content, total_tokens=self.rerank_tokens)
        return FakeChatResponse(content=self.content, total_tokens=self.total_tokens)


@contextmanager
def running_api(materials: FakeMaterials, chat: FakeChat) -> Iterator[TestClient]:
    """把注入好的 KnowledgeService 挂到 app.state（不启网络、不污染真实装配）。"""
    service = KnowledgeService(
        materials_factory=lambda: materials,
        chat_factory=lambda: chat,
    )
    with TestClient(app) as client:
        original = getattr(app.state, "knowledge_service", None)
        app.state.knowledge_service = service
        try:
            yield client
        finally:
            app.state.knowledge_service = original


@pytest.fixture(autouse=True)
def _service_token(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    reset_settings_cache()


def headers(user_id: int = USER) -> dict[str, str]:
    return {"X-Agent-Token": TOKEN, "X-User-Id": str(user_id)}


def ask(client: TestClient, question: Any, *, user_id: int = USER, request_headers=None):
    return client.post(
        PATH,
        json={"user_id": user_id, "question": question},
        headers=request_headers or headers(user_id),
    )


def material(
    task_id: int,
    *,
    title: str = "材料",
    summary: str = "项目进展",
    keypoints: list[dict[str, str]] | None = None,
    todos: list[dict[str, Any]] | None = None,
    snippets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "title": title,
        "summary": summary,
        "keypoints": keypoints or [],
        "todos": todos or [],
        "snippets": snippets or [],
    }


def answer_json(answer: str = "项目预算已确认", sources: list[dict[str, Any]] | None = None) -> str:
    return json.dumps(
        {"answer": answer, "sources": sources if sources is not None else []},
        ensure_ascii=False,
    )


# ---------------------------------------------------------------- 无材料 / 无命中


def test_no_materials_returns_explicit_no_basis_without_llm(tmp_path) -> None:
    materials = FakeMaterials([])
    chat = FakeChat(answer_json())
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算是什么？")

    assert response.status_code == 200
    payload = response.json()
    assert payload["answer"] == NO_MATERIAL_ANSWER
    assert "知识库里没有找到直接依据" in payload["answer"]
    assert payload["sources"] == []
    assert payload["stats"]["materials"] == 0
    assert payload["stats"]["llm_calls"] == 0
    assert payload["stats"]["rerank_calls"] == 0
    assert payload["stats"]["rerank_applied"] is False
    assert chat.calls == []  # 没有材料就不调模型
    assert materials.calls[0]["user_id"] == str(USER)
    assert materials.calls[0]["limit"] == 50


def test_no_hit_returns_explicit_no_basis_without_llm(tmp_path) -> None:
    materials = FakeMaterials([material(951, summary="项目预算与客户反馈")])
    chat = FakeChat(answer_json())
    with running_api(materials, chat) as client:
        response = ask(client, "量子纠缠退相干")

    payload = response.json()
    assert response.status_code == 200
    assert payload["answer"] == NO_BASIS_ANSWER
    assert "知识库里没有找到直接依据" in payload["answer"]
    assert payload["sources"] == []
    assert payload["stats"]["matched"] == 0
    assert payload["stats"]["rerank_calls"] == 0
    assert payload["stats"]["rerank_applied"] is False
    assert chat.calls == []


# ---------------------------------------------------------------- 跨用户


def test_materials_are_fetched_for_the_header_user_only(tmp_path) -> None:
    materials = FakeMaterials([material(951, summary="项目预算")])
    chat = FakeChat(answer_json("只有用户 7 的答案", [{"task_id": 951, "quote": "项目预算"}]))
    with running_api(materials, chat) as client:
        ask(client, "项目预算", user_id=USER)
        ask(client, "项目预算", user_id=OTHER_USER)

    assert [call["user_id"] for call in materials.calls] == [str(USER), str(OTHER_USER)]
    assert [call["user_id"] for call in chat.calls] == [str(USER), str(OTHER_USER)]
    # 缓存按用户隔离：第二个用户仍要重新调模型
    assert len(chat.calls) == 2


def test_body_user_must_match_header(tmp_path) -> None:
    materials = FakeMaterials([])
    chat = FakeChat()
    with running_api(materials, chat) as client:
        response = ask(client, "问题", user_id=OTHER_USER, request_headers=headers(USER))

    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_PARAM"
    assert materials.calls == []
    assert chat.calls == []


# ---------------------------------------------------------------- 白名单 / 不读 transcript


def test_context_contains_only_whitelisted_top5_fields(tmp_path) -> None:
    items = [
        material(
            task_id,
            title=f"项目 {task_id}",
            summary="项目预算与排期",
            keypoints=[{"title": "预算", "detail": "预算已确认"}],
            todos=[{"action": "提交预算", "who": "张三", "when": "周五", "done": False}],
            snippets=[{"text": "项目讨论片段"}, {"text": "第二段"}, {"text": "第三段"}, {"text": "第四段"}],
        )
        for task_id in range(951, 957)  # 6 条 → 只取 top 5
    ]
    items[0]["transcript"] = "绝不能进上下文的全文"
    materials = FakeMaterials(items)
    chat = FakeChat(answer_json("项目预算已确认", [{"task_id": 951, "quote": "项目预算"}]))
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    assert response.status_code == 200
    # 6 条候选 > 5：先发一次 rerank（假客户端只会回作答 JSON，故回退），再作答 top5。
    assert len(chat.calls) == 2
    messages = chat.calls[-1]["messages"]
    assert "knowledge-base answerer" in messages[0]["content"]
    context = json.loads(messages[1]["content"])
    assert context["question"] == "项目预算"
    assert len(context["materials"]) == 5
    for item in context["materials"]:
        assert set(item) == {"task_id", "title", "summary", "keypoints", "todos", "snippets"}
        assert len(item["snippets"]) == 3  # 每材料最多 3 段
        assert all(set(snippet) == {"index", "text"} for snippet in item["snippets"])
    # 全文/多余键一个都不能到模型：整个 user 消息里不出现 transcript 的正文
    assert "绝不能进上下文的全文" not in messages[1]["content"]
    assert "transcript" not in messages[1]["content"]
    assert chat.calls[-1]["task_id"] == context["materials"][0]["task_id"]


# ---------------------------------------------------------------- sources


def test_sources_are_deduplicated_and_restricted_to_hits(tmp_path) -> None:
    materials = FakeMaterials(
        [material(951, summary="项目预算"), material(952, summary="项目排期")]
    )
    chat = FakeChat(
        answer_json(
            "预算与排期都已确认",
            [
                {"task_id": 951, "quote": "项目预算"},
                {"task_id": 951, "quote": "重复的同一材料"},
                {"task_id": 999, "quote": "不存在的材料"},
                {"task_id": 952, "quote": "项目排期"},
            ],
        )
    )
    with running_api(materials, chat) as client:
        response = ask(client, "项目")

    payload = response.json()
    assert response.status_code == 200
    assert payload["sources"] == [
        {"task_id": 951, "quote": "项目预算"},
        {"task_id": 952, "quote": "项目排期"},
    ]
    assert payload["stats"]["cited"] == 2
    for source in payload["sources"]:
        assert set(source) == {"task_id", "quote"}


# ---------------------------------------------------------------- 缓存/幂等


def test_same_question_is_cached_and_skips_the_second_model_call(tmp_path) -> None:
    materials = FakeMaterials([material(951, summary="项目预算")])
    chat = FakeChat(answer_json("已确认", [{"task_id": 951, "quote": "项目预算"}]))
    with running_api(materials, chat) as client:
        first = ask(client, "项目预算怎么样")
        second = ask(client, "项目预算怎么样")

    assert first.status_code == second.status_code == 200
    assert len(chat.calls) == 1
    assert first.json()["stats"]["cached"] is False
    assert second.json()["stats"]["cached"] is True
    assert second.json()["answer"] == first.json()["answer"]
    assert second.json()["sources"] == first.json()["sources"]


# ---------------------------------------------------------------- P3b2 rerank


def rerank_json(ids: list[int]) -> str:
    return json.dumps({"task_ids": ids}, ensure_ascii=False)


def matching_materials(count: int, *, summary: str = "项目预算与排期") -> list[dict[str, Any]]:
    """同分材料：BM25 同分时按 task_id 升序（951 起），便于断言候选顺序。"""
    return [
        material(task_id, title=f"项目 {task_id}", summary=summary)
        for task_id in range(951, 951 + count)
    ]


def selected_ids(chat: FakeChat) -> list[int]:
    context = json.loads(chat.calls[-1]["messages"][1]["content"])
    return [int(item["task_id"]) for item in context["materials"]]


def test_rerank_reorders_candidates_and_reports_stats(tmp_path) -> None:
    items = matching_materials(8)
    items[0]["transcript"] = "绝不能进 rerank 的全文"
    materials = FakeMaterials(items)
    chat = FakeChat(
        answer_json(
            "已确认",
            [{"task_id": 958, "quote": "项目预算"}, {"task_id": 955, "quote": "未入选的候选"}],
        ),
        rerank_content=rerank_json([958, 952, 951, 953, 954]),
    )
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    payload = response.json()
    assert response.status_code == 200
    assert payload["stats"]["rerank_calls"] == 1
    assert payload["stats"]["rerank_applied"] is True
    assert payload["stats"]["llm_calls"] == 2
    assert payload["stats"]["total_tokens"] == 123 + 50
    assert selected_ids(chat) == [958, 952, 951, 953, 954]
    # sources 仍只认最终 top5：955 是候选但没入选 → 丢弃
    assert payload["sources"] == [{"task_id": 958, "quote": "项目预算"}]

    rerank_messages = chat.calls[0]["messages"]
    assert RERANK_TEMPLATE_MARKER in rerank_messages[0]["content"]
    rerank_payload = json.loads(rerank_messages[1]["content"])
    assert rerank_payload["question"] == "项目预算"
    assert [item["task_id"] for item in rerank_payload["candidates"]] == list(range(951, 959))
    # rerank 只看结构化摘要，不读 transcript
    assert "绝不能进 rerank 的全文" not in rerank_messages[1]["content"]
    assert "transcript" not in rerank_messages[1]["content"]


def test_rerank_filters_illegal_and_duplicate_ids(tmp_path) -> None:
    materials = FakeMaterials(matching_materials(8))
    chat = FakeChat(
        answer_json("已确认", [{"task_id": 957, "quote": "项目预算"}]),
        rerank_content=rerank_json([999, 957, 957, 952]),
    )
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    payload = response.json()
    assert response.status_code == 200
    assert payload["stats"]["rerank_applied"] is True
    # 999 不是候选、957 重复：过滤后 957,952，再按 BM25 顺序补到 5 条
    assert selected_ids(chat) == [957, 952, 951, 953, 954]
    assert payload["sources"] == [{"task_id": 957, "quote": "项目预算"}]


def test_rerank_pads_short_ranking_with_bm25_order(tmp_path) -> None:
    materials = FakeMaterials(matching_materials(8))
    chat = FakeChat(
        answer_json("已确认", [{"task_id": 958, "quote": "项目预算"}]),
        rerank_content=rerank_json([958, 952]),
    )
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    payload = response.json()
    assert response.status_code == 200
    assert payload["stats"]["rerank_applied"] is True
    assert selected_ids(chat) == [958, 952, 951, 953, 954]


def test_rerank_invalid_output_falls_back_to_bm25(tmp_path) -> None:
    materials = FakeMaterials(matching_materials(8))
    chat = FakeChat(answer_json("已确认", [{"task_id": 951, "quote": "项目预算"}]), rerank_content="这不是 JSON")
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    payload = response.json()
    assert response.status_code == 200
    assert payload["stats"]["rerank_calls"] == 1
    assert payload["stats"]["rerank_applied"] is False
    assert payload["stats"]["llm_calls"] == 2
    assert selected_ids(chat) == [951, 952, 953, 954, 955]


def test_rerank_timeout_falls_back_to_bm25(tmp_path) -> None:
    materials = FakeMaterials(matching_materials(8))
    chat = FakeChat(
        answer_json("已确认", [{"task_id": 951, "quote": "项目预算"}]),
        rerank_error=ATimeoutError("rerank slow"),
    )
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    payload = response.json()
    assert response.status_code == 200
    assert payload["stats"]["rerank_calls"] == 1
    assert payload["stats"]["rerank_applied"] is False
    assert selected_ids(chat) == [951, 952, 953, 954, 955]


def test_rerank_skipped_when_candidates_at_most_top_k(tmp_path) -> None:
    materials = FakeMaterials(matching_materials(3))
    chat = FakeChat(answer_json("已确认", [{"task_id": 951, "quote": "项目预算"}]))
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    payload = response.json()
    assert response.status_code == 200
    assert len(chat.calls) == 1  # 只有作答调用，没有 rerank
    assert payload["stats"]["rerank_calls"] == 0
    assert payload["stats"]["rerank_applied"] is False
    assert payload["stats"]["llm_calls"] == 1
    assert selected_ids(chat) == [951, 952, 953]


def test_cache_hit_does_not_add_rerank_calls(tmp_path) -> None:
    materials = FakeMaterials(matching_materials(8))
    chat = FakeChat(
        answer_json("已确认", [{"task_id": 958, "quote": "项目预算"}]),
        rerank_content=rerank_json([958, 952, 951, 953, 954]),
    )
    with running_api(materials, chat) as client:
        first = ask(client, "项目预算")
        second = ask(client, "项目预算")

    assert first.status_code == second.status_code == 200
    assert len(chat.calls) == 2  # 首次 rerank + 作答；第二次命中缓存
    assert first.json()["stats"]["rerank_calls"] == 1
    assert first.json()["stats"]["rerank_applied"] is True
    assert second.json()["stats"]["cached"] is True
    assert second.json()["stats"]["rerank_calls"] == 1
    assert second.json()["stats"]["rerank_applied"] is True


def test_rerank_digest_is_bounded(tmp_path) -> None:
    items = matching_materials(6)
    items[0]["title"] = "长标题" * 100
    items[0]["summary"] = "项目预算" * 500
    items[0]["keypoints"] = [
        {"title": "要点" * 100, "detail": "细节" * 100} for _ in range(5)
    ]
    materials = FakeMaterials(items)
    chat = FakeChat(
        answer_json("已确认", [{"task_id": 951, "quote": "项目预算"}]),
        rerank_content=rerank_json([951, 952, 953, 954, 955]),
    )
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    assert response.status_code == 200
    rerank_payload = json.loads(chat.calls[0]["messages"][1]["content"])
    digests = [item["digest"] for item in rerank_payload["candidates"]]
    assert len(digests) == 6
    assert all(0 < len(digest) <= 300 for digest in digests)


def test_parse_rerank_ids_contract() -> None:
    assert parse_rerank_ids("```json\n[958, 951, 999, 958]\n```", {951, 958}) == [958, 951]
    assert parse_rerank_ids(json.dumps({"task_ids": [1, 2, 3, 4, 5, 6]}), set(range(1, 7))) == [
        1,
        2,
        3,
        4,
        5,
    ]
    with pytest.raises(RerankError):
        parse_rerank_ids('{"task_ids": [999]}', {951})
    with pytest.raises(RerankError):
        parse_rerank_ids('{"ids": []}', {951})
    with pytest.raises(RerankError):
        parse_rerank_ids("这不是 JSON", {951})


# ---------------------------------------------------------------- 错误码 / 鉴权


@pytest.mark.parametrize("question", ["", "   ", None, "x" * 501])
def test_invalid_question_is_400(tmp_path, question) -> None:
    materials = FakeMaterials([])
    chat = FakeChat()
    with running_api(materials, chat) as client:
        response = ask(client, question)

    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_PARAM"
    assert materials.calls == []


def test_service_token_and_user_header_are_required(tmp_path) -> None:
    materials = FakeMaterials([])
    chat = FakeChat()
    with running_api(materials, chat) as client:
        missing = client.post(PATH, json={"user_id": USER, "question": "q"})
        wrong = client.post(
            PATH,
            json={"user_id": USER, "question": "q"},
            headers={"X-Agent-Token": "wrong", "X-User-Id": str(USER)},
        )
        no_user = client.post(
            PATH,
            json={"user_id": USER, "question": "q"},
            headers={"X-Agent-Token": TOKEN},
        )

    assert (missing.status_code, missing.json()["code"]) == (401, "AGENT_TOKEN_REQUIRED")
    assert (wrong.status_code, wrong.json()["code"]) == (403, "AGENT_FORBIDDEN")
    assert (no_user.status_code, no_user.json()["code"]) == (400, "INVALID_PARAM")
    for response in (missing, wrong, no_user):
        assert TOKEN not in response.text


def test_missing_service_token_disables_endpoint(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("AGENT_INTERNAL_TOKEN", raising=False)
    reset_settings_cache()
    materials = FakeMaterials([])
    chat = FakeChat()
    with running_api(materials, chat) as client:
        response = ask(client, "问题")

    assert response.status_code == 503
    assert response.json()["code"] == "AGENT_INTERNAL_DISABLED"


def test_auth_failure_on_materials_maps_to_503(tmp_path) -> None:
    materials = FakeMaterials(error=AAuthError("rejected"))
    chat = FakeChat()
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    assert response.status_code == 503
    assert response.json()["code"] == "AGENT_UNAVAILABLE"
    assert chat.calls == []


def test_materials_timeout_maps_to_504(tmp_path) -> None:
    materials = FakeMaterials(error=ATimeoutError("timeout"))
    chat = FakeChat()
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    assert response.status_code == 504
    assert response.json()["code"] == "AGENT_TIMEOUT"


def test_chat_quota_maps_to_429(tmp_path) -> None:
    materials = FakeMaterials([material(951, summary="项目预算")])
    chat = FakeChat(error=AQuotaError("quota"))
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    assert response.status_code == 429
    assert response.json()["code"] == "AGENT_QUOTA_EXCEEDED"


def test_chat_model_unavailable_maps_to_503(tmp_path) -> None:
    materials = FakeMaterials([material(951, summary="项目预算")])
    chat = FakeChat(error=AModelUnavailableError("no model"))
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    assert response.status_code == 503
    assert response.json()["code"] == "MODEL_UNAVAILABLE"


def test_invalid_model_output_maps_to_502(tmp_path) -> None:
    materials = FakeMaterials([material(951, summary="项目预算")])
    chat = FakeChat("这不是 JSON")
    with running_api(materials, chat) as client:
        response = ask(client, "项目预算")

    assert response.status_code == 502
    assert response.json()["code"] == "AGENT_BAD_RESPONSE"


# ---------------------------------------------------------------- A 客户端：recent + 白名单


def test_recent_client_calls_new_endpoint_and_drops_transcript() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["params"] = dict(request.url.params)
        captured["user"] = request.headers.get("X-User-Id")
        captured["token"] = request.headers.get("X-Agent-Token")
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "task_id": 951,
                        "title": "周会",
                        "summary": "项目预算",
                        "keypoints": [{"title": "预算", "detail": "已确认"}],
                        "todos": [{"action": "提交", "done": False}],
                        "snippets": [{"text": "片段", "start": 0, "end": 3}],
                        "transcript": "SECRET FULL TEXT",
                        "scene": "meeting",
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(base_url="http://a.test", transport=transport) as http_client:
        client = MaterialsClient("http://a.test", TOKEN, http_client=http_client)
        items = client.get_recent(user_id=USER, limit=50, q="项目")

    assert captured["path"] == "/api/v1/internal/agent/materials/recent"
    assert captured["params"] == {"limit": "50", "q": "项目"}
    assert captured["user"] == str(USER)
    assert captured["token"] == TOKEN
    assert items == [
        {
            "task_id": 951,
            "title": "周会",
            "summary": "项目预算",
            "keypoints": [{"title": "预算", "detail": "已确认"}],
            "todos": [{"action": "提交", "owner": "", "deadline": "", "done": False}],
            "snippets": [{"text": "片段"}],
            # D-404：材料时间进白名单（缺省为空串，不编时间）
            "created_at": "",
            "updated_at": "",
        }
    ]
    assert "transcript" not in json.dumps(items, ensure_ascii=False)


# ---------------------------------------------------------------- 红线：不写回


def test_knowledge_path_never_writes_candidates_or_todos() -> None:
    files = [
        REPO_ROOT / "app" / "api" / "knowledge.py",
        REPO_ROOT / "app" / "knowledge" / "__init__.py",
        REPO_ROOT / "app" / "knowledge" / "answer.py",
        REPO_ROOT / "app" / "knowledge" / "context.py",
        REPO_ROOT / "app" / "knowledge" / "hybrid.py",
        REPO_ROOT / "app" / "knowledge" / "local_embed.py",
        REPO_ROOT / "app" / "knowledge" / "prompts.py",
        REPO_ROOT / "app" / "knowledge" / "rerank.py",
        REPO_ROOT / "app" / "knowledge" / "service.py",
        REPO_ROOT / "app" / "retrieval" / "materials.py",
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "/internal/agent/candidates" not in text, path
        assert "/internal/agent/todos" not in text, path
