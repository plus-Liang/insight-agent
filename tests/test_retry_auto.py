"""自动检索会话（没有选材料）也必须能重试。

背景（2026-12-18）：删待办后 `retry()` 只走"多选"分支，要求会话行里有材料 id；
自动检索会话的 key 是 `auto|q<hash>`，解析不出 id → 一律 409 SESSION_NOT_RETRYABLE，
用户点"重试"只会看到"这次会话不需要重试"。这里钉死 auto 会话的重试路径。
"""

from __future__ import annotations

import pytest

from app.config import reset_settings_cache
from app.orchestrator.store import Store
from tests.session_api_helpers import (
    TOKEN,
    done_loader,
    failing_runner,
    headers,
    post_ask,
    running_api,
)


@pytest.fixture(autouse=True)
def _service_token(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    reset_settings_cache()


def test_auto_session_can_be_retried(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, failing_runner(store), done_loader()) as client:
        created = post_ask(client, question="自动检索场景的重试问题")
        assert created.status_code == 202, created.text
        session_id = created.json()["session_id"]

        failed = client.get(f"/api/v1/sessions/{session_id}", headers=headers()).json()
        assert failed["status"] == "failed"

        retried = client.post(f"/api/v1/sessions/{session_id}/retry", headers=headers())
        assert retried.status_code == 202, retried.text
        payload = retried.json()
        assert payload["session_id"] != session_id
        assert payload["attempt"] == 2
        assert payload["reused"] is False

        # 重试真的被执行过（runner 仍失败是测试夹具决定的），旧行保持原样
        retried_view = client.get(
            f"/api/v1/sessions/{payload['session_id']}", headers=headers()
        ).json()
        assert retried_view["status"] == "failed"
        old = client.get(f"/api/v1/sessions/{session_id}", headers=headers()).json()
        assert (old["status"], old["attempt"]) == ("failed", 1)
        # 新旧会话用的是同一个问题（不是空问题再花一次额度）
        assert store.get_meta(payload["session_id"], "question") == "自动检索场景的重试问题"