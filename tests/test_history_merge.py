"""P1a：回答历史 + 两条回答合并（HTTP 契约 + 纯合并语义）。

只动新增路径：``GET /api/v1/sessions`` 与 ``POST /api/v1/sessions/merge``；
单材料/多选受理、读取、重试的既有断言在 ``test_sessions_api.py`` / ``test_multi_sessions.py``。
"""

from __future__ import annotations

import json

import pytest

from app.config import reset_settings_cache
from app.orchestrator.store import Store
from session_api_helpers import (
    TOKEN,
    USER,
    done_loader,
    headers,
    post_session,
    running_api,
)

A_ID = "a" * 32
B_ID = "b" * 32
C_ID = "c" * 32

ARTIFACT_A = {
    "summary": "回答 A：预算与客户反馈。",
    "action_items": [
        {"id": "a1", "who": "张三", "what": "提交预算初稿", "when": "周五",
         "source_turn": 1, "source_task_id": "951", "confidence": 0.9},
        {"id": "a2", "who": "李四", "what": "整理客户反馈", "when": "周一",
         "source_turn": 2, "source_task_id": "951", "confidence": 0.8},
        {"id": "a3", "who": None, "what": "补充材料", "when": None,
         "source_turn": 1, "source_task_id": "951", "confidence": 0.5},
    ],
    "notes": ["note A"],
    "sources": [{"task_id": 951, "turn": 1, "quote": "预算周五前给"}],
}

ARTIFACT_B = {
    "summary": "回答 B：同一件事的另一种说法。",
    "action_items": [
        {"id": "b1", "who": "王五", "what": "提交预算初稿", "when": "周五",
         "source_turn": 1, "source_task_id": "949", "confidence": 0.7},
        {"id": "b2", "who": "李四", "what": "整理客户反馈", "when": "周二",
         "source_turn": 2, "source_task_id": "949", "confidence": 0.6},
        {"id": "b3", "who": "李四", "what": "整理客户反馈", "when": "周一",
         "source_turn": 2, "source_task_id": "949", "confidence": 0.6},
        {"id": "b4", "who": "赵六", "what": "新事项", "when": None,
         "source_turn": 3, "source_task_id": "949", "confidence": 0.4},
    ],
    "notes": ["note B", "note A"],
    "sources": [{"task_id": 949, "turn": 2, "quote": "客户反馈要整理"}],
}


@pytest.fixture(autouse=True)
def _service_token(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    reset_settings_cache()


def artifact_runner(store: Store, artifacts: dict[str, dict]):
    """按会话的 task_id 选择产物；``fail`` 项直接把会话推到 failed。"""

    def run(session_id: str) -> None:
        store.mark_running(session_id)
        session = store.get_session(session_id)
        key = str(session["task_id"])
        if artifacts.get(key) == "fail":
            store.finish(session_id, "failed", "TIMEOUT")
            return
        artifact = artifacts.get(key) or {
            "summary": f"回答 {key}",
            "action_items": [],
            "notes": [],
        }
        store.set_meta(session_id, "artifact", json.dumps(artifact, ensure_ascii=False))
        store.finish(session_id, "succeeded")

    return run


def post_merge(client, ids, *, user_id=USER, question=None):
    body = {"user_id": user_id, "session_ids": list(ids)}
    if question is not None:
        body["question"] = question
    return client.post("/api/v1/sessions/merge", json=body, headers=headers(user_id))


def make_sessions(tmp_path, artifacts: dict[str, dict], tasks=("951", "949")):
    store = Store(tmp_path / "agent.db")
    client_ctx = running_api(store, artifact_runner(store, artifacts), done_loader())
    return store, client_ctx


# ---------------------------------------------------------------- 回答历史


def test_history_lists_only_terminal_sessions_with_contract_fields(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    artifacts = {"951": ARTIFACT_A, "949": ARTIFACT_B, "926": "fail"}
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_session(client, task_id=951, goal="action_items").json()["session_id"]
        second = post_session(client, task_id=949, goal="weekly").json()["session_id"]
        failed = post_session(client, task_id=926, goal="action_items").json()["session_id"]
        listing = client.get("/api/v1/sessions?limit=20", headers=headers())
        other_user = client.get("/api/v1/sessions?limit=20", headers=headers(USER + 1))

    assert listing.status_code == 200, listing.text
    items = listing.json()["items"]
    assert {item["session_id"] for item in items} == {first, second, failed}
    for item in items:
        assert set(item) == {
            "session_id", "goal", "status", "source_task_ids",
            "created_at", "summary", "has_action_items",
        }
        assert "reason" not in item and "transcript" not in item
    by_id = {item["session_id"]: item for item in items}
    assert by_id[first]["summary"] == ARTIFACT_A["summary"]
    assert by_id[first]["has_action_items"] is True
    assert by_id[first]["source_task_ids"] == [951]
    assert by_id[second]["goal"] == "weekly"
    assert by_id[failed]["status"] == "failed"
    assert by_id[failed]["summary"] == ""
    assert by_id[failed]["has_action_items"] is False
    assert other_user.json()["items"] == []


def test_history_summary_is_truncated_to_120_chars(tmp_path) -> None:
    long_summary = "字" * 300
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"951": {
        "summary": long_summary, "action_items": [], "notes": []
    }}), done_loader()) as client:
        post_session(client)
        item = client.get("/api/v1/sessions?limit=20", headers=headers()).json()["items"][0]

    assert len(item["summary"]) <= 120
    assert item["summary"].endswith("…")


