"""SQLite 运行元数据仓储：只有 3 张表，**没有任何正文列**。

表结构（P5-C4 写死）：
- ``session(id, user_id, task_id, goal, status, error_code, started_at, finished_at, created_at)``
- ``step(session_id, step_no, tool, status, latency_ms, tokens, error_code)``
- ``run_meta(session_id, key, value)``

幂等键 ``(user_id, task_id, goal)`` 由唯一索引兜底：同键第二次 run 必然读到同一 session。
``run_meta`` 只放运行元数据与经 schema 校验后的产物 JSON（产物是 B 的输出，不是材料正文）。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS session (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    goal        TEXT NOT NULL,
    status      TEXT NOT NULL,
    error_code  TEXT,
    started_at  TEXT,
    finished_at TEXT,
    created_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS session_idempotency
    ON session (user_id, task_id, goal);
CREATE TABLE IF NOT EXISTS step (
    session_id TEXT NOT NULL,
    step_no    INTEGER NOT NULL,
    tool       TEXT NOT NULL,
    status     TEXT NOT NULL,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    tokens     INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    PRIMARY KEY (session_id, step_no)
);
CREATE TABLE IF NOT EXISTS run_meta (
    session_id TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT,
    PRIMARY KEY (session_id, key)
);
"""

TERMINAL_STATUSES = ("succeeded", "failed")


def utc_now_iso() -> str:
    """UTC ISO-8601（秒精度），用于 started_at/finished_at/created_at。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    """SQLite 仓储；每次操作独立连接，避免跨线程复用连接。"""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    # ---------------- session ----------------

    def create_session(self, session_id: str, user_id: str, task_id: str, goal: str) -> tuple[dict[str, Any], bool]:
        """幂等创建：返回 ``(session, created)``；同键已存在时 created=False。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO session (id, user_id, task_id, goal, status, created_at) "
                "VALUES (?, ?, ?, ?, 'queued', ?)",
                (session_id, user_id, task_id, goal, utc_now_iso()),
            )
            created = cursor.rowcount == 1
        session = self.find_by_key(user_id, task_id, goal)
        if session is None:  # pragma: no cover - INSERT OR IGNORE 后必然可读
            raise RuntimeError("session row missing after insert")
        return session, created

    def find_by_key(self, user_id: str, task_id: str, goal: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM session WHERE user_id = ? AND task_id = ? AND goal = ?",
                (user_id, task_id, goal),
            ).fetchone()
        return dict(row) if row else None

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM session WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    def mark_running(self, session_id: str) -> None:
        """queued → running（同时写 started_at）。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE session SET status = 'running', started_at = ? "
                "WHERE id = ? AND status = 'queued'",
                (utc_now_iso(), session_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"illegal transition: session {session_id} is not queued")

    def finish(self, session_id: str, status: str, error_code: str | None = None) -> None:
        """running（或 queued）→ succeeded/failed（同时写 finished_at）。"""
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"invalid terminal status: {status}")
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE session SET status = ?, error_code = ?, finished_at = ? "
                "WHERE id = ? AND status IN ('queued', 'running')",
                (status, error_code, utc_now_iso(), session_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"illegal transition: session {session_id} is already terminal")

    # ---------------- step ----------------

    def add_step(
        self,
        session_id: str,
        step_no: int,
        tool: str,
        status: str,
        latency_ms: int,
        tokens: int,
        error_code: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO step (session_id, step_no, tool, status, latency_ms, tokens, error_code) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, step_no, tool, status, latency_ms, tokens, error_code),
            )

    def list_steps(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM step WHERE session_id = ? ORDER BY step_no",
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------------- run_meta ----------------

    def set_meta(self, session_id: str, key: str, value: Any) -> None:
        raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO run_meta (session_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(session_id, key) DO UPDATE SET value = excluded.value",
                (session_id, key, raw),
            )

    def get_meta(self, session_id: str, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM run_meta WHERE session_id = ? AND key = ?",
                (session_id, key),
            ).fetchone()
        return row["value"] if row else None

    def list_meta(self, session_id: str) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM run_meta WHERE session_id = ? ORDER BY key",
                (session_id,),
            ).fetchall()
        return {row["key"]: row["value"] for row in rows}