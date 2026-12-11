"""按 goal 选模板：三个 goal 的 system prompt 必须不同，且都带来源纪律。"""

from __future__ import annotations

import json

import pytest

from app.orchestrator.context import build_context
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


@pytest.mark.parametrize("goal", GOALS)
def test_schema_block_caps_actions_and_prefers_keypoints_over_todos(goal: str) -> None:
    """P6 冒烟：A 的 todos 常是长对话句，prompt 必须先提炼 keypoints/snippets。

    schema 不做硬拒绝（避免整份产物 SCHEMA_INVALID），所以 5 条上限与来源优先级只在 prompt 里钉。
    """
    template = template_for(goal)
    assert "AT MOST 5 action items" in template
    assert "Never return 6 or more action items" in template
    assert "counts current-material actions and" in template
    assert "context.material.keypoints" in template
    assert "context.snippets" in template
    assert "Keypoints and snippets first" in template
    assert "at most 30 characters" in template
    assert "Todos are a fallback" in template
    assert "context.material.todos" in template
    assert "longer than 40 characters" in template
    assert "conversational sentence" in template
    assert "speaker prefix" in template
    assert "into a short imperative phrase first" in template
    assert "never reuse the whole sentence as" in template
    assert "never invent an action just to reach 5" in template
    assert "supports only 1 action, return exactly 1" in template


def test_prompt_requires_explicit_who_and_when() -> None:
    """P6 冒烟：who 只认明确说话人/负责人/例句，when 只认明确时间，缺失必须 null。"""
    template = template_for("action_items")
    assert "explicit speaker" in template
    assert "explicit owner/assignee" in template
    assert "example sentence" in template
    assert '"who" MUST be null' in template
    assert '"when" MUST be null' in template
    assert "Never infer a date" in template
    assert "Never guess" in template


def test_prompt_requires_at_least_one_related_carry_over() -> None:
    """P6-C2 沿用 C7 规则：related 非空时必须至少带入 1 条未完成项，逐字复制来源字段。"""
    template = template_for("action_items")
    assert "Mandatory carry-over" in template
    assert "MUST include AT LEAST ONE" in template
    assert "(never zero)" in template
    assert "carry the next unfinished" in template
    assert 'copy its "action", "who", "when"' in template
    assert "counts toward the 5-item cap" in template
    assert "drop the least important current-material action" in template


def test_build_messages_uses_goal_template_and_context_json() -> None:
    context = {"goal": "weekly", "material": {"summary": "s"}, "related": [], "snippets": []}
    messages = build_messages("weekly", context)
    assert [message["role"] for message in messages] == ["system", "user"]
    assert "weekly-review writer" in messages[0]["content"]
    assert json.loads(messages[1]["content"]) == context
    assert len(messages[0]["content"]) < 8000  # A 的 chat 单条上限
    assert len(messages[1]["content"]) < 8000


def test_prompt_keeps_related_source_task_id_and_distinguishes_current_material() -> None:
    """related 的 source_task_id 原样进入 prompt；不能被当前 material.task_id 覆盖。"""
    material = {
        "task": {"task_id": "928", "scene": "meeting"},
        "result": {"summary": "第二次周会", "todos": []},
    }
    siblings = [
        {
            "task_id": "927",
            "scene": "meeting",
            "summary": "第一次周会",
            "todos": [
                {
                    "action": "补发上周纪要",
                    "who": "李四",
                    "when": "周一",
                    "done": False,
                    "source_task_id": "M1",
                }
            ],
        }
    ]

    context = build_context(
        task_id="928", goal="action_items", material=material, siblings=siblings
    )
    messages = build_messages("action_items", context)
    payload = json.loads(messages[1]["content"])

    assert payload["material"]["task_id"] == "928"
    assert payload["related"][0]["todos"][0]["source_task_id"] == "M1"
    assert "M1" in messages[1]["content"]
    # 当前任务 id 与 related 来源 id 同时出现且指向不同对象
    assert payload["related"][0]["todos"][0]["source_task_id"] != payload["material"]["task_id"]

    system = messages[0]["content"]
    assert "context.material.task_id" in system
    assert "derived from the current material MAY set" in system
    assert "related[].todos" in system
    assert "copy that todo's" in system
    assert "verbatim" in system
    assert "never rewrite it to the current task id" in system
    assert "Completed todos" in system
    assert "must not be carried over" in system
    assert "discarded by the validator" in system


def test_unknown_goal_is_rejected() -> None:
    assert is_supported_goal("weekly") is True
    assert is_supported_goal("unknown") is False
    with pytest.raises(ValueError):
        build_messages("unknown", {})