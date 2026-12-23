"""D-420：列表型问题（"今天有哪些材料"）直接列材料，不做内容检索、不调模型。"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from app.orchestrator import steps as steps_module
from app.orchestrator.plan import RunContext
from app.orchestrator.steps import StepExecutionMixin
from app.orchestrator.timefilter import TZ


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
        return None

    def set_meta(self, session_id: str, key: str, value) -> None:
        self.meta[f"{session_id}:{key}"] = str(value)


class _Materials:
    def __init__(self, items) -> None:
        self.items = items

    def get_recent(self, *, user_id: str, limit: int = 50, offset: int = 0):
        return self.items[offset:offset + limit]


class _Stub(StepExecutionMixin):
    def __init__(self, items) -> None:
        self.materials_client = _Materials(items)
        self.store = _Store()
        self.log = _Log()
        self.extract_actions_tool = None

    def _select_relevant(self, ctx, candidates):  # type: ignore[override]
        raise AssertionError("列表型问题不应走相关性闸/检索")


def _item(task_id: str, title: str, created: str) -> dict:
    return {"task_id": task_id, "title": title, "summary": f"{title}的摘要",
            "created_at": created, "updated_at": created}


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE", {})
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE_TTL_S", 0.0)


def _ctx(question: str) -> RunContext:
    return RunContext(session_id="s-list", user_id="1", task_id="0", goal="ask", question=question)


def test_list_question_lists_materials_without_retrieval() -> None:
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    stub = _Stub([
        _item("1022", "直播渠道先借平台", f"{today}T01:37:00+08:00"),
        _item("1020", "周会", f"{today}T00:30:00+08:00"),
    ])

    ctx = _ctx("今天有哪些材料？")
    stub._step_retrieve_materials(ctx)

    summary = ctx.artifact["summary"]
    assert "共 2 份材料" in summary
    assert "材料 #1022" in summary and "直播渠道先借平台" in summary
    assert [s["task_id"] for s in ctx.artifact["sources"]] == ["1022", "1020"]
    trace = json.loads(stub.store.meta[f"{ctx.session_id}:retrieval_trace"])
    assert trace["material_list"] is True
    assert any(name == "material_list_answered" for name, _ in stub.log.events)


def test_time_filter_limits_list_to_window() -> None:
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    stub = _Stub([
        _item("1022", "今天这场", f"{today}T01:37:00+08:00"),
        _item("0900", "上个月那场", "2026-11-10T10:00:00+08:00"),
    ])

    ctx = _ctx("今天有哪些材料？")
    stub._step_retrieve_materials(ctx)

    assert [s["task_id"] for s in ctx.artifact["sources"]] == ["1022"]


def test_list_phrase_with_content_question_still_retrieves() -> None:
    # "有哪些材料提到预算" 是内容问题，不能被列表意图截走
    assert steps_module._MATERIAL_LIST_PATTERN.match("今天有哪些材料提到预算") is None


def test_colloquial_list_phrasing_is_recognized() -> None:
    assert steps_module._MATERIAL_LIST_PATTERN.match("今天都录了哪些录音") is not None
    assert steps_module._MATERIAL_LIST_PATTERN.match("最近一共录过哪些材料？") is not None
