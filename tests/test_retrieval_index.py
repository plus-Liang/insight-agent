"""P6-C1 检索层：tokenize / BM25 排序 / 过滤 / 边界 / 去重 / 不索引 transcript。"""

from __future__ import annotations

from typing import Any

from app.retrieval.index import MaterialIndex, SearchHit
from app.retrieval.tokenize import tokenize


def _item(
    task_id: int,
    scene: str = "meeting",
    summary: str = "",
    **extra: Any,
) -> dict[str, Any]:
    item: dict[str, Any] = {"task_id": task_id, "scene": scene, "summary": summary}
    item.update(extra)
    return item


# ---------------- tokenize ----------------


def test_tokenize_chinese_uses_char_bigrams() -> None:
    assert tokenize("会议纪要") == ["会议", "议纪", "纪要"]


def test_tokenize_single_chinese_char_kept() -> None:
    assert tokenize("会") == ["会"]


def test_tokenize_mixed_text_splits_ascii_and_cjk() -> None:
    assert tokenize("AI 复盘Meeting_2") == ["ai", "复盘", "meeting", "2"]


def test_tokenize_empty_and_punctuation_only() -> None:
    assert tokenize(None) == []
    assert tokenize("") == []
    assert tokenize("，。！？ -- ") == []


# ---------------- BM25 ranking ----------------


def test_bm25_ranks_more_relevant_material_first() -> None:
    index = MaterialIndex().build(
        [
            _item(1, summary="会议纪要 会议纪要 会议纪要"),
            _item(2, summary="会议纪要 其他内容"),
            _item(3, summary="天气 午餐"),
        ]
    )

    hits = index.search("会议纪要")

    assert [hit.task_id for hit in hits] == [1, 2]
    assert isinstance(hits[0], SearchHit)
    assert hits[0].scene == "meeting"
    assert hits[0].score > hits[1].score > 0


def test_english_terms_are_case_insensitive() -> None:
    index = MaterialIndex().build(
        [
            _item(1, summary="Deploy pipeline review"),
            _item(2, summary="Lunch menu"),
        ]
    )

    assert [hit.task_id for hit in index.search("DEPLOY")] == [1]
    assert [hit.task_id for hit in index.search("pipeline deploy")] == [1]
    assert index.search("nonexistent") == []


def test_keypoints_snippets_and_todos_are_searchable() -> None:
    index = MaterialIndex().build(
        [
            _item(
                9,
                summary="",
                keypoints=[{"title": "预算", "detail": "增加两成"}],
                snippets=[{"text": "客户提到延迟", "start": 0, "end": 6}],
                todos=[{"action": "发送周报", "owner": "张三", "deadline": "周五", "done": False}],
            )
        ]
    )

    assert [hit.task_id for hit in index.search("增加两成")] == [9]
    assert [hit.task_id for hit in index.search("延迟")] == [9]
    assert [hit.task_id for hit in index.search("张三")] == [9]


# ---------------- filters / limits ----------------


def test_scene_filter_only_returns_same_scene() -> None:
    index = MaterialIndex().build(
        [
            _item(1, scene="meeting", summary="周报 复盘"),
            _item(2, scene="study", summary="周报 复盘"),
        ]
    )

    hits = index.search("周报", scene="study")

    assert [hit.task_id for hit in hits] == [2]
    assert all(hit.scene == "study" for hit in hits)


def test_limit_bounds() -> None:
    index = MaterialIndex().build(
        [_item(task_id, summary="周报 复盘") for task_id in (1, 2, 3)]
    )

    assert [hit.task_id for hit in index.search("周报", limit=1)] == [1]
    assert len(index.search("周报", limit=2)) == 2
    assert len(index.search("周报", limit=99)) == 3
    assert index.search("周报", limit=0) == []
    assert index.search("周报", limit=-3) == []


def test_empty_index_and_empty_query_return_no_hits() -> None:
    empty = MaterialIndex()
    assert empty.size == 0
    assert empty.search("周报") == []

    index = MaterialIndex().build([_item(1, summary="周报 复盘")])
    assert index.search("") == []
    assert index.search("   ") == []
    assert index.search("，。！") == []


# ---------------- dedup / transcript boundary ----------------


def test_duplicate_task_id_is_deduplicated_last_wins() -> None:
    index = MaterialIndex().build(
        [
            _item(7, summary="苹果 香蕉"),
            _item(7, summary="火车 飞机"),
        ]
    )

    assert index.size == 1
    assert [hit.task_id for hit in index.search("火车")] == [7]
    assert index.search("苹果") == []


def test_transcript_is_never_indexed() -> None:
    index = MaterialIndex().build(
        [_item(5, summary="公开内容", transcript="秘密原文 请不要被检索")]
    )

    assert index.size == 1
    assert index.search("秘密") == []
    assert index.search("不要被检索") == []
    assert [hit.task_id for hit in index.search("公开内容")] == [5]


def test_duplicate_after_build_replaces_index_state() -> None:
    index = MaterialIndex()
    index.build([_item(1, summary="周报 复盘")])
    index.build([_item(2, summary="预算 复盘")])

    assert index.size == 1
    assert [hit.task_id for hit in index.search("预算")] == [2]
    assert index.search("周报") == []