"""D-415：勾选材料是硬过滤，回答开头要注明"仅基于你勾选的 N 份"。"""

from __future__ import annotations

from types import SimpleNamespace

from app.orchestrator.plan import RunContext
from app.orchestrator.steps import StepExecutionMixin


class _Store:
    def set_meta(self, session_id: str, key: str, value) -> None:
        pass


class _AnswerTool:
    def __init__(self, summary: str) -> None:
        self.summary = summary

    def run(self, materials, question, **kwargs):
        return SimpleNamespace(
            artifact={"summary": self.summary, "notes": [], "sources": []},
            tokens=10,
            llm_calls=1,
            context={},
            raw_output="{}",
        )


class _Stub(StepExecutionMixin):
    def __init__(self, summary: str) -> None:
        self.answer_question_tool = _AnswerTool(summary)
        self.store = _Store()
        self.log = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)


def _ctx(selected: bool, n: int = 1) -> RunContext:
    ctx = RunContext(session_id="s", user_id="1", task_id="927", goal="ask", question="这场会定了什么？")
    ctx.material_ids = [str(927 + i) for i in range(n)]
    ctx.materials = [{"task": {"task_id": "927"}, "result": {"summary": "s"}}]
    ctx.selected_by_user = selected
    ctx.artifact = None
    return ctx


def test_selection_answer_gets_notice_prefix() -> None:
    stub = _Stub("这场会定了支付重试和消息通知两条线。")

    ctx = _ctx(selected=True, n=2)
    stub._step_answer_question(ctx)

    assert ctx.artifact["summary"].startswith("（以下仅基于你勾选的 2 份材料）")
    assert "支付重试" in ctx.artifact["summary"]


def test_auto_retrieval_answer_has_no_notice() -> None:
    stub = _Stub("这场会定了支付重试。")

    ctx = _ctx(selected=False)
    stub._step_answer_question(ctx)

    assert not ctx.artifact["summary"].startswith("（以下仅基于")


def test_notice_is_not_duplicated() -> None:
    stub = _Stub("（以下仅基于你勾选的 1 份材料）已经带前缀的回答。")

    ctx = _ctx(selected=True, n=1)
    stub._step_answer_question(ctx)

    assert ctx.artifact["summary"].count("（以下仅基于") == 1