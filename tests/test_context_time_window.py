"""D-404 收口：时间窗要传进回答上下文与提示词，否则模型会对着筛过的材料说"没有上个月的内容"。"""

from __future__ import annotations

from app.orchestrator.context import build_multi_context
from app.orchestrator.prompts import ASK_GOAL, build_messages


_MATERIAL = {
    "task": {"task_id": "900", "display_name": "十一月复盘会"},
    "result": {"summary": "复盘会结论", "keypoints": [], "snippets": []},
}


def test_context_carries_time_window_when_filtered() -> None:
    context = build_multi_context([_MATERIAL], "上个月那个复盘会说了什么", time_window="上个月")

    assert context["time_window"] == "上个月"
    assert [item["task_id"] for item in context["materials"]] == ["900"]


def test_context_has_no_time_window_when_not_filtered() -> None:
    context = build_multi_context([_MATERIAL], "复盘会说了什么")

    assert "time_window" not in context


def test_ask_prompt_explains_time_window_rule() -> None:
    messages = build_messages(ASK_GOAL, {"question": "q", "materials": [], "time_window": "上个月"})

    system = messages[0]["content"]
    assert "context.time_window" in system
    assert "ALREADY been filtered" in system