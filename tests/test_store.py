"""SQLite 三表：列白名单（无正文字段）、幂等唯一键（含 attempt）、状态机时间戳、step/meta。"""

from __future__ import annotations

import sqlite3

import pytest

from app.orchestrator.store import IDEMPOTENCY_INDEX, Store

FORBIDDEN_COLUMN_HINTS = ("transcript", "summary", "content", "text", "body", "prompt", "message")


def _columns(db_path, table: str) -> list[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [row[1] for row in rows]


def test_init_creates_exactly_three_tables_with_whitelisted_columns(tmp_path) -> None:
    db_path = tmp_path / "agent.db"
    store = Store(db_path)
    store.init()

    with sqlite3.connect(db_path) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"session", "step", "run_meta"}

    expected = {
        "session": [
            "id",
            "user_id",
            "task_id",
            "goal",
            "attempt",  # P6-Agent 页：失败重试计数
            "status",
            "error_code",
            "started_at",
            "finished_at",
            "created_at",
        ],
        "step": ["session_id", "step_no", "tool", "status", "latency_ms", "tokens", "error_code"],
        "run_meta": ["session_id", "key", "value"],
    }
    for table, columns in expected.items():
        assert _columns(db_path, table) == columns
        for column in columns:
            assert not any(hint in column.lower() for hint in FORBIDDEN_COLUMN_HINTS), f"{table}.{column}"


