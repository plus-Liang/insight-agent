"""P0 多选笔记 → 自由提问：B 侧多材料会话的 HTTP 契约 + 真实编排路径。

覆盖两层，且**不动**单材料的既有断言（``test_sessions_api.py`` 原样保留）：

1. HTTP 层（注入 runner/loader + ImmediateExecutor）：入参矩阵、幂等键含问题指纹、
   并发/归属/重试、响应白名单（artifact.sources）、不写回红线；
2. 编排层（``FakeAClient`` 的 ``multi_ask`` 场景）：1..5 条材料 → 摘要/要点/待办/带段号片段 →
   一次问答 → 带来源的产物；上下文里**没有** transcript。
"""

from __future__ import annotations

import json

import pytest

from app.config import reset_settings_cache
from app.orchestrator.session_contract import (
    GOAL_ASK,
    MAX_MATERIALS,
    MAX_QUESTION_CHARS,
    build_payload,
    material_key,
    parse_material_ids,
)
from app.orchestrator.store import Store
from session_api_helpers import (
    PAYLOAD_KEYS,
    TOKEN,
    USER,
    done_loader,
    headers,
    running_api,
)

MATERIAL_A = 951
MATERIAL_B = 952
MATERIAL_C = 953

MULTI_ARTIFACT = {
    "summary": "两条材料的共同点是都在推进同一件事；差异在负责人与截止时间。",
    "action_items": [],
    "notes": ["仅依据结构化摘要与要点"],
    "sources": [
        {"task_id": MATERIAL_A, "turn": 2, "quote": "预算周五前给"},
        {"task_id": MATERIAL_B, "turn": 1, "quote": "客户反馈要整理"},
        {"task_id": 999, "turn": 1, "quote": "未选中的材料必须丢弃"},
        {"task_id": MATERIAL_A, "turn": 0, "quote": "非法段号按无段号处理"},
    ],
    "debug": "must never reach the payload",
}


