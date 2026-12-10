"""上下文白名单：只放 summary/keypoints/todos + ≤3 片段 + ≤5 同标签材料，绝不含全文。"""

from __future__ import annotations

import json

from app.orchestrator.context import build_context
from app.orchestrator.fake_a import FULL_TRANSCRIPT, FakeAClient


def _material() -> dict:
    return FakeAClient().get_material("9", "2")


def test_context_has_fixed_keys_and_never_contains_full_text() -> None:
    material = _material()
    siblings = FakeAClient().list_siblings("9", "2")
    context = build_context(task_id="9", goal="action_items", material=material, siblings=siblings)

    assert set(context) == {"goal", "material", "related", "snippets"}
    assert set(context["material"]) == {"task_id", "scene", "summary", "keypoints", "todos"}
    assert len(context["snippets"]) == 3  # 第 4 段被丢弃
    assert len(context["related"]) == 2
    related_actions = [
        todo.get("action") for item in context["related"] for todo in item["todos"]
    ]
    assert "补发上次纪要" in related_actions
    assert "已完成的历史事项" not in related_actions  # 跨材料只带未完成待办
    serialized = json.dumps(context, ensure_ascii=False)
    assert FULL_TRANSCRIPT not in serialized
    assert "FULL_TRANSCRIPT_MARKER" not in serialized
    # 片段每段被截断，长片段不会把上下文撑爆
    assert all(len(snippet) <= 500 for snippet in context["snippets"])


def test_related_is_capped_at_five_and_todos_are_whitelisted() -> None:
    siblings = [
        {
            "task_id": index,
            "summary": f"s{index}",
            "todos": [{"action": "a", "who": None, "when": None, "done": False, "transcript": "LEAK"}],
        }
        for index in range(8)
    ]
    context = build_context(task_id="1", goal="weekly", material=_material(), siblings=siblings)
    assert len(context["related"]) == 5
    serialized = json.dumps(context, ensure_ascii=False)
    assert "LEAK" not in serialized
    assert "transcript" not in serialized


def test_hits_are_used_when_snippets_absent() -> None:
    material = {"task": {"task_id": 1, "scene": "meeting"}, "result": {"hits": [{"text": "hit-a"}, {"text": "hit-b"}]}}
    context = build_context(task_id="1", goal="study_plan", material=material, siblings=[])
    assert context["snippets"] == ["hit-a", "hit-b"]
    assert context["material"]["summary"] is None


def test_empty_material_degrades_safely() -> None:
    context = build_context(task_id="1", goal="weekly", material=None, siblings=None)
    assert context["material"] == {
        "task_id": "1",
        "scene": None,
        "summary": None,
        "keypoints": [],
        "todos": [],
    }
    assert context["related"] == []
    assert context["snippets"] == []