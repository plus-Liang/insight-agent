"""工具单测：字段白名单、问答工具的来源契约、usage 汇总。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.a_client import AInternalClient, ATimeoutError, ChatResult
from app.orchestrator.store import Store
from app.schema import SchemaError
from app.tools.answer import AnswerQuestionSchemaError, AnswerQuestionTool
from app.tools.material import GetMaterialTool
from app.tools.usage import ReportUsageTool

TOKEN = "tool-unit-test-token-0123456789"


def _client(handler) -> AInternalClient:
    http = httpx.Client(base_url="http://a.internal", transport=httpx.MockTransport(handler))
    return AInternalClient(token=TOKEN, http_client=http)


def test_get_material_tool_whitelists_fields_and_never_returns_transcript() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/result"):
            return httpx.Response(
                200,
                json={
                    "task_id": 9,
                    "scene": "meeting",
                    "summary": "s",
                    "keypoints": [{"title": "t", "detail": "d", "transcript": "LEAK"}],
                    "todos": [{"action": "a", "done": False}],
                    "snippets": ["s1", "s2", "s3", "s4"],
                    "transcript": "LEAK transcript",
                    "raw_text": "LEAK raw",
                },
            )
        return httpx.Response(
            200,
            json={
                "task_id": 9,
                "status": "DONE",
                "scene": "meeting",
                "scene_confidence": 0.9,
                "transcript": "LEAK transcript",
                "unknown": "LEAK unknown",
            },
        )

    client = _client(handler)
    try:
        material = GetMaterialTool(client).run("9", "2")
    finally:
        client.close()

    assert set(material) == {"task", "result"}
    assert material["task"]["task_id"] == "9"
    assert material["task"]["status"] == "DONE"
    assert material["task"]["scene_confidence"] == 0.9
    assert len(material["result"]["snippets"]) == 3  # 第 4 段被丢弃
    serialized = json.dumps(material, ensure_ascii=False)
    assert "transcript" not in serialized
    assert "raw_text" not in serialized
    assert "LEAK" not in serialized
    assert "unknown" not in material["task"]


def test_get_material_tool_propagates_timeout_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client = _client(handler)
    try:
        with pytest.raises(ATimeoutError) as excinfo:
            GetMaterialTool(client).run("9", "2")
    finally:
        client.close()
    assert excinfo.value.code == "TIMEOUT"


def test_get_material_tool_maps_a_owner_deadline_todos_to_who_when() -> None:
    """A 的 internal todos 是 {action, owner, deadline, done}；B 输出 who/when。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/result"):
            return httpx.Response(
                200,
                json={
                    "task_id": 927,
                    "scene": "meeting",
                    "todos": [
                        {"action": "补发上周纪要", "owner": "李四", "deadline": "周一", "done": False},
                        {"action": "确认预算", "owner": None, "deadline": None, "done": True},
                    ],
                },
            )
        return httpx.Response(200, json={"task_id": 927, "scene": "meeting"})

    client = _client(handler)
    try:
        material = GetMaterialTool(client).run("927", "2")
    finally:
        client.close()

    assert material["result"]["todos"] == [
        {"action": "补发上周纪要", "who": "李四", "when": "周一", "done": False},
        {"action": "确认预算", "who": None, "when": None, "done": True},
    ]
    assert "owner" not in json.dumps(material, ensure_ascii=False)
    assert "deadline" not in json.dumps(material, ensure_ascii=False)


# ---------------------------------------------------------------- answer_question


def _materials() -> list[dict]:
    return [
        {
            "task": {"task_id": "951", "user_id": "2", "status": "DONE"},
            "result": {"summary": "预算周五前出初稿", "todos": [], "snippets": []},
        },
        {
            "task": {"task_id": "952", "user_id": "2", "status": "DONE"},
            "result": {"summary": "客户反馈待整理", "todos": [], "snippets": []},
        },
    ]


class _AnswerClient:
    def __init__(self, content: str, *, tokens: int = 12) -> None:
        self.content = content
        self.tokens = tokens
        self.requests: list[dict] = []

    def chat(self, **kwargs) -> ChatResult:
        self.requests.append(kwargs)
        return ChatResult(content=self.content, model="fake", usage={"total_tokens": self.tokens})


def test_answer_question_tool_keeps_sources_and_drops_other_fields() -> None:
    client = _AnswerClient(
        json.dumps(
            {
                "summary": "两份材料都在推进同一件事。",
                "notes": ["仅依据摘要"],
                # D-405：quote 必须逐字出自材料，这里用摘要原文
                "sources": [{"task_id": 951, "turn": 1, "quote": "预算周五前出初稿"}],
                "action_items": [{"what": "旧字段一律丢弃"}],
                "debug": "dropped",
            },
            ensure_ascii=False,
        )
    )
    result = AnswerQuestionTool(client).run(
        _materials(), "两条材料的共同点？", user_id="2", anchor_task_id="951"
    )

    assert set(result.artifact) == {"summary", "notes", "sources"}
    assert result.artifact["sources"] == [
        {"task_id": 951, "turn": 1, "quote": "预算周五前出初稿"},
        {"task_id": 952, "turn": None, "quote": None},  # 未引用的材料补一条「无段号」
    ]
    assert result.tokens == 12 and result.llm_calls == 1
    assert "action_items" not in json.dumps(result.artifact, ensure_ascii=False)
    sent = json.loads(client.requests[0]["messages"][1]["content"])
    assert sent["question"] == "两条材料的共同点？"
    assert [item["task_id"] for item in sent["materials"]] == ["951", "952"]


def test_answer_question_tool_raises_schema_error_that_keeps_usage() -> None:
    with pytest.raises(AnswerQuestionSchemaError) as excinfo:
        AnswerQuestionTool(_AnswerClient("not json", tokens=7)).run(
            _materials(), "问题", user_id="2", anchor_task_id="951"
        )

    assert excinfo.value.tokens == 7
    assert excinfo.value.llm_calls == 1
    assert "not json" not in str(excinfo.value)


def test_answer_question_tool_rejects_missing_materials_or_question() -> None:
    client = _AnswerClient("{}")
    with pytest.raises(SchemaError):
        AnswerQuestionTool(client).run([], "问题", user_id="2", anchor_task_id="951")
    with pytest.raises(SchemaError):
        AnswerQuestionTool(client).run(_materials(), "   ", user_id="2", anchor_task_id="951")


# ---------------------------------------------------------------- report_usage


def test_report_usage_tool_aggregates_steps_and_meta(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    session, _ = store.create_session("s1", "2", "951|qabc", "ask")
    assert session["id"] == "s1"
    store.set_meta("s1", "llm_calls", "1")
    store.set_meta("s1", "total_tokens", "321")
    store.add_step("s1", 1, "load_materials", "succeeded", 5, 0)
    store.add_step("s1", 2, "answer_question", "succeeded", 20, 321)

    before = store.list_meta("s1")
    report = ReportUsageTool(store).run("s1")
    after = store.list_meta("s1")

    assert (report.steps, report.llm_calls, report.total_tokens) == (2, 1, 321)
    assert report.by_tool["answer_question"] == 321
    assert report.to_dict()["session_id"] == "s1"
    assert before == after  # 只读：不写任何 run_meta

    override = ReportUsageTool(store).run("s1", llm_calls=3, total_tokens=99)
    assert (override.llm_calls, override.total_tokens) == (3, 99)
