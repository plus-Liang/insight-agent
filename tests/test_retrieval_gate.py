"""检索相关性闸（D-386）：
- 闸偶发空回答 → 立刻重试一次；
- 两次都失败 → 只保留 BM25 排名最高、且与问题至少共享 1 个 2-gram 的那一条；
- 闸明确返回 [] → 尊重模型判断，不兜底。
"""

from __future__ import annotations

import pytest

from app.a_client import ChatResult
from app.orchestrator import steps as steps_module
from app.orchestrator.plan import RunContext
from app.orchestrator.steps import StepExecutionMixin


class _Log:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def info(self, event: str, **kwargs) -> None:
        self.events.append((event, kwargs))

    def warning(self, event: str, **kwargs) -> None:
        self.events.append((event, kwargs))


class _Materials:
    """返回固定材料清单（够 ``_fetch_all_materials`` 用）。"""

    def __init__(self, items) -> None:
        self.items = items

    def get_recent(self, *, user_id: str, limit: int = 50, offset: int = 0):
        return self.items[offset:offset + limit]


class _Chat:
    def __init__(self, replies) -> None:
        self.replies = list(replies)
        self.calls = 0

    def chat(self, **kwargs):
        self.calls += 1
        reply = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        return ChatResult(content=reply, model="fake")


class _Tool:
    def __init__(self, client) -> None:
        self._client = client


class _Stub(StepExecutionMixin):
    def __init__(self, materials, chat_client=None, selected="unset") -> None:
        self.materials_client = materials
        self.extract_actions_tool = _Tool(chat_client)
        self.log = _Log()
        self._selected = selected

    def _select_relevant(self, ctx, candidates):  # type: ignore[override]
        if self._selected == "unset":
            return super()._select_relevant(ctx, candidates)
        return self._selected


MATERIALS = [
    {"task_id": "928", "title": "联调进度同步", "summary": "调度器联调进展：现在到哪一步——下周五出结果，报告需含退避间隔对比数据。"},
    {"task_id": "103", "title": "t34-e2.wav", "summary": "这种项目最好能够集学术研究，然后是科技与产业，现在很多事放在学校。"},
    {"task_id": "136", "title": "paste.txt", "summary": "项目组周一晨会：本周重点是完成支付模块联调，后端由老王负责。"},
    {"task_id": "55", "title": "菜谱", "summary": "红烧肉先炒糖色再小火慢炖，收汁前放盐。"},
]
# 语料小，BM25 的 IDF 不稳定；断言前先确认排名前提（否则说明测试数据不具代表性）

QUESTION = "上次那个联调现在进展到哪一步了？"


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE", {})
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE_TTL_S", 0.0)


def _ctx(question: str = QUESTION) -> RunContext:
    return RunContext(session_id="s", user_id="1", task_id="0", goal="ask", question=question)


def test_gate_failure_keeps_only_top_ranked_gram_match() -> None:
    # 旧规则会返回 103（命中"现在"等 ≥2 个弱 2-gram）；新规则只认排名第一的 928。
    stub = _Stub(_Materials(MATERIALS), _Chat([""]), selected=None)

    ctx = _ctx()
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == ["928"]


def test_gate_failure_without_any_gram_match_returns_nothing() -> None:
    stub = _Stub(_Materials(MATERIALS), _Chat([""]), selected=None)

    ctx = _ctx("量子计算机的退相干时间是多少？")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == []
    assert "没有找到" in ctx.artifact["summary"]
    assert ctx.artifact["sources"] == []


def test_gate_empty_list_from_model_is_respected() -> None:
    stub = _Stub(_Materials(MATERIALS), _Chat([""]), selected=[])

    ctx = _ctx()
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == []


def test_gate_result_is_used_when_model_answers() -> None:
    stub = _Stub(_Materials(MATERIALS), _Chat([""]), selected=["928", "136"])

    ctx = _ctx()
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == ["928", "136"]
    assert ctx.task_id == "928"  # 锚点用命中的第一条


def test_gate_retries_once_after_empty_reply() -> None:
    chat = _Chat(["", '{"ids": [928, 136]}'])
    stub = _Stub(_Materials(MATERIALS), chat)

    ids = stub._select_relevant(_ctx(), MATERIALS[:2])

    assert ids == ["928"]
    assert chat.calls == 2


def test_gate_retries_once_after_exception() -> None:
    chat = _Chat([RuntimeError("boom"), '{"ids": [103]}'])
    stub = _Stub(_Materials(MATERIALS), chat)

    ids = stub._select_relevant(_ctx(), MATERIALS[:2])

    assert ids == ["103"]
    assert chat.calls == 2


def test_gate_gives_up_after_two_failures_and_logs() -> None:
    chat = _Chat(["", ""])
    stub = _Stub(_Materials(MATERIALS), chat)

    assert stub._select_relevant(_ctx(), MATERIALS[:2]) is None
    assert chat.calls == 2
    events = [payload.get("extra", payload) for name, payload in stub.log.events
              if name == "relevance_gate_failed"]
    assert events and events[0]["error"] == "empty_reply"
    assert events[0]["session_id"] == "s"


def test_gate_filters_ids_not_in_candidates() -> None:
    stub = _Stub(_Materials(MATERIALS), _Chat(['{"ids": [999, 103]}']))

    assert stub._select_relevant(_ctx(), MATERIALS[:2]) == ["103"]
