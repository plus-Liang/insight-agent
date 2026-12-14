"""P6-Agent 页：B sessions 生命周期（重试/并发/崩溃兜底/预检失败态）。

契约 §5.4/§6.5：失败可重试（attempt+1、旧行保留）、全局并发 1（同键不算 busy）、
任何异常都不得让会话停在 queued/running、预检错误码保真。
"""

from __future__ import annotations

import pytest

from app.a_client import (
    AByokUnavailableError,
    AModelUnavailableError,
    AQuotaError,
    ATaskNotFoundError,
)
from app.config import reset_settings_cache
from app.orchestrator.store import Store
from session_api_helpers import (
    TOKEN,
    USER,
    BlockingExecutor,
    crashing_runner,
    done_loader,
    failing_runner,
    headers,
    post_session,
    raising_loader,
    running_api,
    success_runner,
    wait_terminal,
)


@pytest.fixture(autouse=True)
def _service_token(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    reset_settings_cache()


def test_retry_only_failed_and_bumps_attempt(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, failing_runner(store), done_loader()) as client:
        session_id = post_session(client).json()["session_id"]
        failed = client.get(f"/api/v1/sessions/{session_id}", headers=headers()).json()
        assert (failed["status"], failed["error_code"]) == ("failed", "TIMEOUT")

        retried = client.post(f"/api/v1/sessions/{session_id}/retry", headers=headers())
        assert retried.status_code == 202, retried.text
        payload = retried.json()
        assert (payload["attempt"], payload["session_id"]) != (1, session_id)
        assert payload["attempt"] == 2 and payload["reused"] is False

        old = client.get(f"/api/v1/sessions/{session_id}", headers=headers()).json()
        assert (old["status"], old["error_code"], old["attempt"]) == ("failed", "TIMEOUT", 1)

        # 再次重试继续递增（每次新行，旧行不覆盖）
        second_retry = client.post(
            f"/api/v1/sessions/{payload['session_id']}/retry", headers=headers()
        )
        assert second_retry.status_code == 202
        assert second_retry.json()["attempt"] == 3

    # 成功会话不可重试
    store2 = Store(tmp_path / "agent2.db")
    with running_api(store2, success_runner(store2), done_loader()) as client:
        ok_id = post_session(client).json()["session_id"]
        rejected = client.post(f"/api/v1/sessions/{ok_id}/retry", headers=headers())
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "SESSION_NOT_RETRYABLE"


def test_retry_of_unknown_or_foreign_session_is_404(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, failing_runner(store), done_loader()) as client:
        session_id = post_session(client).json()["session_id"]
        foreign = client.post(
            f"/api/v1/sessions/{session_id}/retry", headers=headers(USER + 1)
        )
        unknown = client.post(f"/api/v1/sessions/{'a' * 32}/retry", headers=headers())
    assert (foreign.status_code, foreign.json()["code"]) == (404, "SESSION_NOT_FOUND")
    assert (unknown.status_code, unknown.json()["code"]) == (404, "SESSION_NOT_FOUND")


def test_different_key_while_running_is_busy_but_same_key_reuses(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    executor = BlockingExecutor()

    def slow_runner(session_id: str) -> None:
        store.mark_running(session_id)
        store.set_meta(session_id, "llm_calls", "1")
        store.finish(session_id, "succeeded")

    with running_api(store, slow_runner, done_loader(), executor=executor) as client:
        accepted = post_session(client)
        assert accepted.status_code == 202
        assert executor.started.wait(2.0), "runner did not start"
        session_id = accepted.json()["session_id"]

        same = post_session(client)
        assert same.status_code == 202
        assert same.json()["session_id"] == session_id and same.json()["reused"] is True

        other = post_session(client, goal="weekly")
        assert other.status_code == 429
        assert other.json()["code"] == "AGENT_BUSY"
        assert other.headers.get("Retry-After") == "5"

        executor.release.set()
        wait_terminal(store, session_id)

        after = post_session(client, goal="weekly")
        assert after.status_code == 202


def test_runner_crash_still_ends_failed_not_stuck(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, crashing_runner, done_loader()) as client:
        session_id = post_session(client).json()["session_id"]
        session = wait_terminal(store, session_id)
        payload = client.get(f"/api/v1/sessions/{session_id}", headers=headers()).json()

    assert (session["status"], session["error_code"]) == ("failed", "TOOL_FAILED")
    assert payload["status"] == "failed"
    assert "exploded" not in str(payload)  # 异常文本不进响应


@pytest.mark.parametrize(
    ("make_loader", "status", "code"),
    [
        (lambda: done_loader("RUNNING"), 409, "TASK_NOT_DONE"),
        (lambda: raising_loader(ATaskNotFoundError("x")), 404, "TASK_NOT_FOUND"),
        (lambda: raising_loader(AQuotaError("x")), 429, "AGENT_QUOTA_EXCEEDED"),
        (lambda: raising_loader(AModelUnavailableError("x")), 503, "MODEL_UNAVAILABLE"),
        (lambda: raising_loader(AByokUnavailableError("x")), 503, "BYOK_UNAVAILABLE"),
    ],
)
def test_preflight_failures_map_to_fixed_codes(tmp_path, make_loader, status, code) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), make_loader()) as client:
        response = post_session(client)
    assert response.status_code == status
    assert response.json()["code"] == code
    # 拒绝时不会留下会话（不制造孤儿）
    assert store.first_active_session() is None