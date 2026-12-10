"""SQLite 三表：列白名单（无正文字段）、幂等唯一键、状态机时间戳、step/meta。"""

from __future__ import annotations

import sqlite3

import pytest

from app.orchestrator.store import Store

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