def test_create_session_is_idempotent_on_user_task_goal(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    first, created_first = store.create_session("s1", "u1", "t1", "action_items")
    second, created_second = store.create_session("s2", "u1", "t1", "action_items")

    assert created_first is True
    assert created_second is False
    assert first["id"] == second["id"] == "s1"
    assert first["status"] == "queued"
    assert first["created_at"].endswith("Z")
    assert len(store.list_steps("s1")) == 0

    other = store.find_by_key("u1", "t1", "weekly")
    assert other is None


def test_state_machine_queued_running_succeeded(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    store.create_session("s1", "u1", "t1", "action_items")

    store.mark_running("s1")
    running = store.get_session("s1")
    assert running["status"] == "running"
    assert running["started_at"].endswith("Z")
    assert running["finished_at"] is None

    store.finish("s1", "succeeded")
    done = store.get_session("s1")
    assert done["status"] == "succeeded"
    assert done["error_code"] is None
    assert done["finished_at"].endswith("Z")

    with pytest.raises(RuntimeError):
        store.finish("s1", "succeeded")


def test_state_machine_failure_records_error_code(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    store.create_session("s1", "u1", "t1", "action_items")
    store.mark_running("s1")
    store.finish("s1", "failed", "TIMEOUT")

    row = store.get_session("s1")
    assert (row["status"], row["error_code"]) == ("failed", "TIMEOUT")


def test_mark_running_requires_queued(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    store.create_session("s1", "u1", "t1", "action_items")
    store.mark_running("s1")
    with pytest.raises(RuntimeError):
        store.mark_running("s1")


def test_steps_and_meta_roundtrip(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    store.create_session("s1", "u1", "t1", "action_items")
    store.add_step("s1", 2, "extract_actions", "succeeded", 12, 321)
    store.add_step("s1", 1, "get_material", "succeeded", 3, 0)

    steps = store.list_steps("s1")
    assert [step["step_no"] for step in steps] == [1, 2]
    assert steps[1]["tokens"] == 321

    store.set_meta("s1", "llm_calls", "1")
    store.set_meta("s1", "llm_calls", "2")
    store.set_meta("s1", "artifact", {"summary": "s"})
    assert store.get_meta("s1", "llm_calls") == "2"
    assert store.list_meta("s1")["artifact"] == '{"summary": "s"}'


# ---------------------------------------------------------------- P6-Agent 页：attempt


def _old_schema(path) -> None:
    """P5 的老库形状：没有 attempt 列，唯一索引是三键。"""
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, task_id TEXT NOT NULL,
                goal TEXT NOT NULL, status TEXT NOT NULL, error_code TEXT,
                started_at TEXT, finished_at TEXT, created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX session_idempotency ON session (user_id, task_id, goal);
            INSERT INTO session (id, user_id, task_id, goal, status, created_at)
                VALUES ('old1', 'u1', 't1', 'action_items', 'queued', '2026-01-01T00:00:00Z');
            """
        )


def test_old_database_is_migrated_in_place_without_losing_rows(tmp_path) -> None:
    db_path = tmp_path / "agent.db"
    _old_schema(db_path)
    store = Store(db_path)
    store.init()  # 幂等迁移：补 attempt 列 + 重建唯一索引

    assert "attempt" in _columns(db_path, "session")
    old = store.get_session("old1")
    assert (old["status"], old["attempt"]) == ("queued", 1)  # 存量行默认 1，不丢

    with sqlite3.connect(db_path) as conn:
        index_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (IDEMPOTENCY_INDEX,),
        ).fetchone()
    assert index_sql and "attempt" in index_sql[0]

    # 老库升级后仍可写 attempt=2（旧三键索引已移除，不挡重试）
    store.mark_running("old1")
    store.finish("old1", "failed", "TIMEOUT")
    assert store.next_attempt("u1", "t1", "action_items") == 2
    new_session, created = store.create_session("s2", "u1", "t1", "action_items", attempt=2)
    assert created is True
    assert new_session["attempt"] == 2

    # 同 (user,task,goal,attempt) 幂等
    again, created_again = store.create_session("s3", "u1", "t1", "action_items", attempt=2)
    assert created_again is False and again["id"] == "s2"

    store.init()  # 二次 init 不报错、不重复迁移
    assert store.get_session("old1")["attempt"] == 1


def test_attempt_helpers_pick_latest_and_count_active(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    assert store.latest_by_key("u1", "t1", "action_items") is None
    assert store.next_attempt("u1", "t1", "action_items") == 1
    assert store.first_active_session() is None

    store.create_session("s1", "u1", "t1", "action_items")
    active = store.first_active_session()
    assert (active["id"], active["status"]) == ("s1", "queued")

    store.mark_running("s1")
    store.finish("s1", "failed", "TOOL_FAILED")
    store.create_session("s2", "u1", "t1", "action_items", attempt=2)
    assert store.latest_by_key("u1", "t1", "action_items")["id"] == "s2"
    assert store.next_attempt("u1", "t1", "action_items") == 3
    assert store.first_active_session()["id"] == "s2"


def test_attempt_must_be_positive(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    with pytest.raises(ValueError):
        store.create_session("s1", "u1", "t1", "action_items", attempt=0)


# ---------------------------------------------------------------- t9/R1：孤儿回收


def test_reclaim_active_marks_only_active_rows_and_is_idempotent(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    store.create_session("queued1", "u1", "t1", "action_items")
    store.create_session("running1", "u1", "t2", "action_items")
    store.mark_running("running1")
    store.create_session("done1", "u1", "t3", "action_items")
    store.mark_running("done1")
    store.finish("done1", "succeeded")

    assert store.reclaim_active("TIMEOUT") == 2

    queued_row = store.get_session("queued1")
    running_row = store.get_session("running1")
    done_row = store.get_session("done1")
    for row in (queued_row, running_row):
        assert (row["status"], row["error_code"]) == ("failed", "TIMEOUT")
        assert row["finished_at"].endswith("Z")
    # 已终态的行原样保留（含 error_code=None 的成功行）
    assert (done_row["status"], done_row["error_code"]) == ("succeeded", None)
    assert store.first_active_session() is None

    # 幂等：没有 active 行时再调用返回 0，且不改写 finished_at
    finished_at = running_row["finished_at"]
    assert store.reclaim_active("TIMEOUT") == 0
    assert store.get_session("running1")["finished_at"] == finished_at