@pytest.fixture(autouse=True)
def _service_token(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    reset_settings_cache()


def multi_runner(store: Store):
    """同步写一份多选产物（验证 payload 白名单，不跑真实编排）。"""

    def run(session_id: str) -> None:
        store.mark_running(session_id)
        store.add_step(session_id, 1, "load_materials", "succeeded", 5, 0)
        store.add_step(session_id, 2, "answer_question", "succeeded", 9, 180)
        store.add_step(session_id, 3, "report_usage", "succeeded", 1, 0)
        store.set_meta(session_id, "artifact", json.dumps(MULTI_ARTIFACT, ensure_ascii=False))
        store.set_meta(session_id, "llm_calls", "1")
        store.set_meta(session_id, "total_tokens", "180")
        store.finish(session_id, "succeeded")

    return run


def status_loader(statuses: dict[int, str], user_id: int = USER):
    def load(task_id: int, caller: int) -> dict:
        if task_id not in statuses or caller != user_id:
            from app.a_client import ATaskNotFoundError

            raise ATaskNotFoundError("not found for this user")
        return {"task_id": task_id, "user_id": caller, "status": statuses[task_id]}

    return load


def post_multi(client, *, material_ids, question="两条材料的共同点和差异？", user_id=USER):
    return client.post(
        "/api/v1/sessions",
        json={
            "user_id": user_id,
            "material_ids": list(material_ids),
            "question": question,
            "goal": "ask",
        },
        headers=headers(user_id),
    )


def done_statuses(*ids: int) -> dict[int, str]:
    return {task_id: "DONE" for task_id in ids}


# ---------------------------------------------------------------- HTTP：受理与白名单


def test_create_multi_accepts_202_and_returns_whitelisted_payload(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, multi_runner(store), done_loader()) as client:
        created = post_multi(client, material_ids=[MATERIAL_A, MATERIAL_B])

        assert created.status_code == 202, created.text
        accepted = created.json()
        assert set(accepted) == PAYLOAD_KEYS  # 顶层键集合与单材料完全一致
        assert accepted["goal"] == GOAL_ASK
        assert accepted["task_id"] is None  # 多选没有单一锚点材料对外
        assert accepted["status"] == "queued"

        payload = client.get(
            f"/api/v1/sessions/{accepted['session_id']}", headers=headers()
        ).json()

    assert payload["status"] == "succeeded"
    assert payload["source_task_ids"] == [MATERIAL_A, MATERIAL_B]
    artifact = payload["artifact"]
    assert artifact["summary"].startswith("两条材料的共同点")
    assert "debug" not in artifact
    sources = artifact["sources"]
    assert [(s["task_id"], s["turn"]) for s in sources] == [
        (MATERIAL_A, 2),
        (MATERIAL_B, 1),
        (MATERIAL_A, None),  # turn=0 非法 → 按「无段号」处理，而不是丢整条来源
    ]
    assert set(sources[0]) == {"task_id", "turn", "quote"}
    # transcript 永远不出现在响应里
    assert "transcript" not in json.dumps(payload, ensure_ascii=False)


def test_multi_artifact_empty_sources_keeps_three_key_shape(tmp_path) -> None:
    """没有可引用来源时不凭空多一个 sources 键（旧页面形状不变）。"""
    store = Store(tmp_path / "agent.db")

    def runner(session_id: str) -> None:
        store.mark_running(session_id)
        store.set_meta(
            session_id,
            "artifact",
            json.dumps({"summary": "回答", "action_items": [], "notes": [], "sources": []}),
        )
        store.finish(session_id, "succeeded")

    with running_api(store, runner, done_loader()) as client:
        session_id = post_multi(client, material_ids=[MATERIAL_A]).json()["session_id"]
        payload = client.get(f"/api/v1/sessions/{session_id}", headers=headers()).json()

    assert set(payload["artifact"]) == {"summary", "action_items", "notes"}


# ---------------------------------------------------------------- 入参矩阵


def test_rejects_more_than_five_unique_materials(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, multi_runner(store), done_loader()) as client:
        too_many = post_multi(client, material_ids=list(range(951, 951 + MAX_MATERIALS + 1)))
        exactly_five = post_multi(client, material_ids=list(range(951, 951 + MAX_MATERIALS)))

    assert (too_many.status_code, too_many.json()["code"]) == (400, "INVALID_PARAM")
    assert exactly_five.status_code == 202


def test_rejects_duplicates_empty_and_mixed_shapes(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, multi_runner(store), done_loader()) as client:
        duplicate = post_multi(client, material_ids=[MATERIAL_A, MATERIAL_A])
        empty = post_multi(client, material_ids=[])
        blank_question = post_multi(client, material_ids=[MATERIAL_A], question="   ")
        long_question = post_multi(client, material_ids=[MATERIAL_A], question="问" * (MAX_QUESTION_CHARS + 1))
        mixed = client.post(
            "/api/v1/sessions",
            json={"user_id": USER, "task_id": MATERIAL_A, "material_ids": [MATERIAL_A],
                  "question": "问题", "goal": "ask"},
            headers=headers(),
        )
        wrong_goal = client.post(
            "/api/v1/sessions",
            json={"user_id": USER, "material_ids": [MATERIAL_A], "question": "问题",
                  "goal": "action_items"},
            headers=headers(),
        )

    for response in (duplicate, empty, blank_question, long_question, mixed, wrong_goal):
        assert (response.status_code, response.json()["code"]) == (400, "INVALID_PARAM"), response.text


def test_rejects_material_that_is_not_done_or_not_owned(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    running_store = done_statuses(MATERIAL_A, MATERIAL_B)
    with running_api(store, multi_runner(store), status_loader({**running_store, MATERIAL_B: "RUNNING"})) as client:
        not_done = post_multi(client, material_ids=[MATERIAL_A, MATERIAL_B])

    store2 = Store(tmp_path / "agent2.db")
    with running_api(store2, multi_runner(store2), status_loader(done_statuses(MATERIAL_A))) as client:
        foreign = post_multi(client, material_ids=[MATERIAL_A, 12345])

    assert (not_done.status_code, not_done.json()["code"]) == (409, "TASK_NOT_DONE")
    assert (foreign.status_code, foreign.json()["code"]) == (404, "TASK_NOT_FOUND")


# ---------------------------------------------------------------- 幂等 / 隔离 / 重试


def test_idempotent_per_question_and_isolated_from_single_mode(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, multi_runner(store), done_loader()) as client:
        first = post_multi(client, material_ids=[MATERIAL_A, MATERIAL_B], question="共同点？")
        again = post_multi(client, material_ids=[MATERIAL_A, MATERIAL_B], question="共同点？")
        other_question = post_multi(client, material_ids=[MATERIAL_A, MATERIAL_B], question="差异？")
        other_user = post_multi(
            client, material_ids=[MATERIAL_A, MATERIAL_B], question="共同点？",
            user_id=USER + 1,
        )

    assert again.status_code in (200, 202)  # 已终态复用 → 200（与单材料同语义）
    assert again.json()["reused"] is True
    assert again.json()["session_id"] == first.json()["session_id"]
    # 同一批材料 + 不同问题 = 不同会话（幂等键含问题指纹）
    assert other_question.json()["session_id"] != first.json()["session_id"]
    assert other_question.json()["reused"] is False
    assert other_user.json()["session_id"] != first.json()["session_id"]


def test_retry_reuses_question_and_materials(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")

    def failing(session_id: str) -> None:
        store.mark_running(session_id)
        store.finish(session_id, "failed", "TIMEOUT")

    with running_api(store, failing, done_loader()) as client:
        session_id = post_multi(client, material_ids=[MATERIAL_A, MATERIAL_B]).json()["session_id"]
        retried = client.post(f"/api/v1/sessions/{session_id}/retry", headers=headers())

    assert retried.status_code == 202, retried.text
    payload = retried.json()
    assert payload["attempt"] == 2
    assert payload["session_id"] != session_id
    new_row = store.get_session(payload["session_id"])
    assert parse_material_ids(new_row["task_id"]) == [MATERIAL_A, MATERIAL_B]
    assert store.get_meta(payload["session_id"], "question") == "两条材料的共同点和差异？"


def test_get_other_users_multi_session_is_404(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    with running_api(store, multi_runner(store), done_loader()) as client:
        session_id = post_multi(client, material_ids=[MATERIAL_A]).json()["session_id"]
        other = client.get(f"/api/v1/sessions/{session_id}", headers=headers(USER + 1))
    assert other.status_code == 404


# ---------------------------------------------------------------- 真实编排路径（FakeAClient）


def test_orchestrator_answers_with_sources_for_two_materials(tmp_path) -> None:
    from app.orchestrator.fake_a import FakeAClient
    from app.orchestrator.runner import Orchestrator

    store = Store(tmp_path / "agent.db")
    fake = FakeAClient("multi_ask")

    def runner(session_id: str) -> None:
        Orchestrator(store, fake).execute_session(session_id)

    with running_api(store, runner, done_loader()) as client:
        created = post_multi(
            client, material_ids=[MATERIAL_A, MATERIAL_B], question="这两条材料的共同点和差异？"
        )
        assert created.status_code == 202, created.text
        payload = client.get(
            f"/api/v1/sessions/{created.json()['session_id']}", headers=headers()
        ).json()

    assert payload["status"] == "succeeded", payload
    artifact = payload["artifact"]
    assert artifact["summary"]
    assert payload["source_task_ids"] == [MATERIAL_A, MATERIAL_B]
    assert {source["task_id"] for source in artifact["sources"]} == {MATERIAL_A, MATERIAL_B}
    assert all(source["turn"] == 1 for source in artifact["sources"])
    steps = [step["tool"] for step in store.list_steps(payload["session_id"])]
    assert steps == ["load_materials", "answer_question", "report_usage"]

    # 一次 chat：上下文里是两条材料 + 自由问题，且没有 transcript 全文
    assert fake.chat_calls == 1
    messages = fake.chat_requests[0]["messages"]
    assert "cross-material answerer" in messages[0]["content"]
    context = json.loads(messages[1]["content"])
    assert context["question"] == "这两条材料的共同点和差异？"
    assert [item["task_id"] for item in context["materials"]] == ["951", "952"]
    assert context["materials"][0]["snippets"][0]["index"] == 1
    assert "FULL_TRANSCRIPT_MARKER" not in messages[1]["content"]


def test_orchestrator_multi_failure_maps_to_failed_session(tmp_path) -> None:
    from app.a_client import AClientError
    from app.orchestrator.fake_a import FakeAClient
    from app.orchestrator.runner import Orchestrator

    store = Store(tmp_path / "agent.db")
    fake = FakeAClient("multi_ask")

    def boom(*_args, **_kwargs):
        raise AClientError("A chat endpoint failed")

    fake.chat = boom  # type: ignore[assignment]

    def runner(session_id: str) -> None:
        Orchestrator(store, fake).execute_session(session_id)

    with running_api(store, runner, done_loader()) as client:
        session_id = post_multi(client, material_ids=[MATERIAL_A]).json()["session_id"]
        payload = client.get(f"/api/v1/sessions/{session_id}", headers=headers()).json()

    assert payload["status"] == "failed"
    assert payload["error_code"] == "TOOL_FAILED"
    assert payload["artifact"] is None


# ---------------------------------------------------------------- 纯函数：键与文案


def test_material_key_includes_question_fingerprint() -> None:
    one = material_key([951, 952], "共同点？")
    two = material_key([951, 952], "差异？")
    assert one != two
    assert parse_material_ids(one) == [951, 952]
    assert parse_material_ids("951") == []  # 单材料键不被误认为多选


def test_single_material_payload_is_unchanged(tmp_path) -> None:
    """单材料 payload 的 task_id / source_task_ids 口径不变（回归哨兵）。"""
    store = Store(tmp_path / "agent.db")
    store.init()
    session, _ = store.create_session("a" * 32, str(USER), "951", "action_items")
    payload = build_payload(store, session, reused=False)
    assert payload["task_id"] == 951
    assert payload["source_task_ids"] == [951]
    assert payload["goal"] == "action_items"


def test_ask_template_is_not_part_of_single_material_goals() -> None:
    from app.orchestrator.prompts import is_ask_goal, is_supported_goal, template_for

    assert is_ask_goal(GOAL_ASK) is True
    assert is_supported_goal(GOAL_ASK) is False  # 单材料三 goal 白名单不变
    assert "cross-material answerer" in template_for(GOAL_ASK)
    for goal in ("action_items", "weekly", "study_plan"):
        assert "cross-material answerer" not in template_for(goal)