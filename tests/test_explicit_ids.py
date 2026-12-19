"""D-414：问题里直呼材料编号时，直接把它当指定材料。

- "927 和 928 对退避间隔的改法有什么不同" → 两份材料都进上下文（对比题）；
- "930 里有没有提到预算" → 指定 930，让模型回答"有没有"；
- 只认该用户真实存在的材料，避免把"48 小时"里的 48 当材料。
"""

from __future__ import annotations

import json

import pytest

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


class _Store:
    def __init__(self) -> None:
        self.meta: dict[str, str] = {}

    def list_sessions(self, user_id: str, *, limit: int = 20):
        return []

    def get_meta(self, session_id: str, key: str):
        return self.meta.get(f"{session_id}:{key}")

    def set_meta(self, session_id: str, key: str, value) -> None:
        self.meta[f"{session_id}:{key}"] = str(value)


class _Materials:
    def __init__(self, items) -> None:
        self.items = items

    def get_recent(self, *, user_id: str, limit: int = 50, offset: int = 0):
        return self.items[offset:offset + limit]


class _Stub(StepExecutionMixin):
    def __init__(self, items, selected=None) -> None:
        self.materials_client = _Materials(items)
        self.store = _Store()
        self.log = _Log()
        self.extract_actions_tool = None
        self._selected = selected

    def _select_relevant(self, ctx, candidates):  # type: ignore[override]
        if self._selected is not None:
            return self._selected
        return [str(candidates[0].get("task_id"))]


def _item(task_id: str, summary: str) -> dict:
    return {"task_id": task_id, "title": f"材料{task_id}", "summary": summary,
            "created_at": "2026-12-17T03:00:00Z", "updated_at": "2026-12-17T03:00:00Z"}


ITEMS = [
    _item("927", "支付重试改指数退避，15 秒/1 分钟/5 分钟三档"),
    _item("928", "调度器联调，退避间隔拟改 30 秒起步"),
    _item("930", "直播预告与尾款工单"),
    _item("48", "与问题无关的材料48"),
]


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE", {})
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE_TTL_S", 0.0)


def _ctx(question: str) -> RunContext:
    return RunContext(session_id="s-exp", user_id="1", task_id="0", goal="ask", question=question)


def test_two_explicit_ids_go_into_materials_for_comparison() -> None:
    stub = _Stub(ITEMS)

    ctx = _ctx("927 和 928 对退避间隔的改法有什么不同？")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == ["927", "928"]
    trace = json.loads(stub.store.meta[f"{ctx.session_id}:retrieval_trace"])
    assert trace["explicit_ids"] == ["927", "928"]
    assert any(name == "explicit_materials" for name, _ in stub.log.events)


def test_single_explicit_id_with_question_word() -> None:
    stub = _Stub(ITEMS)

    ctx = _ctx("930 里有没有提到预算？")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == ["930"]


def test_number_not_a_material_is_not_treated_as_id() -> None:
    stub = _Stub(ITEMS)

    ctx = _ctx("48 小时的目标是多少？")
    stub._step_retrieve_materials(ctx)

    trace = json.loads(stub.store.meta[f"{ctx.session_id}:retrieval_trace"])
    assert trace.get("explicit_ids") is None


def test_explicit_id_ignored_when_not_in_library() -> None:
    stub = _Stub(ITEMS)

    ctx = _ctx("999 里有没有提到预算？")
    stub._step_retrieve_materials(ctx)

    trace = json.loads(stub.store.meta[f"{ctx.session_id}:retrieval_trace"])
    assert trace.get("explicit_ids") is None