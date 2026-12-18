"""问材料（ask）：唯一模板必须带来源纪律，且不再产出行动项。"""

from __future__ import annotations

import json

import pytest

from app.orchestrator.prompts import (
    ASK_TEMPLATE_MARKER,
    GOALS,
    build_messages,
    is_ask_goal,
    is_supported_goal,
    template_for,
)


def test_only_ask_goal_is_supported() -> None:
    assert GOALS == ("ask",)
    assert is_supported_goal("ask") is True
    assert is_ask_goal("ask") is True
    for goal in ("action_items", "weekly", "study_plan", "unknown"):
        assert is_supported_goal(goal) is False
        assert is_ask_goal(goal) is False


def test_ask_template_has_source_discipline_and_no_action_items() -> None:
    template = template_for("ask")
    assert ASK_TEMPLATE_MARKER in template
    assert '"summary":' in template
    assert '"notes":' in template
    assert '"sources":' in template
    assert "action_items" not in template
    assert "source_turn" not in template
    assert "Never guess" in template
    assert "Never invent a task id or a turn" in template
    assert "snippets[].speaker" in template
    assert "snippets[].line" in template


def test_build_messages_uses_ask_template_and_context_json() -> None:
    context = {"question": "预算怎么定的？", "materials": [{"task_id": 9}]}
    messages = build_messages("ask", context)
    assert [message["role"] for message in messages] == ["system", "user"]
    assert ASK_TEMPLATE_MARKER in messages[0]["content"]
    assert json.loads(messages[1]["content"]) == context
    assert len(messages[0]["content"]) < 8000  # A 的 chat 单条上限
    assert len(messages[1]["content"]) < 8000


def test_unknown_goal_is_rejected() -> None:
    with pytest.raises(ValueError):
        template_for("weekly")
    with pytest.raises(ValueError):
        build_messages("unknown", {})