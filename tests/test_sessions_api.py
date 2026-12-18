"""P6-Agent 页：B sessions HTTP 契约（鉴权/校验/成功/白名单/幂等/隔离/不写回）。

契约：``docs/项目/录音纪要平台/方案-Agent页接真实数据.md`` §3.3/§3.4/§4.1/§5/§7。
只服务「问材料（ask）」：请求体是 question（+ 可选 material_ids / task_id）。
不依赖 Docker/A：用注入的 ``runner``/``task_loader`` + ``ImmediateExecutor`` 钉住 HTTP 语义；
真正的编排逻辑在 ``test_orchestrator*.py``，重试/并发/预检失败在 ``test_sessions_lifecycle.py``。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.api.sessions import ARTIFACT_KEYS
from app.config import reset_settings_cache
from app.orchestrator.store import Store
from session_api_helpers import (
    PAYLOAD_KEYS,
    STATS_KEYS,
    TOKEN,
    USER,
    done_loader,
    headers,
    post_ask,
    running_api,
    success_runner,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _service_token(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    reset_settings_cache()


def test_endpoints_require_service_token_and_user_header(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        missing = client.post("/api/v1/sessions", json={"user_id": USER, "question": "q"})
        wrong = client.post(
            "/api/v1/sessions",
            json={"user_id": USER, "question": "q"},
            headers={"X-Agent-Token": "wrong-token", "X-User-Id": str(USER)},
        )
        no_user = client.post(
            "/api/v1/sessions",
            json={"user_id": USER, "question": "q"},
            headers={"X-Agent-Token": TOKEN},
        )

    assert (missing.status_code, missing.json()["code"]) == (401, "AGENT_TOKEN_REQUIRED")
    assert (wrong.status_code, wrong.json()["code"]) == (403, "AGENT_FORBIDDEN")
    assert (no_user.status_code, no_user.json()["code"]) == (400, "INVALID_PARAM")
    for response in (missing, wrong, no_user):
        assert set(response.json()) == {"code", "message"}
        assert TOKEN not in response.text


def test_missing_service_token_disables_endpoints(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("AGENT_INTERNAL_TOKEN", raising=False)
    reset_settings_cache()
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        response = post_ask(client, material_ids=[951])
    assert response.status_code == 503
    assert response.json()["code"] == "AGENT_INTERNAL_DISABLED"


def test_body_validation_and_goal_whitelist(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        mismatch = post_ask(client, material_ids=[951], user_id=USER + 1, request_headers=headers(USER))
        bad_goal = client.post(
            "/api/v1/sessions",
            json={"user_id": USER, "question": "q", "goal": "action_items"},
            headers=headers(),
        )
        no_question = client.post(
            "/api/v1/sessions",
            json={"user_id": USER, "task_id": 951},
            headers=headers(),
        )

    assert (mismatch.status_code, mismatch.json()["code"]) == (400, "INVALID_PARAM")
    assert (bad_goal.status_code, bad_goal.json()["code"]) == (400, "UNSUPPORTED_GOAL")
    assert (no_question.status_code, no_question.json()["code"]) == (400, "INVALID_PARAM")
    assert "detail" not in no_question.json()  # 不回显 FastAPI 校验细节


def test_create_accepts_202_then_get_returns_whitelisted_payload(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        created = post_ask(client, material_ids=[951])
        assert created.status_code == 202, created.text
        accepted = created.json()
        assert set(accepted) == PAYLOAD_KEYS
        assert accepted["status"] == "queued"  # 受理快照，执行在后台
        assert accepted["attempt"] == 1
        assert accepted["reused"] is False
        assert accepted["goal"] == "ask"
        assert accepted["task_id"] is None  # ask 没有单一锚点材料对外
        session_id = accepted["session_id"]
        assert re.fullmatch(r"[0-9a-f]{32}", session_id)

        fetched = client.get(f"/api/v1/sessions/{session_id}", headers=headers())
        assert fetched.status_code == 200
        payload = fetched.json()
        assert set(payload) == PAYLOAD_KEYS
        assert set(payload["stats"]) == STATS_KEYS
        assert payload["status"] == "succeeded"
        assert payload["error_code"] is None
        assert payload["reused"] is False

        artifact = payload["artifact"]
        assert set(artifact) == set(ARTIFACT_KEYS)
        assert "model_comment" not in artifact  # 多余键被丢弃
        assert "action_items" not in artifact
        assert artifact["sources"] == [
            {"task_id": 951, "turn": 2, "quote": "预算周五前给"}
        ]
        assert payload["source_task_ids"] == [951]
        assert payload["stats"]["llm_calls"] == 1
        assert payload["stats"]["total_tokens"] == 321
        assert payload["stats"]["steps"] == 2
        assert isinstance(payload["stats"]["latency_ms"], int)

        # 内部字段/英文 reason/调试键都不透出
        assert "debug" not in payload
        assert "reason" not in payload
        assert "transcript" not in fetched.text


def test_create_stores_conversation_id_meta(tmp_path) -> None:
    """D-376：POST 带 conversation_id → 落 run_meta，供追问时读历史。"""
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        created = post_ask(client, material_ids=[951], conversation_id="c-test-1")
        assert created.status_code == 202, created.text
        session_id = created.json()["session_id"]
        assert store.get_meta(session_id, "conversation_id") == "c-test-1"


def test_create_auto_session_without_materials(tmp_path) -> None:
    """D-381：只给问题（不选材料）也能起会话，键是 auto|q<hex>。"""
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        created = post_ask(client, question="上次复盘会的结论是什么？")
        assert created.status_code == 202, created.text
        session_id = created.json()["session_id"]
        session = store.get_session(session_id)
        assert session["task_id"].startswith("auto|q")
        assert store.get_meta(session_id, "question")


def test_task_id_with_question_is_a_single_material_ask(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        created = client.post(
            "/api/v1/sessions",
            json={"user_id": USER, "task_id": 951, "question": "这份材料的结论？"},
            headers=headers(),
        )
        assert created.status_code == 202, created.text
        session_id = created.json()["session_id"]
    assert store.get_meta(session_id, "material_ids") == '["951"]'


def test_same_key_is_idempotent_and_reports_reused(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        first = post_ask(client, material_ids=[951])
        session_id = first.json()["session_id"]
        second = post_ask(client, material_ids=[951])
        steps = store.list_steps(session_id)

    assert second.status_code == 200  # 已终态：直接复用
    payload = second.json()
    assert payload["session_id"] == session_id
    assert payload["reused"] is True
    assert payload["status"] == "succeeded"
    assert len(steps) == 2  # 没有重跑


def test_get_is_scoped_to_the_caller_user(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        session_id = post_ask(client, material_ids=[951]).json()["session_id"]
        other = client.get(f"/api/v1/sessions/{session_id}", headers=headers(USER + 1))
        unknown = client.get(f"/api/v1/sessions/{'0' * 32}", headers=headers())
        malformed = client.get("/api/v1/sessions/not-a-session", headers=headers())

    for response in (other, unknown, malformed):
        assert response.status_code == 404
        assert response.json()["code"] == "SESSION_NOT_FOUND"


def test_get_on_fresh_database_is_404_not_500(tmp_path) -> None:
    """真实冒烟抓到的回归：GET 先于任何 POST 时 DB 还没建表，必须 404 而不是 500。"""
    store = Store(tmp_path / "never-initialized.db")
    with running_api(store, success_runner(store), done_loader()) as client:
        response = client.get(f"/api/v1/sessions/{'0' * 32}", headers=headers())
    assert response.status_code == 404
    assert response.json()["code"] == "SESSION_NOT_FOUND"


# ---------------------------------------------------------------- 红线：不写回


def test_request_path_never_writes_candidates_or_todos() -> None:
    """契约 §7：B 的请求链不得调用 candidates/todos。"""
    request_path_files = [
        REPO_ROOT / "app" / "api" / "sessions.py",
        REPO_ROOT / "app" / "orchestrator" / "runner.py",
        REPO_ROOT / "app" / "orchestrator" / "steps.py",
        REPO_ROOT / "app" / "orchestrator" / "store.py",
        REPO_ROOT / "app" / "orchestrator" / "session_service.py",
        REPO_ROOT / "app" / "orchestrator" / "merge.py",
        *sorted((REPO_ROOT / "app" / "tools").glob("*.py")),
    ]
    for path in request_path_files:
        text = path.read_text(encoding="utf-8")
        assert "/internal/agent/candidates" not in text, path
        assert "/internal/agent/todos" not in text, path