def test_history_limit_is_validated_and_supports_limit_one(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"951": ARTIFACT_A, "949": ARTIFACT_B}),
                     done_loader()) as client:
        post_session(client, task_id=951)
        post_session(client, task_id=949)
        one = client.get("/api/v1/sessions?limit=1", headers=headers())
        zero = client.get("/api/v1/sessions?limit=0", headers=headers())
        too_many = client.get("/api/v1/sessions?limit=21", headers=headers())

    assert len(one.json()["items"]) == 1
    assert (zero.status_code, zero.json()["code"]) == (400, "INVALID_PARAM")
    assert (too_many.status_code, too_many.json()["code"]) == (400, "INVALID_PARAM")


# ---------------------------------------------------------------- 合并：成功与语义


def test_merge_two_succeeded_sessions_marks_conflicts_and_keeps_both_sources(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    artifacts = {"951": ARTIFACT_A, "949": ARTIFACT_B}
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_session(client, task_id=951, goal="action_items").json()["session_id"]
        second = post_session(client, task_id=949, goal="action_items").json()["session_id"]
        merged = post_merge(client, [first, second])

    assert merged.status_code == 200, merged.text
    payload = merged.json()
    assert set(payload) == {"summary", "action_items", "sources", "notes", "stats"}
    assert payload["summary"] == "回答 A：预算与客户反馈。\n\n回答 B：同一件事的另一种说法。"

    items = payload["action_items"]
    by_what = {}
    for item in items:
        by_what.setdefault(item["what"], []).append(item)
        assert set(item) == {
            "id", "who", "what", "when", "source_turn",
            "source_task_id", "confidence", "conflict",
            "evidence", "time_position", "owner_status", "priority",
            "dependency", "risk", "confirmation",
        }
        # P1b：旧产物没有这些字段 → 证据/优先级等 null，确认状态恒 pending。
        assert item["evidence"] is None
        assert item["owner_status"] is None
        assert item["confirmation"] == "pending"
    assert [item["id"] for item in by_what["提交预算初稿"]] == ["a1", "b1"]
    assert all(item["conflict"] is True for item in by_what["提交预算初稿"])
    assert [item["id"] for item in by_what["整理客户反馈"]] == ["a2", "b2"]
    assert all(item["conflict"] is True for item in by_what["整理客户反馈"])
    assert by_what["补充材料"][0]["conflict"] is False
    assert by_what["新事项"][0]["conflict"] is False
    assert len(items) == 6  # b3 与 a2 完全同 who+what+when → 去重
    assert all(isinstance(item["source_task_id"], str) for item in items)  # 与既有 payload 同口径

    assert payload["stats"] == {
        "sessions": 2, "action_items": 6, "conflicts": 4, "sources": 2,
    }
    assert {source["task_id"] for source in payload["sources"]} == {951, 949}
    assert "note A" in payload["notes"] and "note B" in payload["notes"]
    assert any("冲突" in note for note in payload["notes"])


def test_merge_preserves_p1b_fields_and_keeps_conflict(tmp_path) -> None:
    """P1b：合并白名单同样保留证据/负责人状态等字段，冲突仍标 conflict。"""
    store = Store(tmp_path / "agent.db")
    artifacts = {
        "951": {
            "summary": "A",
            "action_items": [
                {"id": "a1", "who": "张三", "what": "提交预算", "when": "周五",
                 "source_turn": 1, "source_task_id": "951", "confidence": 0.9,
                 "evidence": "张三说周五前提交预算", "time_position": "第 3 行",
                 "owner_status": "explicit", "priority": "high",
                 "dependency": "等附件确认", "risk": "预算未定稿",
                 "confirmation": "confirmed"},
            ],
            "notes": [],
        },
        "949": {
            "summary": "B",
            "action_items": [
                {"id": "b1", "who": "王五", "what": "提交预算", "when": "周五",
                 "source_turn": 2, "source_task_id": "949", "confidence": 0.8,
                 "evidence": "王五周五前提交预算", "time_position": "00:12",
                 "owner_status": "explicit", "priority": "medium",
                 "dependency": None, "risk": None, "confirmation": "confirmed"},
            ],
            "notes": [],
        },
    }
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_session(client, task_id=951, goal="action_items").json()["session_id"]
        second = post_session(client, task_id=949, goal="action_items").json()["session_id"]
        merged = post_merge(client, [first, second])

    assert merged.status_code == 200, merged.text
    items = merged.json()["action_items"]
    assert len(items) == 2
    assert all(item["conflict"] is True for item in items)
    assert {item["evidence"] for item in items} == {
        "张三说周五前提交预算", "王五周五前提交预算",
    }
    assert {item["time_position"] for item in items} == {"第 3 行", "00:12"}
    assert {item["priority"] for item in items} == {"high", "medium"}
    assert {item["dependency"] for item in items} == {"等附件确认", None}
    assert all(item["confirmation"] == "pending" for item in items)


def test_merge_marks_conflict_when_same_action_uses_different_verb(tmp_path) -> None:
    """真实数据里同一件事常被写成「提交/提供 + 同一宾语」：按动作核心判冲突。"""
    store = Store(tmp_path / "agent.db")
    artifacts = {
        "951": {
            "summary": "A",
            "action_items": [
                {"id": "a1", "who": "王五", "what": "提交直播预告文案", "when": "周五前",
                 "source_turn": 1, "source_task_id": "951"},
            ],
            "notes": [],
        },
        "949": {
            "summary": "B",
            "action_items": [
                {"id": "b1", "who": "张三", "what": "提供直播预告文案", "when": "周五前",
                 "source_turn": 1, "source_task_id": "949"},
            ],
            "notes": [],
        },
    }
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_session(client, task_id=951).json()["session_id"]
        second = post_session(client, task_id=949).json()["session_id"]
        payload = post_merge(client, [first, second]).json()

    assert len(payload["action_items"]) == 2
    assert all(item["conflict"] is True for item in payload["action_items"])
    assert payload["stats"]["conflicts"] == 2


def test_merge_single_material_answers_synthesizes_sources_from_task_ids(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    artifacts = {
        "951": {"summary": "A", "action_items": [], "notes": []},
        "949": {"summary": "B", "action_items": [], "notes": []},
    }
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_session(client, task_id=951).json()["session_id"]
        second = post_session(client, task_id=949).json()["session_id"]
        payload = post_merge(client, [first, second]).json()

    assert [source["task_id"] for source in payload["sources"]] == [951, 949]
    assert all(source["turn"] is None for source in payload["sources"])


def test_merge_accepts_optional_question_and_returns_no_store(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"951": ARTIFACT_A, "949": ARTIFACT_B}),
                     done_loader()) as client:
        first = post_session(client, task_id=951).json()["session_id"]
        second = post_session(client, task_id=949).json()["session_id"]
        response = post_merge(client, [first, second], question="共同点？")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"


