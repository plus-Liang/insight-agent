"""产物 schema：``summary / notes / sources`` 的白名单、来源校验与坏结构报错。"""

from __future__ import annotations

import json

import pytest

from app.schema import SchemaError, parse_answer_artifact, revalidate_answer


def test_valid_answer_keeps_contract_and_drops_extras() -> None:
    raw = {
        "summary": "  两条材料的共同点。 ",
        "notes": ["note"],
        "sources": [
            {"task_id": 951, "turn": 2, "quote": "预算周五前给", "debug": "dropped"},
            {"task_id": "952", "turn": "3", "quote": "q"},
        ],
        "action_items": [{"what": "旧字段一律丢弃"}],
        "model_comment": "dropped",
    }
    artifact = parse_answer_artifact(json.dumps(raw, ensure_ascii=False), [951, 952])
    assert artifact.summary == "两条材料的共同点。"
    assert set(artifact.model_dump()) == {"summary", "notes", "sources"}
    first, second = artifact.sources
    assert (first.task_id, first.turn, first.quote) == (951, 2, "预算周五前给")
    assert second.task_id == 952
    assert second.turn is None  # 字符串段号不采信，按无段号处理


def test_sources_outside_the_selected_materials_are_dropped() -> None:
    raw = {
        "summary": "s",
        "sources": [
            {"task_id": 999, "turn": 1, "quote": "未选中"},
            {"task_id": 951, "turn": 0, "quote": "非法段号"},
        ],
    }
    artifact = parse_answer_artifact(json.dumps(raw), [951])
    assert [(source.task_id, source.turn) for source in artifact.sources] == [(951, None)]


def test_every_selected_material_is_cited_at_least_once() -> None:
    raw = {"summary": "s", "sources": [{"task_id": 951, "turn": 1, "quote": None}]}
    artifact = parse_answer_artifact(json.dumps(raw), [951, 952])
    assert [(source.task_id, source.turn) for source in artifact.sources] == [
        (951, 1),
        (952, None),
    ]


def test_quote_is_clipped_to_sixty_chars() -> None:
    raw = {"summary": "s", "sources": [{"task_id": 951, "quote": "字" * 100}]}
    artifact = parse_answer_artifact(json.dumps(raw), [951])
    assert len(artifact.sources[0].quote) == 60


def test_answer_and_summary_are_interchangeable() -> None:
    artifact = parse_answer_artifact(json.dumps({"answer": "答"}), [])
    assert artifact.summary == "答"
    assert artifact.sources == []


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[1, 2]",
        '{"summary": 123}',
        '{"summary": "s", "notes": "x"}',
    ],
)
def test_structurally_invalid_output_raises(content: str) -> None:
    with pytest.raises(SchemaError):
        parse_answer_artifact(content, [951])


def test_markdown_fence_is_tolerated() -> None:
    raw = '```json\n{"summary": "s", "notes": [], "sources": []}\n```'
    artifact = parse_answer_artifact(raw, [])
    assert artifact.summary == "s"


def test_notes_drop_non_strings_and_blanks() -> None:
    raw = {"summary": "s", "notes": ["ok", "", 3, None]}
    artifact = parse_answer_artifact(json.dumps(raw), [])
    assert artifact.notes == ["ok"]


def test_revalidate_rejects_broken_artifact() -> None:
    with pytest.raises(SchemaError):
        revalidate_answer({"summary": "s", "notes": "nope", "sources": []})
    ok = {"summary": "s", "notes": [], "sources": [{"task_id": 1, "turn": None, "quote": None}]}
    assert revalidate_answer(ok).summary == "s"