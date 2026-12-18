"""P6-Agent 页：B sessions 生命周期（重试/并发/崩溃兜底/预检失败态/孤儿回收）。

契约 §5.4/§6.5：失败可重试（attempt+1、旧行保留）、全局并发 1（同键不算 busy）、
任何异常都不得让会话停在 queued/running、预检错误码保真。
t9/R1：进程重启/SIGTERM 后遗留的 active 行必须被回收成 failed，否则永久 429/409；
t9/R2：busy 等待秒数必须同时在响应头与 body（A 只读 body）。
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
from app.orchestrator.session_contract import SessionApiError, material_key
from app.orchestrator.session_service import SessionService, build_default_service
from app.orchestrator.store import Store
from session_api_helpers import (
    QUESTION,
    TOKEN,
    USER,
    BlockingExecutor,
    ImmediateExecutor,
    NeverStartExecutor,
    crashing_runner,
    done_loader,
    failing_runner,
    headers,
    post_ask,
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
        session_id = post_ask(client, material_ids=[951]).json()["session_id"]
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
        ok_id = post_ask(client, material_ids=[951]).json()["session_id"]
        rejected = client.post(f"/api/v1/sessions/{ok_id}/retry", headers=headers())
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "SESSION_NOT_RETRYABLE"


def test_retry_of_unknown_or_foreign_session_is_404(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, failing_runner(store), done_loader()) as client:
        session_id = post_ask(client, material_ids=[951]).json()["session_id"]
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
        accepted = post_ask(client, material_ids=[951])
        assert accepted.status_code == 202
        assert executor.started.wait(2.0), "runner did not start"
        session_id = accepted.json()["session_id"]

        same = post_ask(client, material_ids=[951])
        assert same.status_code == 202
        assert same.json()["session_id"] == session_id and same.json()["reused"] is True

        other = post_ask(client, question="另一个问题？", material_ids=[951])
        assert other.status_code == 429
        assert other.json()["code"] == "AGENT_BUSY"
        # t9/R2：单一事实源 = 响应头。A 的 AgentProxyClient#busy 读 Retry-After 头
        # （A 侧 commit 47649a6，测试 AgentProxyClientTest#busyReadsRetryAfterHeaderFromB）；
        # body 保持 {code,message}，不再放第二份秒数（A 的 busyIgnoresBodySeconds… 明确 body 不参与）。
        assert other.headers.get("Retry-After") == "5"
        assert set(other.json()) == {"code", "message"}

        executor.release.set()
        wait_terminal(store, session_id)

        after = post_ask(client, question="另一个问题？", material_ids=[951])
        assert after.status_code == 202


def test_busy_seconds_come_from_one_source_not_hardcoded(tmp_path, monkeypatch) -> None:
    """t9/R2：改常量 → 头跟着变（证明不是"常量 5 碰巧对上"），且 body 不重复携带秒数。"""
    import app.orchestrator.session_service as session_service

    monkeypatch.setattr(session_service, "BUSY_RETRY_AFTER_SECONDS", 9)
    store = Store(tmp_path / "agent.db")
    executor = BlockingExecutor()

    def slow_runner(session_id: str) -> None:
        store.mark_running(session_id)
        store.finish(session_id, "succeeded")

    with running_api(store, slow_runner, done_loader(), executor=executor) as client:
        accepted = post_ask(client, material_ids=[951])
        assert accepted.status_code == 202
        assert executor.started.wait(2.0), "runner did not start"
        busy = post_ask(client, question="另一个问题？", material_ids=[951])
        assert busy.status_code == 429
        assert busy.headers.get("Retry-After") == "9"
        assert "retry_after_seconds" not in busy.json()
        executor.release.set()
        wait_terminal(store, accepted.json()["session_id"])


# ---------------------------------------------------------------- t9/R1：孤儿会话


def test_startup_reclaim_unblocks_after_process_restart(tmp_path) -> None:
    """模拟 kill -9 / 容器重启：旧行停在 running，新进程启动回收后仍能发新会话并 retry。"""
    store = Store(tmp_path / "agent.db")
    store.init()
    key = material_key([951], "旧问题？")
    store.create_session("orphan", str(USER), key, "ask")
    store.set_meta("orphan", "question", "旧问题？")
    store.mark_running("orphan")
    assert store.first_active_session() is not None

    service = SessionService(
        store=store,
        runner=success_runner(store),
        task_loader=done_loader(),
        executor=ImmediateExecutor(),
    )
    assert service.reclaim_orphans_at_startup() == 1
    orphan = store.get_session("orphan")
    assert (orphan["status"], orphan["error_code"]) == ("failed", "TIMEOUT")
    assert orphan["finished_at"].endswith("Z")
    assert service.reclaim_orphans_at_startup() == 0  # 幂等

    # 新会话不再永久 429（换一个问题，避免同键复用那条 failed 行）
    payload, status = service.start_multi(user_id=USER, material_ids=[951], question="新问题？")
    assert status == 202
    assert store.get_session(payload["session_id"])["status"] == "succeeded"

    # 同键 POST 会复用最新 attempt（这里是刚被回收的 failed 行）→ 200 reused，页面走 retry
    reused_payload, reused_status = service.start_multi(
        user_id=USER, material_ids=[951], question="旧问题？"
    )
    assert (reused_status, reused_payload["reused"]) == (200, True)
    assert reused_payload["session_id"] == "orphan"

    # 回收后的行是 failed → retry 可用（attempt+1）；成功会话仍不可 retry
    retried, retry_status = service.retry(user_id=USER, session_id="orphan")
    assert retry_status == 202 and retried["attempt"] == 2
    with pytest.raises(SessionApiError) as excinfo:
        service.retry(user_id=USER, session_id=payload["session_id"])
    assert (excinfo.value.status, excinfo.value.code) == (409, "SESSION_NOT_RETRYABLE")


def test_shutdown_reclaims_a_queued_session_that_never_started(tmp_path) -> None:
    """模拟 SIGTERM 在会话开始前：executor 取消 future，行不能留在 queued。"""
    store = Store(tmp_path / "agent.db")
    store.init()
    executor = NeverStartExecutor()
    service = SessionService(
        store=store,
        runner=success_runner(store),
        task_loader=done_loader(),
        executor=executor,
    )
    payload, _ = service.start_multi(user_id=USER, material_ids=[951], question=QUESTION)
    session_id = payload["session_id"]
    assert store.get_session(session_id)["status"] == "queued"

    service.shutdown()

    row = store.get_session(session_id)
    assert (row["status"], row["error_code"]) == ("failed", "TIMEOUT")
    assert store.first_active_session() is None


def test_startup_reclaim_does_not_create_a_missing_database(tmp_path) -> None:
    db_path = tmp_path / "missing" / "agent.db"
    service = SessionService(
        store=Store(db_path),
        runner=lambda _sid: None,
        task_loader=done_loader(),
        executor=ImmediateExecutor(),
    )
    assert service.reclaim_orphans_at_startup() == 0
    assert not db_path.exists()  # /health 启动不因回收而建空库
    service.shutdown()
    assert not db_path.exists()


def test_build_default_service_reclaims_on_startup(monkeypatch, tmp_path) -> None:
    db_path = tmp_path / "agent.db"
    seed = Store(db_path)
    seed.init()
    seed.create_session("orphan", str(USER), material_key([951], "q"), "ask")
    seed.mark_running("orphan")

    monkeypatch.setenv("AGENT_DB_PATH", str(db_path))
    reset_settings_cache()
    service = build_default_service()
    try:
        assert Store(db_path).get_session("orphan")["status"] == "failed"
    finally:
        service.shutdown()


def test_runner_crash_still_ends_failed_not_stuck(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, crashing_runner, done_loader()) as client:
        session_id = post_ask(client, material_ids=[951]).json()["session_id"]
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
        response = post_ask(client, material_ids=[951])
    assert response.status_code == status
    assert response.json()["code"] == code
    # 拒绝时不会留下会话（不制造孤儿）
    assert store.first_active_session() is None