# ---------------------------------------------------------------- 合并：4xx 矩阵


def test_merge_rejects_wrong_cardinality_shape_and_duplicates(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"951": ARTIFACT_A}), done_loader()) as client:
        session_id = post_session(client).json()["session_id"]
        bad = [
            [],
            [session_id],
            [session_id, session_id],
            [session_id, "not-a-session"],
            [session_id, A_ID, B_ID],
        ]
        responses = [post_merge(client, ids) for ids in bad]
        unknown = post_merge(client, [session_id, "0" * 32])

    for response in responses:
        assert (response.status_code, response.json()["code"]) == (400, "INVALID_PARAM"), response.text
    # 形状合法但不存在：404（不把"不存在"伪装成参数错误）
    assert (unknown.status_code, unknown.json()["code"]) == (404, "SESSION_NOT_FOUND")


def test_merge_rejects_unfinished_unknown_and_cross_user_sessions(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    artifacts = {"951": ARTIFACT_A, "949": ARTIFACT_B, "926": "fail"}
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_session(client, task_id=951).json()["session_id"]
        second = post_session(client, task_id=949).json()["session_id"]
        failed = post_session(client, task_id=926).json()["session_id"]
        unfinished = post_merge(client, [first, failed])
        unknown = post_merge(client, [first, "0" * 32])
        cross_user = post_merge(client, [first, second], user_id=USER + 1)

    assert (unfinished.status_code, unfinished.json()["code"]) == (409, "SESSION_NOT_SUCCEEDED")
    assert (unknown.status_code, unknown.json()["code"]) == (404, "SESSION_NOT_FOUND")
    assert (cross_user.status_code, cross_user.json()["code"]) == (404, "SESSION_NOT_FOUND")


def test_merge_rejects_user_id_mismatch_and_overlong_question(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"951": ARTIFACT_A, "949": ARTIFACT_B}),
                     done_loader()) as client:
        first = post_session(client, task_id=951).json()["session_id"]
        second = post_session(client, task_id=949).json()["session_id"]
        mismatch = client.post(
            "/api/v1/sessions/merge",
            json={"user_id": USER + 1, "session_ids": [first, second]},
            headers=headers(),
        )
        too_long = post_merge(client, [first, second], question="问" * 501)

    assert (mismatch.status_code, mismatch.json()["code"]) == (400, "INVALID_PARAM")
    assert (too_long.status_code, too_long.json()["code"]) == (400, "INVALID_PARAM")


# ---------------------------------------------------------------- 红线：只读不写回


def test_merge_path_never_touches_candidates_or_todos() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for name in ("merge.py", "session_service.py", "sessions.py"):
        text = (root / "app" / "orchestrator" / name).read_text(encoding="utf-8") \
            if name != "sessions.py" else (root / "app" / "api" / name).read_text(encoding="utf-8")
        assert "/internal/agent/candidates" not in text
        assert "/internal/agent/todos" not in text