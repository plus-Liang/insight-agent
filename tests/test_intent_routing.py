"""D-384：自动检索前的意图分流（闲聊 / 办事 / 不明）。

约定：
- 确定性判断优先（寒暄整句、材料关键词、长句），只有"短且无信号"的句子才调一次
  小模型；判定失败一律按 ``task``，不误挡真问题。
- 闲聊/不明这两个分支**不检索、不调回答模型、不带来源**，直接给固定产物。
"""

from __future__ import annotations

import pytest

from app.a_client import ChatResult
from app.orchestrator.plan import RunContext
from app.orchestrator.steps import StepExecutionMixin


class _FakeClient:
    """只实现 ``chat``：返回固定文本，或按 ``error`` 抛错。"""

    def __init__(self, content: str = "", *, error: Exception | None = None) -> None:
        self.content = content
        self.error = error
        self.calls: list[dict] = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return ChatResult(content=self.content, model="fake")


class _FakeTool:
    def __init__(self, client) -> None:
        self._client = client


class _Stub(StepExecutionMixin):
    """只装 ``_classify_intent`` 需要的两个依赖（工具客户端 + 日志）。"""

    def __init__(self, client=None) -> None:
        self.extract_actions_tool = _FakeTool(client)
        self.log = _FakeLog()


class _FakeLog:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict]] = []

    def _record(self, level: str, event: str, **kwargs) -> None:
        self.messages.append((level, {"event": event, **kwargs}))

    def info(self, event: str, **kwargs) -> None:
        self._record("info", event, **kwargs)

    def warning(self, event: str, **kwargs) -> None:
        self._record("warning", event, **kwargs)


class _ExplodingMaterialsClient:
    """一旦被调用就失败：用来证明"闲聊短路后完全没有检索"。"""

    def get_recent(self, **kwargs):  # pragma: no cover - 只作为断言哨兵
        raise AssertionError("闲聊不应触发全库检索")


def _ctx(question: str, *, hints: list[str] | None = None) -> RunContext:
    return RunContext(
        session_id="s-1",
        user_id="7",
        task_id="0",
        goal="ask",
        question=question,
        hint_material_ids=list(hints or []),
    )


# ---------------------------------------------------------------- 确定性分支


@pytest.mark.parametrize("text", ["你好", "您好！", "hello", "在吗？", "谢谢", "辛苦了", "你是谁"])
def test_greetings_are_chat_without_llm_call(text: str) -> None:
    client = _FakeClient('{"intent":"task"}')
    stub = _Stub(client)

    assert stub._classify_intent(_ctx(text)) == "chat"
    assert client.calls == []  # 寒暄不该花模型调用


@pytest.mark.parametrize(
    "text",
    [
        "上次复盘会的结论是什么",
        "927 这份材料的待办有哪些",
        "这个项目的风险",
        "谁负责跟进这件事",
    ],
)
def test_material_keywords_are_task_without_llm_call(text: str) -> None:
    client = _FakeClient('{"intent":"chat"}')
    stub = _Stub(client)

    assert stub._classify_intent(_ctx(text)) == "task"
    assert client.calls == []


def test_hint_materials_force_task_without_llm_call() -> None:
    client = _FakeClient('{"intent":"chat"}')
    stub = _Stub(client)

    assert stub._classify_intent(_ctx("那个怎么样了", hints=["927"])) == "task"
    assert client.calls == []


def test_long_sentence_is_task_without_llm_call() -> None:
    client = _FakeClient('{"intent":"chat"}')
    stub = _Stub(client)

    assert stub._classify_intent(_ctx("我想确认一下昨天那场沟通里对齐的方案")) == "task"
    assert client.calls == []


def test_single_character_is_unclear_without_llm_call() -> None:
    client = _FakeClient('{"intent":"chat"}')
    stub = _Stub(client)

    assert stub._classify_intent(_ctx("嗯")) == "unclear"
    assert client.calls == []


# ---------------------------------------------------------------- 模型分支


def test_short_ambiguous_sentence_uses_model_and_returns_chat() -> None:
    client = _FakeClient('{"intent":"chat"}')
    stub = _Stub(client)

    assert stub._classify_intent(_ctx("今天好累啊哈哈")) == "chat"
    assert len(client.calls) == 1
    sent = client.calls[0]
    assert sent["temperature"] == 0.0
    assert sent["user_id"] == "7"
    assert str(sent["task_id"]) == "0"  # 非数字锚点归零，避免拿假 id 打 A
    assert "今天好累啊哈哈" in sent["messages"][0]["content"]


def test_model_can_answer_unclear() -> None:
    stub = _Stub(_FakeClient('{"intent":"unclear"}'))

    assert stub._classify_intent(_ctx("那个东西呢")) == "unclear"


def test_model_answer_wrapped_in_prose_still_parses() -> None:
    stub = _Stub(_FakeClient('判断如下：\n{"intent": "chat"}\n以上。'))

    assert stub._classify_intent(_ctx("随便聊聊")) == "chat"


def test_unknown_intent_falls_back_to_task() -> None:
    stub = _Stub(_FakeClient('{"intent":"maybe"}'))

    assert stub._classify_intent(_ctx("随便聊聊")) == "task"


def test_garbage_output_falls_back_to_task() -> None:
    stub = _Stub(_FakeClient("我无法判断"))

    assert stub._classify_intent(_ctx("随便聊聊")) == "task"


def test_client_error_falls_back_to_task() -> None:
    stub = _Stub(_FakeClient(error=RuntimeError("boom")))

    assert stub._classify_intent(_ctx("随便聊聊")) == "task"


def test_missing_client_falls_back_to_task() -> None:
    stub = _Stub(None)

    assert stub._classify_intent(_ctx("随便聊聊")) == "task"


# ---------------------------------------------------------------- 短路不检索


def test_chat_short_circuits_retrieval_and_leaves_no_sources() -> None:
    stub = _Stub(None)
    stub.materials_client = _ExplodingMaterialsClient()
    ctx = _ctx("你好")

    stub._step_retrieve_materials(ctx)

    assert ctx.artifact is not None
    assert ctx.artifact["sources"] == []
    assert ctx.artifact["action_items"] == []
    assert ctx.material_ids == []


def test_unclear_short_circuits_retrieval_and_asks_back() -> None:
    stub = _Stub(None)
    stub.materials_client = _ExplodingMaterialsClient()
    ctx = _ctx("嗯")

    stub._step_retrieve_materials(ctx)

    assert ctx.artifact is not None
    assert "不太确定" in ctx.artifact["summary"]
    assert ctx.artifact["sources"] == []