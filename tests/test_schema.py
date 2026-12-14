"""产物 schema：多余字段丢弃、who/when=null、无来源丢弃 + WARN、坏结构报错。"""

from __future__ import annotations

import json
import logging

import pytest

from app.schema import Artifact, SchemaError, parse_artifact, revalidate


def test_valid_artifact_keeps_contract_and_drops_extras() -> None:
    raw = {
        "summary": "  本周两条行动项。 ",
        "action_items": [
            {
                "id": "a1",
                "who": "张三",
                "what": "提交预算",
                "when": "周五",
                "source_turn": "3",
                "source_task_id": 7,
                "confidence": 1.7,
                "owner_email": "should-be-dropped",
            }
        ],
        "notes": ["note"],
        "model_comment": "dropped",
    }
    artifact, dropped = parse_artifact(json.dumps(raw, ensure_ascii=False))
    assert dropped == 0
    assert artifact.summary == "本周两条行动项。"
    assert artifact.model_dump().keys() == {"summary", "action_items", "notes"}
    item = artifact.action_items[0].model_dump()
    assert set(item) == {
        "id", "who", "what", "when", "source_turn", "source_task_id", "confidence",
        "evidence", "time_position", "owner_status", "priority", "dependency",
        "risk", "confirmation",
    }
    assert "owner_email" not in item
    assert item["source_turn"] == 3
    assert item["source_task_id"] == "7"
    assert item["confidence"] == 1.0  # clamp 到 1
    # P1b：缺省字段有稳定形状，但绝不凭空产生证据/优先级
    assert item["evidence"] is None
    assert item["time_position"] is None
    assert item["owner_status"] == "unconfirmed"
    assert item["priority"] is None
    assert item["dependency"] is None
    assert item["risk"] is None
    assert item["confirmation"] == "pending"


def test_p1b_fields_are_parsed_and_confirmation_cannot_be_confirmed() -> None:
    raw = {
        "summary": "s",
        "action_items": [
            {
                "what": "提交预算",
                "source_task_id": "9",
                "evidence": "张三说周五前提交预算",
                "time_position": "第 12 行",
                "owner_status": "explicit",
                "priority": "high",
                "dependency": "等附件确认后再提交",
                "risk": "预算未定稿",
                "confirmation": "confirmed",  # 模型/旧数据传入也不采信
            }
        ],
        "notes": [],
    }
    artifact, _ = parse_artifact(json.dumps(raw, ensure_ascii=False))
    item = artifact.action_items[0].model_dump()
    assert item["evidence"] == "张三说周五前提交预算"
    assert item["time_position"] == "第 12 行"
    assert item["owner_status"] == "explicit"
    assert item["priority"] == "high"
    assert item["dependency"] == "等附件确认后再提交"
    assert item["risk"] == "预算未定稿"
    assert item["confirmation"] == "pending"


def test_p1b_invalid_enums_and_overlong_fields_are_dropped_or_clipped() -> None:
    raw = {
        "summary": "s",
        "action_items": [
            {
                "what": "w",
                "source_task_id": "9",
                "evidence": "证" * 999,
                "time_position": "位" * 99,
                "owner_status": "boss",
                "priority": "urgent",
                "dependency": "依" * 999,
                "risk": "险" * 999,
            }
        ],
        "notes": [],
    }
    artifact, _ = parse_artifact(json.dumps(raw, ensure_ascii=False))
    item = artifact.action_items[0].model_dump()
    assert len(item["evidence"]) == 120
    assert len(item["time_position"]) == 40
    assert item["owner_status"] == "unconfirmed"
    assert item["priority"] is None
    assert len(item["dependency"]) == 120
    assert len(item["risk"]) == 120


def test_missing_who_and_when_become_null() -> None:
    raw = {
        "summary": "s",
        "action_items": [{"what": "整理清单", "source_task_id": "9"}],
        "notes": [],
    }
    artifact, _ = parse_artifact(json.dumps(raw))
    item = artifact.action_items[0].model_dump()
    assert item["who"] is None
    assert item["when"] is None
    assert item["source_turn"] is None
    assert item["source_task_id"] == "9"
    assert item["id"] == "act-1"  # 缺失 id 时按序号生成，保证契约字段存在


def test_item_without_any_source_is_dropped_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    raw = {
        "summary": "s",
        "action_items": [
            {"what": "有来源", "source_turn": 1},
            {"what": "编造项", "who": "李四"},
        ],
        "notes": [],
    }
    with caplog.at_level(logging.WARNING, logger="agent.schema"):
        artifact, dropped = parse_artifact(json.dumps(raw, ensure_ascii=False))
    assert dropped == 1
    assert len(artifact.action_items) == 1
    warnings = [record for record in caplog.records if record.getMessage() == "action_items_dropped"]
    assert len(warnings) == 1
    assert warnings[0].dropped == 1
    assert warnings[0].reasons == {"missing_source": 1}
    # WARN 不带内容
    assert "编造项" not in caplog.text


def test_item_without_what_is_dropped(caplog: pytest.LogCaptureFixture) -> None:
    raw = {"summary": "s", "action_items": [{"source_turn": 1}, "bad"], "notes": []}
    with caplog.at_level(logging.WARNING, logger="agent.schema"):
        artifact, dropped = parse_artifact(json.dumps(raw))
    assert artifact.action_items == []
    assert dropped == 2
    warnings = [record for record in caplog.records if record.getMessage() == "action_items_dropped"]
    assert warnings[0].reasons == {"missing_what": 1, "not_object": 1}


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[1, 2]",
        '{"summary": 123}',
        '{"summary": "s", "action_items": {}}',
        '{"summary": "s", "notes": "x"}',
    ],
)
def test_structurally_invalid_output_raises(content: str) -> None:
    with pytest.raises(SchemaError):
        parse_artifact(content)


def test_markdown_fence_is_tolerated() -> None:
    raw = '```json\n{"summary": "s", "action_items": [], "notes": []}\n```'
    artifact, _ = parse_artifact(raw)
    assert artifact.summary == "s"


def test_notes_drop_non_strings_and_blanks() -> None:
    raw = {"summary": "s", "action_items": [], "notes": ["ok", "", 3, None]}
    artifact, _ = parse_artifact(json.dumps(raw))
    assert artifact.notes == ["ok"]


def test_revalidate_rejects_broken_artifact() -> None:
    with pytest.raises(SchemaError):
        revalidate({"summary": "s", "action_items": "nope", "notes": []})
    assert revalidate(Artifact(summary="s", action_items=[], notes=[]).model_dump()).summary == "s"