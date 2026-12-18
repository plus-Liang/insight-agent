"""P5-C5 工具单测：字段白名单、跨材料未完成待办、schema/零编造、usage 汇总。"""

from __future__ import annotations

import json

import httpx
import pytest
from fakes import TwoTaskFakeA

from app.a_client import AInternalClient, ATimeoutError, ChatResult
from app.orchestrator.store import Store
from app.tools.actions import ExtractActionsSchemaError, ExtractActionsTool
from app.tools.errors import ToolInputError
from app.tools.material import GetMaterialTool
from app.tools.siblings import ListSiblingsTool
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


def test_list_siblings_tool_keeps_only_unfinished_todos_with_source_task_id() -> None:
    siblings = [
        {
            "task_id": index,
            "scene": "meeting",
            "summary": f"summary-{index}",
            "todos": [
                {"action": f"action-{index}", "who": f"who-{index}", "when": "周一", "done": False},
                {"action": f"done-{index}", "who": None, "when": None, "done": True},
            ],
            "transcript": "LEAK transcript",
        }
        for index in range(1, 7)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=siblings)

    client = _client(handler)
    try:
        result = ListSiblingsTool(client).run("9", "2", limit=99)
    finally:
        client.close()

    assert [item["task_id"] for item in result] == ["1", "2", "3", "4", "5"]
    for index, item in enumerate(result, start=1):
        assert item["summary"] == f"summary-{index}"
        assert item["todos"] == [
            {
                "action": f"action-{index}",
                "who": f"who-{index}",
                "when": "周一",
                "done": False,
                "source_task_id": str(index),
            }
        ]
    assert "transcript" not in json.dumps(result, ensure_ascii=False)
    assert "LEAK" not in json.dumps(result, ensure_ascii=False)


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


def test_list_siblings_tool_maps_a_owner_deadline_and_fills_source_task_id() -> None:
    """跨材料：A 形状未完成项 → who/when 不丢；已完成仍过滤；补 sibling task id。"""
    siblings = [
        {
            "task_id": 927,
            "scene": "meeting",
            "summary": "第一次周会",
            "todos": [
                {"action": "补发上周纪要", "owner": "李四", "deadline": "周一", "done": False},
                {"action": "确认预算", "owner": None, "deadline": None, "done": False},
                {"action": "已完成的历史事项", "owner": "王五", "deadline": "昨天", "done": True},
            ],
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=siblings)

    client = _client(handler)
    try:
        result = ListSiblingsTool(client).run("928", "2")
    finally:
        client.close()

    assert [item["task_id"] for item in result] == ["927"]
    assert result[0]["todos"] == [
        {
            "action": "补发上周纪要",
            "who": "李四",
            "when": "周一",
            "done": False,
            "source_task_id": "927",
        },
        {
            "action": "确认预算",
            "who": None,
            "when": None,
            "done": False,
            "source_task_id": "927",
        },
    ]
    assert "已完成的历史事项" not in json.dumps(result, ensure_ascii=False)


def test_list_siblings_tool_filters_cross_scene_when_scene_given() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"task_id": 1, "scene": "meeting", "summary": "m", "todos": []},
                {"task_id": 2, "scene": "lecture", "summary": "l", "todos": []},
            ],
        )

    client = _client(handler)
    try:
        result = ListSiblingsTool(client).run("9", "2", scene="meeting")
    finally:
        client.close()
    assert [item["task_id"] for item in result] == ["1"]


def test_extract_actions_tool_reuses_current_todo_and_appends_one_related() -> None:
    """P6 起确定性复用：当前 todo 原样输出，跨材料最多追加 1 条（source=1）。"""
    fake = TwoTaskFakeA()
    material = GetMaterialTool(fake).run("2", "2")
    siblings = ListSiblingsTool(fake).run("2", "2")
    result = ExtractActionsTool(fake).run(material, siblings, "weekly", user_id="2")

    assert result.llm_calls == 1
    assert result.tokens == 80
    items = result.artifact["action_items"]
    assert [item["what"] for item in items] == ["准备周报", "补发上周纪要"]
    # 当前材料的 todo：source=2，who/when 原样，confidence=1.0
    assert (items[0]["who"], items[0]["when"], items[0]["source_task_id"]) == ("张三", "周五", "2")
    assert items[0]["source_turn"] is None and items[0]["confidence"] == 1.0
    # 跨材料只追加 1 条（未完成里的第一条），who/when/source 原样
    carried = [item for item in items if item["source_task_id"] == "1"]
    assert {item["what"] for item in carried} == {"补发上周纪要"}
    assert (carried[0]["who"], carried[0]["when"], carried[0]["source_turn"]) == ("李四", "周一", None)
    assert all(item["what"] != "已完成的历史事项" for item in items)
    assert result.context["related"][0]["todos"][0]["source_task_id"] == "1"
    sent = fake.chat_requests[0]["messages"][1]["content"]
    assert "CROSS_TRANSCRIPT_MARKER" not in sent
    assert "已完成的历史事项" not in sent


