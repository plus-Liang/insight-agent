"""问答上下文白名单：question + 1..5 条材料（摘要/要点/片段），绝不含全文。

D-401：片段数从固定 3 改成「单材料 8、多材料各 4、总封顶 24」。
"""

from __future__ import annotations

import json

from app.orchestrator.context import (
    MAX_MATERIALS,
    MAX_SNIPPETS_TOTAL,
    SNIPPETS_MULTI,
    SNIPPETS_SINGLE,
    build_multi_context,
)
from app.orchestrator.fake_a import FULL_TRANSCRIPT, FakeAClient


def _material(task_id: str = "9") -> dict:
    return FakeAClient().get_material(task_id, "2")


def test_multi_context_has_fixed_keys_and_never_contains_full_text() -> None:
    context = build_multi_context([_material()], "预算怎么定的？")

    assert set(context) == {"question", "materials"}
    assert context["question"] == "预算怎么定的？"
    [material] = context["materials"]
    assert set(material) == {"task_id", "title", "summary", "keypoints", "snippets"}
    assert material["task_id"] == "9"
    assert material["title"] == "周会"
    # 夹具只有 4 段，单材料上限 8 段 → 全部保留（上限由 test_single_material_caps_at_eight 覆盖）
    assert len(material["snippets"]) == 4
    assert [snippet["index"] for snippet in material["snippets"]] == list(
        range(1, 5)
    )
    serialized = json.dumps(context, ensure_ascii=False)
    assert FULL_TRANSCRIPT not in serialized
    assert "FULL_TRANSCRIPT_MARKER" not in serialized
    assert "transcript" not in serialized
    assert "raw_text" not in serialized


def test_materials_are_capped_and_unknown_keys_are_dropped() -> None:
    materials = [
        {
            "task": {"task_id": str(index), "display_name": f"m{index}", "transcript": "LEAK"},
            "result": {
                "summary": f"s{index}",
                "keypoints": [{"title": "t", "detail": "d", "transcript": "LEAK"}],
                "snippets": [{"text": "snippet", "speaker": None, "line": None}],
                "transcript": "LEAK",
            },
        }
        for index in range(1, MAX_MATERIALS + 3)
    ]
    context = build_multi_context(materials, "q")
    assert len(context["materials"]) == MAX_MATERIALS
    serialized = json.dumps(context, ensure_ascii=False)
    assert "LEAK" not in serialized
    assert "transcript" not in serialized


def test_hits_are_used_when_snippets_absent() -> None:
    material = {
        "task": {"task_id": 1, "scene": "meeting"},
        "result": {"hits": [{"text": "hit-a"}, {"text": "hit-b"}]},
    }
    context = build_multi_context([material], "q")
    [item] = context["materials"]
    assert [snippet["text"] for snippet in item["snippets"]] == ["hit-a", "hit-b"]
    assert item["summary"] is None


def test_empty_material_degrades_safely() -> None:
    context = build_multi_context([None, {}], None)
    assert context["question"] == ""
    assert len(context["materials"]) == 2
    first, second = context["materials"]
    assert first["task_id"] is None
    assert first["snippets"] == []
    assert second["snippets"] == []


def test_conversation_is_injected_only_when_present() -> None:
    history = [{"question": "上次问的", "summary": "摘要", "material_ids": ["927"]}]
    context = build_multi_context([_material()], "q", history=history)
    assert context["conversation"][0]["question"] == "上次问的"
    assert context["conversation"][0]["material_ids"] == ["927"]

    plain = build_multi_context([_material()], "q")
    assert "conversation" not in plain
