"""sessions HTTP 测试的公共替身/夹具（不是测试模块本身，pytest 不收集）。

为什么单独一个文件：``test_sessions_api.py``（HTTP 契约）与 ``test_sessions_lifecycle.py``
（重试/并发/预检）共用同一批替身，避免复制两份 runner/loader。
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from fastapi.testclient import TestClient

from app.api.sessions import SessionService
from app.main import app
from app.orchestrator.store import Store

TOKEN = "unit-test-token-0123456789abcdef"
USER = 7

PAYLOAD_KEYS = {
    "session_id",
    "status",
    "goal",
    "task_id",
    "attempt",
    "reused",
    "artifact",
    "source_task_ids",
    "stats",
    "error_code",
    "created_at",
    "started_at",
    "finished_at",
}
STATS_KEYS = {"llm_calls", "total_tokens", "steps", "latency_ms"}

ARTIFACT: dict[str, Any] = {
    "summary": "本周周会确认预算与客户反馈两件事。",
    "action_items": [
        {
            "id": "a1",
            "who": "张三",
            "what": "提交预算初稿",
            "when": "周五",
            "source_turn": 3,
            "source_task_id": "951",
            "confidence": 0.9,
            "extra_item_field": "should be dropped",
        },
        {
            "id": "a2",
            "who": None,
            "what": "整理客户反馈清单",
            "when": None,
            "source_turn": 1,
            "source_task_id": None,
            "confidence": 0.8,
        },
    ],
    "notes": ["仅依据结构化摘要与待办"],
    "model_comment": "root extra field should be dropped",
}


class ImmediateExecutor:
    """同步执行（submit 内直接跑），让 202 之后的状态可被立刻 GET 到。"""

    def submit(self, fn, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        fn(*args, **kwargs)

    def shutdown(self, wait: bool = True, cancel_futures: bool = True) -> None:  # noqa: ARG002
        return None


class BlockingExecutor:
    """第一次任务卡在 release 上，用来验证"不同键 + running → 429"。"""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.threads: list[threading.Thread] = []

    def submit(self, fn, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        def run() -> None:
            self.started.set()
            self.release.wait(5.0)
            fn(*args, **kwargs)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)

    def shutdown(self, wait: bool = True, cancel_futures: bool = True) -> None:  # noqa: ARG002
        self.release.set()


class NeverStartExecutor:
    """记录 submit 但从不运行：模拟进程在会话开始前收到 SIGTERM/被 kill。"""

    def __init__(self) -> None:
        self.submitted: list[tuple] = []
        self.shutdown_calls: list[tuple[bool, bool]] = []

    def submit(self, fn, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        self.submitted.append((fn, args, kwargs))

    def shutdown(self, wait: bool = True, cancel_futures: bool = True) -> None:
        self.shutdown_calls.append((wait, cancel_futures))


def success_runner(store: Store):
    def run(session_id: str) -> None:
        store.mark_running(session_id)
        store.add_step(session_id, 1, "get_material", "succeeded", 3, 0)
        store.add_step(session_id, 2, "extract_actions", "succeeded", 10, 321)
        store.set_meta(session_id, "artifact", json.dumps(ARTIFACT, ensure_ascii=False))
        store.set_meta(session_id, "llm_calls", "1")
        store.set_meta(session_id, "total_tokens", "321")
        store.set_meta(session_id, "debug", "must never reach the payload")
        store.finish(session_id, "succeeded")

    return run


def failing_runner(store: Store, error_code: str = "TIMEOUT"):
    def run(session_id: str) -> None:
        store.mark_running(session_id)
        store.set_meta(session_id, "llm_calls", "1")
        store.finish(session_id, "failed", error_code)

    return run


def crashing_runner(_session_id: str) -> None:
    raise RuntimeError("runner exploded; message may contain material — must not leak")


def done_loader(status: str = "DONE"):
    def load(task_id: int, user_id: int) -> dict[str, Any]:
        return {"task_id": task_id, "user_id": user_id, "status": status, "scene": "meeting"}

    return load


def raising_loader(error: Exception):
    def load(task_id: int, user_id: int) -> dict[str, Any]:  # noqa: ARG001
        raise error

    return load


@contextmanager
def running_api(
    store: Store,
    runner,
    loader,
    *,
    executor: Any | None = None,
) -> Iterator[TestClient]:
    """把注入好的 SessionService 挂到 app.state，并在退出时还原/关闭（不泄漏线程）。"""
    service = SessionService(
        store=store,
        runner=runner,
        task_loader=loader,
        executor=executor if executor is not None else ImmediateExecutor(),
    )
    with TestClient(app) as client:
        original = getattr(app.state, "session_service", None)
        app.state.session_service = service
        try:
            yield client
        finally:
            app.state.session_service = original
            service.shutdown()
            if original is not None:
                original.shutdown()


def headers(user_id: int = USER) -> dict[str, str]:
    return {"X-Agent-Token": TOKEN, "X-User-Id": str(user_id)}


def post_session(
    client: TestClient,
    *,
    task_id: int = 951,
    goal: str = "action_items",
    user_id: int = USER,
    request_headers: dict[str, str] | None = None,
    conversation_id: str | None = None,
):
    body: dict[str, Any] = {"user_id": user_id, "task_id": task_id, "goal": goal}
    if conversation_id is not None:
        body["conversation_id"] = conversation_id
    return client.post(
        "/api/v1/sessions",
        json=body,
        headers=request_headers or headers(user_id),
    )


def wait_terminal(store: Store, session_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session = store.get_session(session_id)
        if session is not None and session["status"] in ("succeeded", "failed"):
            return session
        time.sleep(0.01)
    raise AssertionError(f"session {session_id} did not reach a terminal status in {timeout}s")