def test_extract_actions_tool_drops_unsourced_item_and_counts_usage() -> None:
    class UnsourcedClient:
        def chat(self, **kwargs) -> ChatResult:
            return ChatResult(
                content=json.dumps(
                    {
                        "summary": "s",
                        "action_items": [
                            {
                                "id": "bad",
                                "what": "fabricated",
                                "who": None,
                                "when": None,
                                "source_turn": None,
                                "source_task_id": None,
                            },
                            {
                                "id": "ok",
                                "what": "do it",
                                "who": None,
                                "when": None,
                                "source_turn": 1,
                                "source_task_id": None,
                            },
                        ],
                        "notes": [],
                    }
                ),
                model="fake",
                usage={"total_tokens": 12},
            )

    material = {"task": {"task_id": "1", "user_id": "2"}, "result": {"summary": "s", "todos": []}}
    result = ExtractActionsTool(UnsourcedClient()).run(material, [], "action_items")

    assert result.dropped == 1
    assert [item["id"] for item in result.artifact["action_items"]] == ["ok"]
    assert result.tokens == 12


def test_extract_actions_tool_raises_schema_error_that_keeps_usage() -> None:
    class BadJsonClient:
        def chat(self, **kwargs) -> ChatResult:
            return ChatResult(content="not json", model="fake", usage={"total_tokens": 7})

    material = {"task": {"task_id": "1", "user_id": "2"}, "result": {"summary": "s", "todos": []}}
    with pytest.raises(ExtractActionsSchemaError) as excinfo:
        ExtractActionsTool(BadJsonClient()).run(material, [], "action_items")

    assert excinfo.value.tokens == 7
    assert excinfo.value.llm_calls == 1
    assert "not json" not in str(excinfo.value)


def test_extract_actions_tool_rejects_unknown_goal() -> None:
    material = {"task": {"task_id": "1", "user_id": "2"}, "result": {}}
    with pytest.raises(ToolInputError):
        ExtractActionsTool(TwoTaskFakeA()).run(material, [], "unknown")


def test_report_usage_tool_aggregates_steps_and_meta(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    session, _ = store.create_session("s1", "2", "9", "action_items")
    assert session["id"] == "s1"
    store.set_meta("s1", "llm_calls", "1")
    store.set_meta("s1", "total_tokens", "321")
    store.add_step("s1", 1, "get_material", "succeeded", 5, 0)
    store.add_step("s1", 2, "list_siblings", "succeeded", 6, 0)
    store.add_step("s1", 3, "extract_actions", "succeeded", 20, 321)

    before = store.list_meta("s1")
    report = ReportUsageTool(store).run("s1")
    after = store.list_meta("s1")

    assert (report.steps, report.llm_calls, report.total_tokens) == (3, 1, 321)
    assert report.by_tool["extract_actions"] == 321
    assert report.to_dict()["session_id"] == "s1"
    assert before == after  # 只读：不写任何 run_meta

    override = ReportUsageTool(store).run("s1", llm_calls=3, total_tokens=99)
    assert (override.llm_calls, override.total_tokens) == (3, 99)

def test_extract_actions_tool_drops_items_sourced_from_other_materials() -> None:
    """D-393：读原文时模型会把 related 的待办写成自己的产物，单材料口径要丢掉。"""

    class SiblingSourcedClient:
        def chat(self, **kwargs) -> ChatResult:
            return ChatResult(
                content=json.dumps(
                    {
                        "summary": "s",
                        "action_items": [
                            {"id": "own", "what": "出支付重试设计稿", "who": None, "when": None,
                             "source_turn": 1, "source_task_id": "927"},
                            {"id": "sib", "what": "安排两人写联调报告", "who": "李四", "when": "周五晚前",
                             "source_turn": None, "source_task_id": "928"},
                        ],
                        "notes": [],
                    }
                ),
                model="fake",
                usage={"total_tokens": 12},
            )

    material = {
        "task": {"task_id": "927", "user_id": "2", "status": "DONE"},
        "result": {"summary": "s", "todos": [], "snippets": [{"text": "原文"}], "keypoints": []},
        "_slices": [{"line": 1, "speaker": "张三", "text": "出支付重试设计稿"}],
    }
    result = ExtractActionsTool(SiblingSourcedClient()).run(material, [], "action_items")

    assert [item["what"] for item in result.artifact["action_items"]] == ["出支付重试设计稿"]


def test_extract_actions_tool_keeps_other_material_items_for_weekly() -> None:
    """同样的产物换成 weekly：跨材料承接属于正常输出，不能丢。"""

    class SiblingSourcedClient:
        def chat(self, **kwargs) -> ChatResult:
            return ChatResult(
                content=json.dumps(
                    {
                        "summary": "s",
                        "action_items": [
                            {"id": "own", "what": "出支付重试设计稿", "who": None, "when": None,
                             "source_turn": 1, "source_task_id": "927"},
                            {"id": "sib", "what": "安排两人写联调报告", "who": "李四", "when": "周五晚前",
                             "source_turn": None, "source_task_id": "928"},
                        ],
                        "notes": [],
                    }
                ),
                model="fake",
                usage={"total_tokens": 12},
            )

    material = {
        "task": {"task_id": "927", "user_id": "2", "status": "DONE"},
        "result": {"summary": "s", "todos": [], "snippets": [{"text": "原文"}], "keypoints": []},
        "_slices": [{"line": 1, "speaker": "张三", "text": "出支付重试设计稿"}],
    }
    result = ExtractActionsTool(SiblingSourcedClient()).run(material, [], "weekly")

    assert [item["what"] for item in result.artifact["action_items"]] == [
        "出支付重试设计稿",
        "安排两人写联调报告",
    ]
