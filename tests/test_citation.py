"""D-405：引用核验的确定性规则（不依赖模型）。"""

from __future__ import annotations

from app.orchestrator.citation import drop_unverified_quotes, normalize, unverified_quotes

MATERIALS = [
    {
        "task": {"task_id": "951"},
        "result": {
            "summary": "预算周五前出初稿",
            "keypoints": [{"title": "预算", "detail": "周五前出初稿，抄送张三"}],
            "snippets": [{"text": "张三：预算周五前给出来，先发我看看。"},
                         {"text": "李四：客户反馈我再整理。"}],
        },
    },
    {"task": {"task_id": "952"}, "result": {"summary": "客户反馈待整理"}},
]


def test_normalize_strips_space_and_punctuation() -> None:
    assert normalize("预算 周五前，给出来。") == normalize("预算周五前给出来")


def test_quote_in_summary_keypoint_or_snippet_passes() -> None:
    sources = [
        {"task_id": 951, "turn": None, "quote": "预算周五前出初稿"},
        {"task_id": 951, "turn": None, "quote": "周五前出初稿，抄送张三"},
        {"task_id": 951, "turn": 1, "quote": "预算周五前给出来"},
    ]

    assert unverified_quotes(sources, MATERIALS) == []


def test_wrong_material_quote_is_flagged() -> None:
    [bad] = unverified_quotes([{"task_id": 952, "turn": None, "quote": "预算周五前给出来"}], MATERIALS)

    assert bad.task_id == 952
    assert bad.quote == "预算周五前给出来"


def test_turn_points_to_wrong_snippet_falls_back_to_whole_material() -> None:
    # 引用确实在第 1 段，但模型写成了第 2 段：整份材料能找到，不算违规
    assert unverified_quotes([{"task_id": 951, "turn": 2, "quote": "预算周五前给出来"}], MATERIALS) == []


def test_missing_or_short_quote_is_not_flagged() -> None:
    assert unverified_quotes([{"task_id": 951, "turn": 1, "quote": "预算"}], MATERIALS) == []
    assert unverified_quotes([{"task_id": 951, "turn": 1, "quote": None}], MATERIALS) == []


def test_drop_unverified_quotes_keeps_task_id() -> None:
    [bad] = unverified_quotes([{"task_id": 951, "turn": 1, "quote": "编造的长引用内容"}], MATERIALS)
    artifact = {"summary": "s", "sources": [{"task_id": 951, "turn": 1, "quote": "编造的长引用内容"}]}

    dropped = drop_unverified_quotes(artifact, [bad])

    assert dropped == 1
    assert artifact["sources"][0] == {"task_id": 951, "turn": 1, "quote": None}
