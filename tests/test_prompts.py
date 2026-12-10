"""按 goal 选模板：三个 goal 的 system prompt 必须不同，且都带来源纪律。"""

from __future__ import annotations

import json

import pytest

from app.orchestrator.prompts import GOALS, build_messages, is_supported_goal, template_for


def test_three_goals_have_distinct_templates() -> None:
    assert GOALS == ("action_items", "weekly", "study_plan")
    templates = {goal: template_for(goal) for goal in GOALS}
    assert len(set(templates.values())) == 3
    assert "action-item extractor" in templates["action_items"]
    assert "weekly-review writer" in templates["weekly"]
    assert "study-plan coach" in templates["study_plan"]
    for goal, template in templates.items():
        assert "source_turn" in template, goal
        assert "source_task_id" in template, goal
        assert "Never guess" in template


def test_build_messages_uses_goal_template_and_context_json() -> None:
    context = {"goal": "weekly", "material": {"summary": "s"}, "related": [], "snippets": []}
    messages = build_messages("weekly", context)
    assert [message["role"] for message in messages] == ["system", "user"]
    assert "weekly-review writer" in messages[0]["content"]
    assert json.loads(messages[1]["content"]) == context
    assert len(messages[0]["content"]) < 8000  # A 的 chat 单条上限
    assert len(messages[1]["content"]) < 8000


def test_unknown_goal_is_rejected() -> None:
    assert is_supported_goal("weekly") is True
    assert is_supported_goal("unknown") is False
    with pytest.raises(ValueError):
        build_messages("unknown", {})