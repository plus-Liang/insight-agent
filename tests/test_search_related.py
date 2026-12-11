"""P6-C2 跨材料检索：BM25 排序/排除当前 task/上限/字段映射/回退/开关。"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from fakes import FakeMaterialsClient, TwoTaskFakeA, first_task_material, second_task_material

from app.a_client import AClientError
from app.orchestrator.runner import Orchestrator
from app.orchestrator.store import Store
from app.retrieval.materials import MaterialsClient
from app.tools.retrieval import MATERIALS_FETCH_LIMIT, SearchRelatedTool

SUMMARY = "周会 准备周报 预算 复盘"


def _material(task_id: str = "99", summary: str = SUMMARY) -> dict:
    return {
        "task": {"task_id": task_id, "scene": "meeting"},
        "result": {
            "summary": summary,
            "keypoints": [],
            "todos": [],
            "snippets": [],
        },
    }


def _item(
    task_id: int,
    summary: str = SUMMARY,
    *,
    scene: str = "meeting",
    todos: list[dict] | None = None,
) -> dict:
    return {
        "task_id": task_id,
        "scene": scene,
        "summary": summary,
        "keypoints": [],
        "snippets": [],
        "todos": list(todos or []),
    }


# ---------------- unit: SearchRelatedTool ----------------


def test_ranks_similar_materials_and_excludes_current_task() -> None:
    client = FakeMaterialsClient(
        [
            _item(1),
            _item(2),  # 当前 task：相似度最高但必须被排除
            _item(4),
            _item(3, "周末 菜谱 红烧肉 清蒸鱼"),
            _item(5, scene="lecture"),  # 跨 scene 脏数据
        ]
    )
    tool = SearchRelatedTool(client)

    related = tool.run(_material(task_id="2"), "2", "meeting")

    assert [item["task_id"] for item in related] == ["1", "4"]
    assert all(item["scene"] == "meeting" for item in related)
    assert client.calls == [
        {"scene": "meeting", "user_id": "2", "limit": MATERIALS_FETCH_LIMIT}
    ]


def test_limit_caps_at_five_after_sorting() -> None:
    client = FakeMaterialsClient([_item(task_id) for task_id in range(1, 9)])

    related = SearchRelatedTool(client).run(_material(), "2", "meeting", limit=99)

    assert [item["task_id"] for item in related] == ["1", "2", "3", "4", "5"]


def test_owner_deadline_map_to_who_when_and_completed_todos_are_dropped() -> None:
    client = FakeMaterialsClient(
        [
            _item(
                1,
                todos=[
                    {"action": "补发上周纪要", "owner": "李四", "deadline": "周一", "done": False},
                    {"action": "已完成的事项", "owner": "王五", "deadline": "昨天", "done": True},
                ],
            )
        ]
    )

    related = SearchRelatedTool(client).run(_material(), "2", "meeting")

    assert related[0]["todos"] == [
        {
            "action": "补发上周纪要",
            "who": "李四",
            "when": "周一",
            "done": False,
            "source_task_id": "1",
        }
    ]
    assert "已完成的事项" not in json.dumps(related, ensure_ascii=False)


def test_duplicate_task_id_keeps_last_material() -> None:
    client = FakeMaterialsClient(
        [
            _item(1, "苹果 香蕉"),
            _item(1, "火车 飞机"),
        ]
    )

    related = SearchRelatedTool(client).run(_material(summary="火车"), "2", "meeting")

    assert len(related) == 1
    assert related[0]["task_id"] == "1"
    assert related[0]["summary"] == "火车 飞机"


def test_real_materials_client_payload_flows_through_search_related() -> None:
    """A materials 的真实响应形状（owner/deadline、dict snippets）能直接进检索工具。"""
    a_item = {
        "task_id": 1,
        "scene": "meeting",
        "summary": SUMMARY,
        "keypoints": [{"title": "周报", "detail": "周五"}],
        "snippets": [{"text": "片段", "start": 0, "end": 2}],
        "todos": [{"action": "补发上周纪要", "owner": "李四", "deadline": "周一", "done": False}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [a_item]})

    http = httpx.Client(base_url="http://a.internal", transport=httpx.MockTransport(handler))
    client = MaterialsClient(token="unit-test-token", http_client=http)
    try:
        related = SearchRelatedTool(client).run(_material(), "2", "meeting")
    finally:
        client.close()

    assert related[0]["task_id"] == "1"
    assert related[0]["todos"] == [
        {
            "action": "补发上周纪要",
            "who": "李四",
            "when": "周一",
            "done": False,
            "source_task_id": "1",
        }
    ]


def test_no_scene_or_empty_query_returns_empty_without_calling_a() -> None:
    client = FakeMaterialsClient([_item(1)])
    tool = SearchRelatedTool(client)

    assert tool.run(_material(), "2", "") == []
    assert tool.run(_material(summary=""), "2", "meeting") == []
    assert client.calls == []


def test_client_error_propagates_for_runner_fallback() -> None:
    tool = SearchRelatedTool(FakeMaterialsClient(error=AClientError("materials down")))

    with pytest.raises(AClientError):
        tool.run(_material(), "2", "meeting")


def test_logs_only_counts_and_never_material_text(caplog: pytest.LogCaptureFixture) -> None:
    marker = "SECRET_SUMMARY_MARKER_77aa"
    client = FakeMaterialsClient([_item(1, summary=f"{marker} {SUMMARY}")])

    with caplog.at_level(logging.INFO, logger="agent.tools.retrieval"):
        related = SearchRelatedTool(client).run(
            _material(summary=f"{marker} {SUMMARY}"), "2", "meeting"
        )

    assert related
    assert "related_search_done" in caplog.text
    assert marker not in caplog.text


# ---------------- integration: orchestrator fallback matrix ----------------


@pytest.fixture()
def store(tmp_path) -> Store:
    return Store(tmp_path / "agent.db")


def test_runner_uses_retrieval_and_skips_list_siblings(store: Store) -> None:
    fake = TwoTaskFakeA()
    materials = FakeMaterialsClient([second_task_material(), first_task_material()])
    result = Orchestrator(
        store, fake, materials_client=materials, retrieval_enabled=True
    ).run(user_id="2", task_id="2", goal="action_items")

    assert result.status == "succeeded"
    assert fake.sibling_calls == 0
    assert materials.calls == [
        {"scene": "meeting", "user_id": "2", "limit": MATERIALS_FETCH_LIMIT}
    ]
    assert [step["tool"] for step in result.steps] == [
        "get_material",
        "search_related",
        "extract_actions",
        "report_usage",
    ]
    context = json.loads(fake.chat_requests[0]["messages"][1]["content"])
    assert [item["task_id"] for item in context["related"]] == ["1"]
    assert context["related"][0]["todos"][0]["source_task_id"] == "1"
    carried = [item for item in result.artifact["action_items"] if item["source_task_id"] == "1"]
    assert "补发上周纪要" in {item["what"] for item in carried}
    assert "CROSS_TRANSCRIPT_MARKER" not in fake.chat_requests[0]["messages"][1]["content"]


def test_retrieval_failure_falls_back_to_list_siblings(store: Store) -> None:
    fake = TwoTaskFakeA()
    materials = FakeMaterialsClient(error=AClientError("materials down"))
    result = Orchestrator(
        store, fake, materials_client=materials, retrieval_enabled=True
    ).run(user_id="2", task_id="2", goal="action_items")

    assert result.status == "succeeded"
    assert fake.sibling_calls == 1
    assert all(step["status"] == "succeeded" for step in result.steps)
    context = json.loads(fake.chat_requests[0]["messages"][1]["content"])
    assert [item["task_id"] for item in context["related"]] == ["1"]


def test_retrieval_no_hits_falls_back_to_list_siblings(store: Store) -> None:
    fake = TwoTaskFakeA()
    materials = FakeMaterialsClient([_item(3, "周末 菜谱 红烧肉 清蒸鱼")])
    result = Orchestrator(
        store, fake, materials_client=materials, retrieval_enabled=True
    ).run(user_id="2", task_id="2", goal="action_items")

    assert result.status == "succeeded"
    assert fake.sibling_calls == 1
    context = json.loads(fake.chat_requests[0]["messages"][1]["content"])
    assert [item["task_id"] for item in context["related"]] == ["1"]


def test_retrieval_disabled_skips_materials_and_uses_siblings(store: Store) -> None:
    fake = TwoTaskFakeA()
    materials = FakeMaterialsClient([first_task_material()])
    result = Orchestrator(
        store, fake, materials_client=materials, retrieval_enabled=False
    ).run(user_id="2", task_id="2", goal="action_items")

    assert result.status == "succeeded"
    assert materials.calls == []
    assert fake.sibling_calls == 1


def test_retrieval_env_flag_off_uses_siblings(store: Store, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_RETRIEVAL_ENABLED", "false")
    fake = TwoTaskFakeA()
    materials = FakeMaterialsClient([first_task_material()])
    result = Orchestrator(store, fake, materials_client=materials).run(
        user_id="2", task_id="2", goal="action_items"
    )

    assert result.status == "succeeded"
    assert materials.calls == []
    assert fake.sibling_calls == 1


def test_retrieval_and_sibling_fallback_both_fail_keeps_tool_failed(store: Store) -> None:
    materials = FakeMaterialsClient(error=AClientError("materials down"))
    # 检索失败 + siblings 也失败：回退不能吞掉原语义，仍须 failed
    from app.orchestrator.fake_a import FakeAClient

    result = Orchestrator(
        store,
        FakeAClient(scenario="siblings_failed"),
        materials_client=materials,
        retrieval_enabled=True,
    ).run(user_id="2", task_id="9", goal="action_items")

    assert (result.status, result.error_code) == ("failed", "TOOL_FAILED")
    assert result.artifact is None
    steps = {step["tool"]: step for step in result.steps}
    assert set(steps) == {"get_material", "search_related"}
    assert (steps["search_related"]["status"], steps["search_related"]["error_code"]) == (
        "failed",
        "TOOL_FAILED",
    )