"""分场景指标（report.scene_breakdown）单测：口径 + 边界 + 渲染稳定性。"""

from __future__ import annotations

import pytest

from eval.p6.gate import Gate, Thresholds
from eval.p6.report import render_report, scene_breakdown


def _row(scene: str, *, tp=0, fp=0, fn=0, f1=0.0, complete=0, complete_total=0,
         violations=None, ok=True, latency=1.0) -> dict:
    return {
        "sample_id": "s",
        "scene": scene,
        "goal": "extract_actions",
        "ok": ok,
        "task_ids": "1",
        "actions": tp + fp,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "f1": f1,
        "source_ok": 0,
        "source_total": 0,
        "complete": complete,
        "complete_total": complete_total,
        "judge_calls": 0,
        "latency_s": latency,
        "b_cost": 0.0,
        "source_violations": violations or [],
    }


def test_micro_average_pools_counts_before_dividing() -> None:
    rows = [
        _row("meeting", tp=3, fp=1, fn=1, f1=0.75),
        _row("meeting", tp=1, fp=0, fn=0, f1=1.0),
    ]

    [meeting] = scene_breakdown(rows)

    assert meeting["samples"] == 2
    assert meeting["precision"] == pytest.approx(4 / 5)
    assert meeting["recall"] == pytest.approx(4 / 5)
    assert meeting["f1"] == pytest.approx(0.8)
    # 宏平均是逐条 F1 的算术平均，不等于微平均 F1
    assert meeting["macro_f1"] == pytest.approx(0.875)


def test_scenes_are_grouped_sorted_and_isolated() -> None:
    rows = [
        _row("weekly", tp=2, fp=0, fn=0, f1=1.0),
        _row("meeting", tp=0, fp=2, fn=1, f1=0.6, ok=False),
        _row("weekly", tp=0, fp=1, fn=0, f1=0.0),
    ]

    scenes = scene_breakdown(rows)

    assert [item["scene"] for item in scenes] == ["meeting", "weekly"]
    meeting, weekly = scenes
    assert meeting["precision"] == pytest.approx(0.0)
    assert meeting["recall"] == pytest.approx(0.0)
    assert meeting["f1"] == pytest.approx(0.0)  # P+R=0 时定 0，不做 0/0
    assert meeting["ok"] == 0
    assert weekly["precision"] == pytest.approx(2 / 3)
    assert weekly["recall"] == pytest.approx(1.0)


def test_no_denominator_renders_na_not_zero() -> None:
    [scene] = scene_breakdown([_row("meeting")])

    assert scene["precision"] is None
    assert scene["recall"] is None
    assert scene["f1"] is None
    assert scene["completeness"] == "n/a"
    assert scene["latency_s"] == pytest.approx(1.0)


def test_completeness_and_violations_are_summed_per_scene() -> None:
    rows = [
        _row("meeting", tp=1, fp=0, fn=0, complete=2, complete_total=3,
             violations=[{"sample_id": "s", "item_id": "x", "source_task_id": "9", "reason": "r"}]),
        _row("meeting", tp=1, fp=0, fn=0, complete=1, complete_total=1),
    ]

    [scene] = scene_breakdown(rows)

    assert scene["completeness"] == "3/4"
    assert scene["violations"] == 1


def test_missing_scene_and_latency_do_not_break_aggregation() -> None:
    rows = [
        {"sample_id": "s", "goal": "extract_actions", "ok": True, "tp": 1, "fp": 0, "fn": 0,
         "f1": 1.0, "complete": 0, "complete_total": 0, "source_violations": []},
        _row("meeting", latency=None),
    ]

    scenes = scene_breakdown(rows)

    assert [item["scene"] for item in scenes] == ["meeting", "（未标注）"]
    assert scenes[0]["latency_s"] is None  # 只有 0 个有效延迟样本 → n/a
    assert scenes[1]["latency_s"] is None


def _render(rows) -> str:
    thresholds = Thresholds(metrics={}, path="eval/p6/thresholds.json", sha256="0" * 64)
    gate = Gate(metrics=[], passed=True, smoke=True)
    return render_report(
        meta={"dataset_label": "unit"},
        gate=gate,
        rows=rows,
        judge_stats={},
        judge_records=[],
        thresholds=thresholds,
    )


def test_report_contains_scene_section_with_row_per_scene() -> None:
    text = _render([
        _row("meeting", tp=1, fp=0, fn=0, f1=1.0, complete=1, complete_total=1),
        _row("weekly", tp=1, fp=1, fn=0, f1=0.6667),
    ])

    assert "## 4. 分场景指标" in text
    assert "| meeting | 1 | 1/1 | 1.0000 | 1.0000 | 1.0000 |" in text
    assert "| weekly | 1 | 1/1 | 0.5000 | 1.0000 | 0.6667 |" in text
    # 新增分场景段后原有章节顺延，不得重号
    assert "## 5. 逐条明细" in text
    assert "## 8. 口径与已知限制" in text


def _scene_section(text: str) -> str:
    start = text.index("## 4. 分场景指标")
    end = text.index("## 5. 逐条明细")
    return text[start:end]


def test_scene_section_is_stable_regardless_of_row_order() -> None:
    # 逐条明细保留原始顺序（便于对照 run 输出），分场景段必须与顺序无关。
    rows = [_row("weekly", tp=1, fp=0, fn=0, f1=1.0), _row("meeting", tp=1, fp=0, fn=0, f1=1.0)]

    assert _scene_section(_render(rows)) == _scene_section(_render(list(reversed(rows))))
