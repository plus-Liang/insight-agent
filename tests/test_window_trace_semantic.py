"""D-406/D-407/D-408：
- 邻近窗口：问题说"刚才那段"时，第一份材料多取片段，并裁成命中处前后各 3 段；
- 检索轨迹：意图/时间窗/BM25 命中/闸结果/最终材料落 run_meta；
- 语义兜底：BM25 零命中时用本地向量再召回（模型不可用则跳过）。
"""

from __future__ import annotations

import json

import pytest

from app.orchestrator import steps as steps_module
from app.orchestrator.context import build_multi_context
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
        self.sessions: list[dict] = []

    def list_sessions(self, user_id: str, *, limit: int = 20):
        return self.sessions

    def get_meta(self, session_id: str, key: str):
        return self.meta.get(f"{session_id}:{key}")

    def set_meta(self, session_id: str, key: str, value) -> None:
        self.meta[f"{session_id}:{key}"] = str(value)


class _Materials:
    def __init__(self, items) -> None:
        self.items = items

    def get_recent(self, *, user_id: str, limit: int = 50, offset: int = 0):
        return self.items[offset:offset + limit]


class _MaterialTool:
    """记录调用参数；按需返回 20 段片段（第 10 段含"联调"）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int | None]] = []

    def run(self, task_id, user_id, *, snippet_limit=None):
        self.calls.append((str(task_id), snippet_limit))
        snippets = [
            {"text": ("第10段：调度器联调本周进行，下周五出结果。"
                      if index == 10 else f"第{index}段：别的内容。")}
            for index in range(1, 21)
        ]
        return {
            "task": {"task_id": task_id, "status": "DONE", "display_name": "材料"},
            "result": {"summary": "摘要", "keypoints": [], "snippets": snippets},
        }


class _Stub(StepExecutionMixin):
    def __init__(self, materials=None, tool=None, selected=None, gate_queue=None) -> None:
        self.materials_client = _Materials(materials or [])
        self.get_material_tool = tool
        self.store = _Store()
        self.log = _Log()
        self.extract_actions_tool = None
        self._selected = selected
        self._gate_queue = list(gate_queue or [])

    def _select_relevant(self, ctx, candidates):  # type: ignore[override]
        if self._gate_queue:
            return self._gate_queue.pop(0)
        if self._selected is not None:
            return self._selected
        return [str(candidates[0].get("task_id"))]


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE", {})
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE_TTL_S", 0.0)


def _ctx(question: str) -> RunContext:
    return RunContext(session_id="s-win", user_id="1", task_id="0", goal="ask", question=question)


# ---------------------------------------------------------------- 邻近窗口


def test_window_question_requests_more_snippets_and_sets_span() -> None:
    tool = _MaterialTool()
    stub = _Stub(materials=[], tool=tool)
    ctx = _ctx("刚才那段联调讲了什么？")
    ctx.material_ids = ["900"]

    stub._step_load_materials(ctx)

    assert tool.calls == [("900", 20)]
    assert ctx.window_task_id == "900"
    assert ctx.window_span == (7, 13)  # 命中第 10 段，前后各 3 段


def test_non_window_question_keeps_default_limit() -> None:
    tool = _MaterialTool()
    stub = _Stub(materials=[], tool=tool)
    ctx = _ctx("联调进展到哪一步了？")
    ctx.material_ids = ["900"]

    stub._step_load_materials(ctx)

    assert tool.calls == [("900", 8)]
    assert ctx.window_span is None


def test_window_span_filters_context_but_keeps_original_indexes() -> None:
    tool = _MaterialTool()
    material = tool.run("900", "1", snippet_limit=20)

    context = build_multi_context([material], "刚才那段联调讲了什么", window=("900", 7, 13))

    snippets = context["materials"][0]["snippets"]
    assert [item["index"] for item in snippets] == list(range(7, 14))
    assert any("联调" in item["text"] for item in snippets)


# ---------------------------------------------------------------- 检索轨迹


def _item(task_id: str, summary: str, created: str = "2026-12-17T03:00:00Z") -> dict:
    return {"task_id": task_id, "title": f"材料{task_id}", "summary": summary,
            "created_at": created, "updated_at": created}


def test_retrieval_trace_is_written_to_meta() -> None:
    stub = _Stub(materials=[_item("900", "调度器联调本周进行")])

    ctx = _ctx("联调进展到哪一步了？")
    stub._step_retrieve_materials(ctx)

    raw = stub.store.meta[f"{ctx.session_id}:retrieval_trace"]
    trace = json.loads(raw)
    assert trace["intent"] == "answer"
    assert trace["final_ids"] == ["900"]
    assert trace["bm25_top"][0]["task_id"] == "900"
    assert trace["gate"] == ["900"]
    assert any(name == "retrieval_trace" for name, _ in stub.log.events)


def test_trace_records_time_window_when_filtered() -> None:
    stub = _Stub(materials=[_item("901", "十月复盘会结论", created="2026-11-15T03:00:00Z")])

    ctx = _ctx("上个月那个复盘会说了什么？")
    stub._step_retrieve_materials(ctx)

    trace = json.loads(stub.store.meta[f"{ctx.session_id}:retrieval_trace"])
    assert trace["time_window"] == "上个月"


# ---------------------------------------------------------------- 语义兜底


class _FakeEmbedder:
    """固定向量：查询 [1,0]；A 同向（cos=1），B/C 正交。"""

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        vectors = []
        for text in texts:
            if "薛定谔" in text or "量子" in text:
                vectors.append([1.0, 0.0])
            else:
                vectors.append([0.0, 1.0])
        return vectors


def test_semantic_fallback_recalls_when_bm25_finds_nothing(monkeypatch) -> None:
    embedder = _FakeEmbedder()
    monkeypatch.setattr(steps_module, "_get_embedder", lambda: embedder)
    items = [
        _item("900", "量子纠缠实验记录"),
        _item("901", "客户拜访纪要"),
    ]
    stub = _Stub(materials=items)

    ctx = _ctx("薛定谔的猫到底死没死")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == ["900"]
    trace = json.loads(stub.store.meta[f"{ctx.session_id}:retrieval_trace"])
    assert trace["semantic_fallback"] is True
    assert any(name == "semantic_fallback_used" for name, _ in stub.log.events)


def test_semantic_fallback_skipped_when_embedder_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(steps_module, "_get_embedder", lambda: None)
    stub = _Stub(materials=[_item("900", "量子纠缠实验记录")])

    ctx = _ctx("薛定谔的猫到底死没死")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == []
    trace = json.loads(stub.store.meta[f"{ctx.session_id}:retrieval_trace"])
    assert trace["semantic_fallback"] is False


def test_semantic_fallback_runs_after_gate_rejects_bm25_candidates(monkeypatch) -> None:
    """D-411：BM25 有候选但被闸全否，也要跑语义兜底（不再只在零命中时跑）。"""
    class _Embedder:
        def embed(self, texts):
            vectors = []
            for text in texts:
                if "整理" in text or "目标" in text:
                    vectors.append([1.0, 0.0])
                else:
                    vectors.append([0.0, 1.0])
            return vectors

    monkeypatch.setattr(steps_module, "_get_embedder", lambda: _Embedder())
    items = [
        _item("901", "会议纪要，客户记录"),   # BM25 会命中（与问题共享"会议/记录"）
        _item("900", "目标材料"),              # BM25 不中，靠语义召回
    ]
    stub = _Stub(materials=items, gate_queue=[[], ["900"]])

    ctx = _ctx("会议记录怎么整理")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids == ["900"]
    trace = json.loads(stub.store.meta[f"{ctx.session_id}:retrieval_trace"])
    assert trace["semantic_fallback"] is True
    assert trace["semantic_trigger"] == "gate_rejected"
    assert "900" in trace["semantic_candidates"]


def test_semantic_candidates_are_capped_at_twenty(monkeypatch) -> None:
    class _ManyEmbedder:
        def embed(self, texts):
            return [[1.0, 0.0] if ("薛定谔" in text or "量子" in text) else [0.0, 1.0]
                    for text in texts]

    monkeypatch.setattr(steps_module, "_get_embedder", lambda: _ManyEmbedder())
    items = [_item(str(1000 + index), f"量子记录{index}") for index in range(30)]
    stub = _Stub(materials=items)
    seen_sizes: list[int] = []

    def gate(ctx, candidates):
        seen_sizes.append(len(candidates))
        return [str(candidates[0].get("task_id"))]

    stub._select_relevant = gate  # type: ignore[assignment]

    ctx = _ctx("薛定谔的猫到底死没死")
    stub._step_retrieve_materials(ctx)

    assert ctx.material_ids
    assert seen_sizes and max(seen_sizes) <= 20
    trace = json.loads(stub.store.meta[f"{ctx.session_id}:retrieval_trace"])
    assert len(trace["semantic_candidates"]) <= 20


def test_gate_sees_all_twenty_candidates(monkeypatch) -> None:
    """D-411 回归：闸的 prompt 必须包含第 10–20 条候选（原来硬截前 8 条）。"""

    class _Client:
        def __init__(self) -> None:
            self.prompts: list[str] = []

        def chat(self, **kwargs):
            self.prompts.append(kwargs["messages"][0]["content"])
            from app.a_client import ChatResult

            return ChatResult(content='{"ids": []}', model="fake", usage={"total_tokens": 1})

    stub = _Stub()
    stub.client = _Client()
    candidates = [_item(str(2000 + index), f"候选材料{index}") for index in range(20)]

    # 走真实实现（_Stub 覆盖了 _select_relevant 用于编排测试）
    StepExecutionMixin._select_relevant(stub, _ctx("随便问点什么"), candidates)

    prompt = stub.client.prompts[0]
    assert "[2010]" in prompt and "[2019]" in prompt
