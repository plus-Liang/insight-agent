"""D-427：查询理解的确定性短路（闲聊/不明）不检索、不调模型。"""
from __future__ import annotations

from app.orchestrator.plan import RunContext
from app.orchestrator.steps import StepExecutionMixin


class _Log:
    def __init__(self):
        self.events = []

    def info(self, event, **kwargs):
        self.events.append((event, kwargs))

    def warning(self, event, **kwargs):
        self.events.append((event, kwargs))


class _Store:
    def set_meta(self, session_id, key, value):
        pass


class _ExplodingMaterialsClient:
    def get_recent(self, **kwargs):  # pragma: no cover
        raise AssertionError("chat/unclear should not retrieve materials")


class _Stub(StepExecutionMixin):
    def __init__(self):
        self.client = None
        self.materials_client = _ExplodingMaterialsClient()
        self.log = _Log()
        self.store = _Store()


def _ctx(question: str) -> RunContext:
    return RunContext(session_id="s-1", user_id="7", task_id="0", goal="ask", question=question)


def test_chat_short_circuits_retrieval_and_leaves_no_sources() -> None:
    stub = _Stub()
    ctx = _ctx("你好")
    stub._step_retrieve_materials(ctx)
    assert ctx.artifact is not None
    assert ctx.artifact["sources"] == []
    assert ctx.material_ids == []


def test_unclear_short_circuits_retrieval_and_asks_back() -> None:
    stub = _Stub()
    ctx = _ctx("嗯")
    stub._step_retrieve_materials(ctx)
    assert ctx.artifact is not None
    assert "没太明白" in ctx.artifact["summary"]
    assert ctx.artifact["sources"] == []
