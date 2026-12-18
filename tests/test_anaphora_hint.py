"""D-390：纯指代提问用「最近会话材料」+ 相关性闸指认。

覆盖：
- 指代句 + 有最近材料 → 闸在这几条里指认（BM25 对纯指代无能为力，所以要直接给候选）；
- 指代句 + 没有最近材料 → 退回原来的全库检索，无命中仍是"没找到"；
- 非指代句 → 不注入候选，行为与 D-382 一致；
- 存储异常 → 静默跳过，不拖垮检索；
- 本轮用到的材料写进会话元数据，供下一轮指认。
"""

from __future__ import annotations

import json

import pytest

from app.orchestrator import steps as steps_module
from app.orchestrator.plan import RunContext
from app.orchestrator.steps import StepExecutionMixin, _is_latest_anaphora, _looks_anaphoric


class _Log:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def info(self, event: str, **kwargs) -> None:
        self.events.append((event, kwargs))

    def warning(self, event: str, **kwargs) -> None:
        self.events.append((event, kwargs))


class _Store:
    """最小 Store：list_sessions + get_meta + set_meta（列名按真表：主键是 id）。"""

    def __init__(self, sessions: list[dict], metas: dict[str, str], *, boom: bool = False) -> None:
        self.sessions = sessions
        self.metas = metas
        self.boom = boom
        self.written: dict[tuple[str, str], str] = {}

    def list_sessions(self, user_id: str, *, limit: int = 20):
        if self.boom:
            raise RuntimeError("db down")
        return self.sessions[:limit]

    def get_meta(self, session_id: str, key: str):
        if self.boom:
            raise RuntimeError("db down")
        raw = self.metas.get(session_id)
        return raw if key == "material_ids" else None

    def set_meta(self, session_id: str, key: str, value) -> None:
        self.written[(session_id, key)] = str(value)


class _Materials:
    def __init__(self, items) -> None:
        self.items = items

    def get_recent(self, *, user_id: str, limit: int = 50, offset: int = 0):
        return self.items[offset:offset + limit]


class _Stub(StepExecutionMixin):
    def __init__(self, materials, store) -> None:
        self.materials_client = materials
        self.store = store
        self.log = _Log()
        self.extract_actions_tool = None  # 分流/闸都不需要模型

    def _select_relevant(self, ctx, candidates):  # type: ignore[override]
        return [str(candidates[0].get("task_id"))]


MATERIALS = [
    {"task_id": "928", "title": "调度器联调进展", "summary": "联调本周进行，下周五出结果。"},
    {"task_id": "927", "title": "支付重试迭代规划", "summary": "支付重试改造待评审后联调。"},
    {"task_id": "55", "title": "菜谱", "summary": "红烧肉先炒糖色再小火慢炖。"},
]


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE", {})
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE_TTL_S", 0.0)


def _ctx(question: str, session_id: str = "s-new") -> RunContext:
    return RunContext(session_id=session_id, user_id="1", task_id="0", goal="ask",
                      question=question)


def test_anaphora_sentence_detected() -> None:
    assert _looks_anaphoric("上次那个会说了什么") is True
    assert _looks_anaphoric("刚才那份材料里对账到几号") is True
    assert _looks_anaphoric("联调现在什么进度") is False
    assert _looks_anaphoric("") is False
    assert _looks_anaphoric("那个" + "很长的句子" * 20) is False  # 超长不算纯指代


def test_anaphoric_question_resolves_to_recent_material_via_gate() -> None:
    store = _Store(
        sessions=[{"id": "s-old"}, {"id": "s-new"}],
        metas={"s-old": json.dumps(["927", "928"])},
    )
    stub = _Stub(_Materials(MATERIALS), store)

    # 带实词（材料/结论）→ 不算"最近一次"式指代，要走相关性闸挑
    ctx = _ctx("刚才那份材料的联调结论")
    stub._step_retrieve_materials(ctx)

    # 指代句里没有可检索实词，只能靠"最近用过的材料" + 闸指认
    assert ctx.material_ids == ["927"]
    assert any(name == "anaphora_resolved" for name, _ in stub.log.events)
    assert ctx.hint_material_ids == []  # 不污染审计字段


def test_latest_anaphora_takes_newest_material_without_model_call() -> None:
    store = _Store(
        sessions=[{"id": "s-old"}],
        metas={"s-old": json.dumps(["927", "928"])},
    )
    stub = _Stub(_Materials(MATERIALS), store)
    calls: list = []
    stub._select_relevant = lambda ctx, candidates: calls.append(candidates) or ["55"]

    ctx = _ctx("上次那个会说了什么？")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == ["927"]  # 最近一次用过的材料，按会话倒序
    assert calls == []  # 没有花模型调用
    assert any(name == "anaphora_latest" for name, _ in stub.log.events)


def test_latest_anaphora_detection_excludes_hints_with_content_words() -> None:
    assert _is_latest_anaphora("上次那个会说了什么？") is True
    assert _is_latest_anaphora("上次那个复盘会的结论是什么？") is False  # 有实词"复盘"
    assert _is_latest_anaphora("联调现在什么进度") is False
    assert _is_latest_anaphora("上次那个会说了什么" + "然后呢" * 6) is False  # 太长


def test_recent_material_ids_skips_current_session_and_dedupes() -> None:
    store = _Store(
        sessions=[{"id": "s-new"}, {"id": "s1"}, {"id": "s2"}, {"id": "s3"}],
        metas={"s1": json.dumps(["928", "927"]), "s2": json.dumps(["927", "55"]),
               "s3": json.dumps(["300"])},
    )
    stub = _Stub(_Materials(MATERIALS), store)

    ids = stub._recent_material_ids(_ctx("上次那个会"), limit=3)

    assert ids == ["928", "927", "55"]  # 去重 + 按时间倒序 + 截断


def test_anaphoric_question_without_recent_materials_still_says_not_found() -> None:
    stub = _Stub(_Materials(MATERIALS), _Store(sessions=[], metas={}))

    ctx = _ctx("上次那个会说了什么")
    stub._step_retrieve_materials(ctx)

    assert ctx.hint_material_ids == []
    assert ctx.material_ids == []
    assert "没有找到" in ctx.artifact["summary"]


def test_non_anaphoric_question_does_not_inject_candidates() -> None:
    store = _Store(
        sessions=[{"id": "s-old"}],
        metas={"s-old": json.dumps(["55"])},
    )
    stub = _Stub(_Materials(MATERIALS), store)

    ctx = _ctx("联调现在什么进度")
    stub._step_retrieve_materials(ctx)

    assert ctx.hint_material_ids == []


def test_store_failure_does_not_break_retrieval() -> None:
    stub = _Stub(_Materials(MATERIALS), _Store(sessions=[], metas={}, boom=True))

    ctx = _ctx("上次那个会说了什么")
    stub._step_retrieve_materials(ctx)

    assert ctx.hint_material_ids == []


def test_resolved_materials_are_remembered_for_next_turn() -> None:
    store = _Store(
        sessions=[{"id": "s-old"}, {"id": "s-new"}],
        metas={"s-old": json.dumps(["927"])},
    )
    stub = _Stub(_Materials(MATERIALS), store)

    ctx = _ctx("上次那个会说了什么")
    stub._step_retrieve_materials(ctx)

    # 下一轮"上次那个会"要能指认到这一轮用过的材料
    assert json.loads(store.written[("s-new", "material_ids")]) == ["927"]
