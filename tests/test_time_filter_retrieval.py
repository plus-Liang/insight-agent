"""D-404：问题里带时间短语时，先按材料时间筛再检索。

覆盖：
- "上个月..." 只在上个月的材料里检索；
- "最近 N 天" 只在窗口内检索；
- 没有时间短语 → 不筛（原行为）；
- 窗口内没有材料 → 明确说"按 X 筛了一遍没有材料"，并给出最近一条材料的日期；
- 材料缺时间字段 → 不参与时间过滤（不会因为缺字段而误判为命中）。
"""

from __future__ import annotations

import pytest
from datetime import datetime, timedelta, timezone

from app.orchestrator import steps as steps_module
from app.orchestrator.plan import RunContext
from app.orchestrator.steps import StepExecutionMixin

NOW_ISO = "2026-12-19T02:00:00Z"  # 2026-12-19 10:00 +08:00
_RECENT_DATE = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=1)).strftime("%Y-%m-%d")
_RECENT_ISO = _RECENT_DATE + "T03:00:00Z"


class _Log:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def info(self, event: str, **kwargs) -> None:
        self.events.append((event, kwargs))

    def warning(self, event: str, **kwargs) -> None:
        self.events.append((event, kwargs))


class _Materials:
    def __init__(self, items) -> None:
        self.items = items

    def get_recent(self, *, user_id: str, limit: int = 50, offset: int = 0):
        return self.items[offset:offset + limit]


class _Store:
    def list_sessions(self, user_id: str, *, limit: int = 20):
        return []

    def get_meta(self, session_id: str, key: str):
        return None


class _Stub(StepExecutionMixin):
    def __init__(self, materials) -> None:
        self.materials_client = materials
        self.store = _Store()
        self.log = _Log()
        self.extract_actions_tool = None

    def _select_relevant(self, ctx, candidates):  # type: ignore[override]
        return [str(candidates[0].get("task_id"))]


MATERIALS = [
    {
        "task_id": "900",
        "title": "十一月复盘会",
        "summary": "复盘会结论：把上线节奏放慢",
        "created_at": "2026-11-15T03:00:00Z",
        "updated_at": "2026-11-15T03:00:00Z",
    },
    {
        "task_id": "901",
        "title": "调度器联调",
        "summary": "联调本周进行",
        "created_at": _RECENT_ISO,
        "updated_at": _RECENT_ISO,
    },
    {
        "task_id": "902",
        "title": "没有时间字段的材料",
        "summary": "复盘会相关但缺时间",
    },
]


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE", {})
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE_TTL_S", 0.0)


def _ctx(question: str) -> RunContext:
    return RunContext(session_id="s-time", user_id="1", task_id="0", goal="ask", question=question)


def test_last_month_filters_to_that_month() -> None:
    stub = _Stub(_Materials(MATERIALS))

    ctx = _ctx("上个月那个复盘会的结论是什么？")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == ["900"]
    assert any(name == "time_filter_applied" for name, _ in stub.log.events)


def test_relative_days_filter() -> None:
    stub = _Stub(_Materials(MATERIALS))

    ctx = _ctx("最近3天联调有什么进展？")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == ["901"]


def test_no_time_phrase_keeps_all_materials() -> None:
    stub = _Stub(_Materials(MATERIALS))

    ctx = _ctx("联调有什么进展？")
    stub._step_retrieve_materials(ctx)

    assert not any(name == "time_filter_applied" for name, _ in stub.log.events)


def test_empty_window_says_so_and_mentions_latest_material_date() -> None:
    recent_only = [item for item in MATERIALS if item["task_id"] == "901"]
    stub = _Stub(_Materials(recent_only))

    ctx = _ctx("上个月那个复盘会说了什么？")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == []
    summary = ctx.artifact["summary"]
    assert "上个月" in summary and "没有材料" in summary
    assert _RECENT_DATE in summary  # 最近一条材料的日期，方便用户换说法


def test_materials_without_time_are_excluded_from_window() -> None:
    stub = _Stub(_Materials([MATERIALS[2]]))

    ctx = _ctx("上个月那个复盘会说了什么？")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == []  # 缺时间字段的材料不参与时间过滤，也不算命中


def test_window_has_materials_but_none_match_mentions_count() -> None:
    stub = _Stub(_Materials(MATERIALS))

    ctx = _ctx("最近3天量子计算退相干时间是多少？")
    stub._step_retrieve_materials(ctx)

    summary = ctx.artifact["summary"]
    assert "最近3天" in summary
    assert "没有找到和这个问题相关的" in summary
    assert ctx.material_ids == []
