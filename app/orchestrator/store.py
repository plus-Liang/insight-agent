"""SQLite 运行元数据仓储：只有 3 张表，**没有任何正文列**。

表结构（P5-C4 写死；P6-Agent 页只给 session 增 ``attempt`` 一列）：
- ``session(id, user_id, task_id, goal, attempt, status, error_code, started_at, finished_at, created_at)``
- ``step(session_id, step_no, tool, status, latency_ms, tokens, error_code)``
- ``run_meta(session_id, key, value)``

幂等键 ``(user_id, task_id, goal, attempt)`` 由唯一索引兜底：同键第二次 run 必然读到同一 session。
``attempt`` 从 1 起，只由"失败后重试"递增（旧会话行原样保留，审计可查）。
``run_meta`` 只放运行元数据与经 schema 校验后的产物 JSON（产物是 B 的输出，不是材料正文）。

老库升级：``init()`` 幂等补 ``attempt`` 列（默认 1）并重建唯一索引，**不删任何旧行**。
进程重启/取消的兜底：``reclaim_active()`` 把遗留的 ``queued/running`` 行幂等标成 ``failed``
（t9/R1，由 ``SessionService.reclaim_orphans_at_startup()`` 在启动时调用）。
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
    attempt     INTEGER NOT NULL DEFAULT 1,
    status      TEXT NOT NULL,
    error_code  TEXT,
    started_at  TEXT,
    finished_at TEXT,
    last_used_at TEXT,
    created_at  TEXT NOT NULL
);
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

IDEMPOTENCY_INDEX = "session_attempt_idempotency"

TERMINAL_STATUSES = ("succeeded", "failed")
ACTIVE_STATUSES = ("queued", "running")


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
        """建表 + 幂等迁移（补 attempt 列、重建唯一索引；不删旧行）。"""
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(session)")}
            if "attempt" not in columns:
                # P6-Agent 页：老库（P5 三键唯一）无损升级，存量行 attempt=1
                conn.execute("ALTER TABLE session ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1")
            if "last_used_at" not in columns:
                # D-414：复用的会话不刷新 finished_at，需要独立的"最近使用"时间戳
                conn.execute("ALTER TABLE session ADD COLUMN last_used_at TEXT")
            conn.execute("DROP INDEX IF EXISTS session_idempotency")
            conn.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {IDEMPOTENCY_INDEX} "
                "ON session (user_id, task_id, goal, attempt)"
            )

    # ---------------- session ----------------

    def create_session(
        self,
        session_id: str,
        user_id: str,
        task_id: str,
        goal: str,
        *,
        attempt: int = 1,
    ) -> tuple[dict[str, Any], bool]:
        """幂等创建：返回 ``(session, created)``；同键（含 attempt）已存在时 created=False。"""
        if attempt < 1:
            raise ValueError(f"attempt must be >= 1, got {attempt}")
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO session (id, user_id, task_id, goal, attempt, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'queued', ?)",
                (session_id, user_id, task_id, goal, attempt, utc_now_iso()),
            )
            created = cursor.rowcount == 1
        session = self.find_by_key(user_id, task_id, goal, attempt=attempt)
        if session is None:  # pragma: no cover - INSERT OR IGNORE 后必然可读
            raise RuntimeError("session row missing after insert")
        return session, created

    def find_by_key(
        self, user_id: str, task_id: str, goal: str, *, attempt: int = 1
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM session WHERE user_id = ? AND task_id = ? AND goal = ? AND attempt = ?",
                (user_id, task_id, goal, attempt),
            ).fetchone()
        return dict(row) if row else None

    def latest_by_key(self, user_id: str, task_id: str, goal: str) -> dict[str, Any] | None:
        """同 (user,task,goal) 的**最新 attempt**（重试后 POST 同键应复用最新那次）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM session WHERE user_id = ? AND task_id = ? AND goal = ? "
                "ORDER BY attempt DESC, created_at DESC, id DESC LIMIT 1",
                (user_id, task_id, goal),
            ).fetchone()
        return dict(row) if row else None

    def next_attempt(self, user_id: str, task_id: str, goal: str) -> int:
        """下一次重试的 attempt 号（没有历史 → 1）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(attempt) AS max_attempt FROM session "
                "WHERE user_id = ? AND task_id = ? AND goal = ?",
                (user_id, task_id, goal),
            ).fetchone()
        current = row["max_attempt"] if row and row["max_attempt"] is not None else 0
        return int(current) + 1

    def list_sessions(self, user_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """当前用户的**终态**会话，按结束时间倒序（P1a 回答历史）。

        只取 ``succeeded/failed``：queued/running 不是"回答"，列出来只会让页面误点。
        失败行保留是为了让历史如实显示"这次没有完成"（merge 时仍会拒绝）。
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM session WHERE user_id = ? AND status IN ('succeeded', 'failed') "
                "ORDER BY COALESCE(last_used_at, finished_at, created_at) DESC, "
                "created_at DESC, id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def first_active_session(self) -> dict[str, Any] | None:
        """全局是否有排队/执行中的会话（P6-Agent 页：全局并发 1）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM session WHERE status IN ('queued', 'running') "
                "ORDER BY created_at ASC, id ASC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def reclaim_active(self, error_code: str, *, finished_at: str | None = None) -> int:
        """把遗留的 ``queued/running`` 行幂等标成 ``failed``（t9/R1 孤儿回收）。

        只动 active 行，已终态的行原样保留；返回本次回收条数（第二次调用必为 0）。
        进程被 kill/容器重启后，旧行会永远停在 active 并让并发闸永久 429——启动时调用本方法兜底。
        """
        stamp = finished_at or utc_now_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE session SET status = 'failed', error_code = ?, finished_at = ? "
                "WHERE status IN ('queued', 'running')",
                (error_code, stamp),
            )
            return int(cursor.rowcount)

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
                "UPDATE session SET status = ?, error_code = ?, finished_at = ?, last_used_at = ? "
                "WHERE id = ? AND status IN ('queued', 'running')",
                (status, error_code, utc_now_iso(), utc_now_iso(), session_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"illegal transition: session {session_id} is already terminal")

    def touch_last_used(self, session_id: str) -> None:
        """D-414：复用的会话刷新"最近使用"时间（不改 finished_at，不改变历史语义）。"""
        with self._connect() as conn:
            conn.execute(
                "UPDATE session SET last_used_at = ? WHERE id = ?",
                (utc_now_iso(), session_id),
            )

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

    def recent_conversation_sessions(self, conversation_id: str, limit: int = 8) -> list[dict[str, Any]]:
        """D-376：同一会话最近 N 条**已成功**的 session（按创建时间倒序）。

        只用于组装会话短记忆；不返回正文，调用方只读 artifact 摘要。
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT s.id, s.user_id, s.task_id, s.goal, s.created_at "
                "FROM session s JOIN run_meta m ON m.session_id = s.id "
                "WHERE m.key = 'conversation_id' AND m.value = ? AND s.status = 'succeeded' "
                "ORDER BY s.created_at DESC LIMIT ?",
                (str(conversation_id), max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_meta(self, session_id: str) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM run_meta WHERE session_id = ? ORDER BY key",
                (session_id,),
            ).fetchall()
        return {row["key"]: row["value"] for row in rows}
