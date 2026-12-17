"""D-373：fill_who_from_slices 的单测（确定性回填，不猜）。"""

from __future__ import annotations

from app.tools.slice_who import fill_who_from_slices


SLICES = [
    {"line": 1, "speaker": "张三", "text": "今天开三月迭代规划会，定支付重试和消息通知两条线。"},
    {"line": 2, "speaker": "李四", "text": "我周三前出设计稿，改动集中在重试调度器一个模块。"},
    {"line": 3, "speaker": "王五", "text": "我先把新模板提交审核，再写降级方案，周五前发群。"},
]


def test_fills_who_from_matching_speaker_line():
    items = [{"what": "周三前出设计稿", "who": None}]
    assert fill_who_from_slices(items, SLICES) == 1
    assert items[0]["who"] == "李四"
    assert items[0]["owner_status"] == "explicit"


def test_keeps_existing_who():
    items = [{"what": "周三前出设计稿", "who": "张三"}]
    assert fill_who_from_slices(items, SLICES) == 0
    assert items[0]["who"] == "张三"


def test_skips_when_no_line_is_similar_enough():
    items = [{"what": "整理市场调研报告", "who": None}]
    assert fill_who_from_slices(items, SLICES) == 0
    assert items[0]["who"] is None


def test_skips_when_two_speakers_tie():
    slices = [
        {"line": 1, "speaker": "李四", "text": "周三前出设计稿"},
        {"line": 2, "speaker": "王五", "text": "周三前出设计稿"},
    ]
    items = [{"what": "周三前出设计稿", "who": None}]
    assert fill_who_from_slices(items, slices) == 0
    assert items[0]["who"] is None


def test_handles_empty_inputs():
    assert fill_who_from_slices([], SLICES) == 0
    assert fill_who_from_slices([{"what": "x", "who": None}], []) == 0
    assert fill_who_from_slices(None, None) == 0