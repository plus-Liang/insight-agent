"""D-413：泛化问法时，相关性闸按"主题相关"判定（具体问法保持不变）。"""

from __future__ import annotations

from app.a_client import ChatResult
from app.orchestrator import steps as steps_module
from app.orchestrator.plan import RunContext
from app.orchestrator.steps import StepExecutionMixin


class _Stub(StepExecutionMixin):
    def __init__(self, client) -> None:
        self.client = client

    def _select_relevant(self, ctx, candidates):  # type: ignore[override]
        return StepExecutionMixin._select_relevant(self, ctx, candidates)


class _Client:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.prompts: list[str] = []

    def chat(self, **kwargs) -> ChatResult:
        self.prompts.append(kwargs["messages"][0]["content"])
        return ChatResult(content=self.reply, model="fake", usage={"total_tokens": 1})


def _ctx(question: str) -> RunContext:
    return RunContext(session_id="s", user_id="1", task_id="0", goal="ask", question=question)


CANDIDATES = [{"task_id": "888", "title": "后端工程", "summary": "从单机扩展到多实例"}]


def test_general_question_gets_relaxed_hint() -> None:
    client = _Client('{"ids": ["888"]}')
    stub = _Stub(client)

    picked = stub._select_relevant(_ctx("电脑配置不够用该怎么办"), CANDIDATES)

    assert picked == ["888"]
    assert "主题相关" in client.prompts[0]


def test_specific_question_keeps_strict_prompt() -> None:
    client = _Client('{"ids": ["888"]}')
    stub = _Stub(client)

    stub._select_relevant(_ctx("图书管理系统为什么要拆微服务"), CANDIDATES)

    assert "主题相关" not in client.prompts[0]


def test_general_detection_covers_common_phrasings() -> None:
    for text in ["电脑配置不够用该怎么办", "钱一直退不回来是什么原因", "这个要怎么处理", "有哪些风险"]:
        assert steps_module._looks_general_question(text)
    for text in ["退换货处理时长的目标是多少小时", "报销系统哪天切换"]:
        assert not steps_module._looks_general_question(text)