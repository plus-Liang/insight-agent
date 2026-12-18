"""P1a：回答历史 + 两条回答合并（HTTP 契约 + 纯合并语义）。

只动新增路径：``GET /api/v1/sessions`` 与 ``POST /api/v1/sessions/merge``；
受理/读取/重试的既有断言在 ``test_sessions_api.py`` / ``test_sessions_lifecycle.py``。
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
    post_ask,
    running_api,
)

A_ID = "a" * 32
B_ID = "b" * 32
C_ID = "c" * 32

ARTIFACT_A = {
    "summary": "回答 A：预算与客户反馈。",
    "notes": ["note A"],
    "sources": [{"task_id": 951, "turn": 1, "quote": "预算周五前给"}],
}

ARTIFACT_B = {
    "summary": "回答 B：同一件事的另一种说法。",
    "notes": ["note B", "note A"],
    "sources": [{"task_id": 949, "turn": 2, "quote": "客户反馈要整理"}],
}


@pytest.fixture(autouse=True)
def _service_token(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    reset_settings_cache()


def artifact_runner(store: Store, artifacts: dict[str, dict]):
    """按会话的问题选择产物；``fail`` 项直接把会话推到 failed。"""

    def run(session_id: str) -> None:
        store.mark_running(session_id)
        question = str(store.get_meta(session_id, "question") or "")
        if artifacts.get(question) == "fail":
            store.finish(session_id, "failed", "TIMEOUT")
            return
        artifact = artifacts.get(question) or {
            "summary": f"回答 {question}",
            "notes": [],
            "sources": [],
        }
        store.set_meta(session_id, "artifact", json.dumps(artifact, ensure_ascii=False))
        store.finish(session_id, "succeeded")

    return run


def post_merge(client, ids, *, user_id=USER, question=None):
    body = {"user_id": user_id, "session_ids": list(ids)}
    if question is not None:
        body["question"] = question
    return client.post("/api/v1/sessions/merge", json=body, headers=headers(user_id))


# ---------------------------------------------------------------- 回答历史


def test_history_lists_only_terminal_sessions_with_contract_fields(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    artifacts = {"A 的问题": ARTIFACT_A, "B 的问题": ARTIFACT_B, "失败的问题": "fail"}
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_ask(client, question="A 的问题", material_ids=[951]).json()["session_id"]
        second = post_ask(client, question="B 的问题", material_ids=[949]).json()["session_id"]
        failed = post_ask(client, question="失败的问题", material_ids=[926]).json()["session_id"]
        listing = client.get("/api/v1/sessions?limit=20", headers=headers())
        other_user = client.get("/api/v1/sessions?limit=20", headers=headers(USER + 1))

    assert listing.status_code == 200, listing.text
    items = listing.json()["items"]
    assert {item["session_id"] for item in items} == {first, second, failed}
    for item in items:
        assert set(item) == {
            "session_id", "goal", "status", "source_task_ids",
            "created_at", "summary",
        }
        assert "reason" not in item and "transcript" not in item
    by_id = {item["session_id"]: item for item in items}
    assert by_id[first]["summary"] == ARTIFACT_A["summary"]
    assert by_id[first]["source_task_ids"] == [951]
    assert by_id[second]["goal"] == "ask"
    assert by_id[failed]["status"] == "failed"
    assert by_id[failed]["summary"] == ""
    assert other_user.json()["items"] == []


def test_history_summary_is_truncated_to_120_chars(tmp_path) -> None:
    long_summary = "字" * 300
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"问题": {
        "summary": long_summary, "notes": [], "sources": []
    }}), done_loader()) as client:
        post_ask(client, question="问题", material_ids=[951])
        item = client.get("/api/v1/sessions?limit=20", headers=headers()).json()["items"][0]

    assert len(item["summary"]) <= 120
    assert item["summary"].endswith("…")


def test_history_limit_is_validated_and_supports_limit_one(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"A 的问题": ARTIFACT_A, "B 的问题": ARTIFACT_B}),
                     done_loader()) as client:
        post_ask(client, question="A 的问题", material_ids=[951])
        post_ask(client, question="B 的问题", material_ids=[949])
        one = client.get("/api/v1/sessions?limit=1", headers=headers())
        zero = client.get("/api/v1/sessions?limit=0", headers=headers())
        too_many = client.get("/api/v1/sessions?limit=21", headers=headers())

    assert len(one.json()["items"]) == 1
    assert (zero.status_code, zero.json()["code"]) == (400, "INVALID_PARAM")
    assert (too_many.status_code, too_many.json()["code"]) == (400, "INVALID_PARAM")


def test_history_keeps_sources_of_auto_retrieved_sessions(tmp_path) -> None:
    """自动检索会话的键里没有材料 id：来源仍要按 artifact.sources 派生出来。"""
    store = Store(tmp_path / "agent.db")
    auto_artifact = {
        "summary": "自动检索到的回答。",
        "notes": [],
        "sources": [{"task_id": 965, "turn": None, "quote": "自动检索"}],
    }
    with running_api(store, artifact_runner(store, {"问题": auto_artifact}), done_loader()) as client:
        session_id = post_ask(client, question="问题").json()["session_id"]
        item = client.get("/api/v1/sessions?limit=20", headers=headers()).json()["items"][0]

    assert item["session_id"] == session_id
    assert item["source_task_ids"] == [965]


# ---------------------------------------------------------------- 合并：成功与语义


def test_merge_two_succeeded_sessions_keeps_both_summaries_and_sources(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    artifacts = {"A 的问题": ARTIFACT_A, "B 的问题": ARTIFACT_B}
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_ask(client, question="A 的问题", material_ids=[951]).json()["session_id"]
        second = post_ask(client, question="B 的问题", material_ids=[949]).json()["session_id"]
        merged = post_merge(client, [first, second])

    assert merged.status_code == 200, merged.text
    payload = merged.json()
    assert set(payload) == {"summary", "sources", "notes", "stats"}
    assert "action_items" not in payload
    assert payload["summary"] == "回答 A：预算与客户反馈。\n\n回答 B：同一件事的另一种说法。"
    assert payload["sources"] == [
        {"task_id": 951, "turn": 1, "quote": "预算周五前给"},
        {"task_id": 949, "turn": 2, "quote": "客户反馈要整理"},
    ]
    assert payload["notes"] == ["note A", "note B"]
    assert payload["stats"] == {"sessions": 2, "sources": 2}


def test_merge_dedupes_identical_sources(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    shared = {"summary": "S", "notes": [], "sources": [{"task_id": 951, "turn": 1, "quote": "q"}]}
    with running_api(store, artifact_runner(store, {"A": shared, "B": shared}), done_loader()) as client:
        first = post_ask(client, question="A", material_ids=[951]).json()["session_id"]
        second = post_ask(client, question="B", material_ids=[951]).json()["session_id"]
        payload = post_merge(client, [first, second]).json()

    assert payload["sources"] == [{"task_id": 951, "turn": 1, "quote": "q"}]
    assert payload["stats"]["sources"] == 1


def test_merge_synthesizes_sources_from_material_ids(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    artifacts = {
        "A": {"summary": "A", "notes": [], "sources": []},
        "B": {"summary": "B", "notes": [], "sources": []},
    }
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_ask(client, question="A", material_ids=[951]).json()["session_id"]
        second = post_ask(client, question="B", material_ids=[949]).json()["session_id"]
        payload = post_merge(client, [first, second]).json()

    assert [source["task_id"] for source in payload["sources"]] == [951, 949]
    assert all(source["turn"] is None for source in payload["sources"])


def test_merge_accepts_optional_question_and_returns_no_store(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"A": ARTIFACT_A, "B": ARTIFACT_B}),
                     done_loader()) as client:
        first = post_ask(client, question="A", material_ids=[951]).json()["session_id"]
        second = post_ask(client, question="B", material_ids=[949]).json()["session_id"]
        response = post_merge(client, [first, second], question="共同点？")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"


# ---------------------------------------------------------------- 合并：4xx 矩阵


def test_merge_rejects_wrong_cardinality_shape_and_duplicates(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"A": ARTIFACT_A}), done_loader()) as client:
        session_id = post_ask(client, question="A", material_ids=[951]).json()["session_id"]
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
    artifacts = {"A": ARTIFACT_A, "B": ARTIFACT_B, "失败": "fail"}
    with running_api(store, artifact_runner(store, artifacts), done_loader()) as client:
        first = post_ask(client, question="A", material_ids=[951]).json()["session_id"]
        second = post_ask(client, question="B", material_ids=[949]).json()["session_id"]
        failed = post_ask(client, question="失败", material_ids=[926]).json()["session_id"]
        unfinished = post_merge(client, [first, failed])
        unknown = post_merge(client, [first, "0" * 32])
        cross_user = post_merge(client, [first, second], user_id=USER + 1)

    assert (unfinished.status_code, unfinished.json()["code"]) == (409, "SESSION_NOT_SUCCEEDED")
    assert (unknown.status_code, unknown.json()["code"]) == (404, "SESSION_NOT_FOUND")
    assert (cross_user.status_code, cross_user.json()["code"]) == (404, "SESSION_NOT_FOUND")


def test_merge_rejects_user_id_mismatch_and_overlong_question(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, artifact_runner(store, {"A": ARTIFACT_A, "B": ARTIFACT_B}),
                     done_loader()) as client:
        first = post_ask(client, question="A", material_ids=[951]).json()["session_id"]
        second = post_ask(client, question="B", material_ids=[949]).json()["session_id"]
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
