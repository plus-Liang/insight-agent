"""D-414：复用会话刷新 last_used_at，"上次那个会"取最近真正用过的材料。"""

from __future__ import annotations

import time

from app.orchestrator.store import Store


def _new(store: Store, session_id: str) -> None:
    store.create_session(session_id, "1", "k-" + session_id, "ask")
    store.finish(session_id, "succeeded")


def test_last_used_at_makes_reused_session_most_recent(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    _new(store, "old")
    _new(store, "new")

    # 先做完 new，再把 old 标记为"刚被复用"
    time.sleep(0.01)
    store.touch_last_used("old")

    order = [row["id"] for row in store.list_sessions("1", limit=10)]
    assert order[0] == "old"


def test_finish_sets_last_used_at(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    store.init()
    _new(store, "s1")

    row = store.get_session("s1")
    assert row["last_used_at"] is not None