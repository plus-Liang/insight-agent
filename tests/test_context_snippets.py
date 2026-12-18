"""D-401：回答时给多少段原文（单材料 8 / 多材料各 3 / 总封顶 15）。

回归背景：原来固定 3 段，一场 27 分钟的会模型只看到 3 句，问细节容易答"材料里没提"。
"""

from __future__ import annotations

from app.orchestrator.context import (
    MAX_SNIPPETS_TOTAL,
    SNIPPETS_MULTI,
    SNIPPETS_SINGLE,
    build_multi_context,
)


def _material(task_id: int, snippets: int) -> dict:
    return {
        "task": {"task_id": str(task_id), "display_name": f"m{task_id}"},
        "result": {
            "summary": f"s{task_id}",
            "keypoints": [{"title": "t", "detail": "d"}],
            "snippets": [{"text": f"第{index}段", "speaker": None, "line": index}
                         for index in range(1, snippets + 1)],
        },
    }


def test_single_material_gets_eight_snippets() -> None:
    context = build_multi_context([_material(1, 20)], "这场会说了什么")

    [item] = context["materials"]
    assert len(item["snippets"]) == SNIPPETS_SINGLE
    assert [s["index"] for s in item["snippets"]] == list(range(1, SNIPPETS_SINGLE + 1))


def test_multi_material_gets_four_each() -> None:
    context = build_multi_context([_material(1, 12), _material(2, 12), _material(3, 12)], "对比一下")

    for item in context["materials"]:
        assert len(item["snippets"]) == SNIPPETS_MULTI
        assert set(item) == {"task_id", "title", "summary", "keypoints", "snippets"}


def test_total_snippet_budget_is_capped() -> None:
    materials = [_material(index, 50) for index in range(1, 6)]

    context = build_multi_context(materials, "q")

    total = sum(len(item["snippets"]) for item in context["materials"])
    assert total <= MAX_SNIPPETS_TOTAL
    # 5 份 × 4 段 = 20，未触顶；触顶时后续材料不再追加
    assert total == 5 * SNIPPETS_MULTI


def test_budget_stops_when_cap_reached(monkeypatch) -> None:
    import app.orchestrator.context as ctx

    monkeypatch.setattr(ctx, "MAX_SNIPPETS_TOTAL", 5)
    materials = [_material(1, 50), _material(2, 50)]

    context = build_multi_context(materials, "q")

    counts = [len(item["snippets"]) for item in context["materials"]]
    assert sum(counts) == 5
    assert counts[0] == SNIPPETS_MULTI  # 第一份仍按每份 3 段
    assert counts[1] == 5 - SNIPPETS_MULTI  # 第二份只拿剩余额度


def test_short_material_keeps_what_it_has() -> None:
    context = build_multi_context([_material(1, 2)], "q")

    [item] = context["materials"]
    assert len(item["snippets"]) == 2  # 不足 8 段时有几段给几段
