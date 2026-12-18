"""D-404：时间短语 → 时间窗（固定 now，避免测试随真实时间漂移）。"""

from __future__ import annotations

from datetime import datetime

from app.orchestrator.timefilter import TZ, parse_iso_moment, parse_time_window

NOW = datetime(2026, 12, 19, 10, 30, tzinfo=TZ)


def _label(question: str) -> str | None:
    window = parse_time_window(question, now=NOW)
    return window.label if window else None


def test_relative_days_weeks_months() -> None:
    assert _label("最近3天的材料") == "最近3天"
    assert _label("最近 7 日有哪些") == "最近7天"
    assert _label("最近两周的会") == "最近2周"
    assert _label("最近2个星期") == "最近2周"
    assert _label("最近3个月") == "最近3个月"


def test_calendar_phrases() -> None:
    assert _label("上个月那个复盘会") == "上个月"
    assert _label("上月有什么") == "上个月"
    assert _label("本月完成了几场") == "本月"
    assert _label("上周的会") == "上周"
    assert _label("本周待办进度") == "本周"
    assert _label("今天录的东西") == "今天"
    assert _label("昨天那个访谈") == "昨天"


def test_no_time_phrase_returns_none() -> None:
    assert parse_time_window("联调现在什么进度", now=NOW) is None
    assert parse_time_window("", now=NOW) is None
    assert parse_time_window(None, now=NOW) is None


def test_windows_have_sane_boundaries() -> None:
    last_month = parse_time_window("上个月那个会", now=NOW)
    assert last_month.start == datetime(2026, 11, 1, 0, 0, tzinfo=TZ)
    assert last_month.end == datetime(2026, 12, 1, 0, 0, tzinfo=TZ)

    last_week = parse_time_window("上周", now=NOW)
    # 2026-12-19 是周六；上周一 = 12-07，本周一 = 12-14
    assert last_week.start == datetime(2026, 12, 7, 0, 0, tzinfo=TZ)
    assert last_week.end == datetime(2026, 12, 14, 0, 0, tzinfo=TZ)

    yesterday = parse_time_window("昨天", now=NOW)
    assert yesterday.start == datetime(2026, 12, 18, 0, 0, tzinfo=TZ)
    assert yesterday.end == datetime(2026, 12, 19, 0, 0, tzinfo=TZ)


def test_relative_window_ends_now_and_caps_absurd_numbers() -> None:
    window = parse_time_window("最近999天", now=NOW)
    assert window.label == "最近365天"  # 防呆上限，不因输入离谱而越界
    assert window.end == NOW


def test_iso_moment_parses_common_shapes() -> None:
    assert parse_iso_moment("2026-12-17T12:00:00Z") == datetime(2026, 12, 17, 20, 0, tzinfo=TZ)
    assert parse_iso_moment("2026-12-17T12:00:00+08:00") == datetime(2026, 12, 17, 12, 0, tzinfo=TZ)
    assert parse_iso_moment("2026-12-17T12:00:00") == datetime(2026, 12, 17, 12, 0, tzinfo=TZ)
    assert parse_iso_moment("") is None
    assert parse_iso_moment("不是时间") is None
    assert parse_iso_moment(None) is None