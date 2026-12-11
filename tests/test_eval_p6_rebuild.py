"""P6-C3 重建脚本单测：不连真 A、不跑真 LLM。"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import httpx
import pytest

from eval.p6 import rebuild_tasks
from eval.p6.a_client import (
    APublicClient,
    AEvalError,
    validate_base_url,
)
from eval.p6.dataset import (
    RebuildError,
    build_sample_plans,
    load_visible,
    rewrite_expected,
)


def _dataset() -> dict:
    return {
        "dataset": "p5-50",
        "version": 1,
        "samples": [
            {
                "id": "p5-001",
                "scene": "meeting",
                "goal": "action_items",
                "materials": [
                    {
                        "task_key": "M1",
                        "scene": "meeting",
                        "title": "第一场",
                        "transcript": "M1 第一行\nM1 第二行",
                    },
                    {
                        "task_key": "M2",
                        "scene": "meeting",
                        "title": "第二场",
                        "transcript": "M2 第一行",
                    },
                ],
                "expected": {
                    "summary": "摘要一",
                    "action_items": [
                        {"id": "a1", "who": "李四", "what": "当前项", "source_task_id": None},
                        {"id": "a2", "who": "王五", "what": "带入项", "source_task_id": "M1"},
                    ],
                    "notes": ["备注一"],
                },
            },
            {
                "id": "p5-002",
                "scene": "course",
                "goal": "weekly",
                "materials": [
                    {
                        "task_key": "M1",
                        "scene": "course",
                        "title": "课程",
                        "transcript": "课程文本",
                    }
                ],
                "expected": {
                    "summary": "摘要二",
                    "action_items": [
                        {"id": "a1", "who": "张三", "what": "唯一项", "source_task_id": None}
                    ],
                    "notes": [],
                },
            },
        ],
    }


def _visible() -> dict:
    return {
        "dataset": "p5-50-visible",
        "samples": [
            {
                "id": "p5-001",
                "materials": [
                    {"task_key": "M1", "task_id": 927},
                    {"task_key": "M2", "task_id": 928},
                ],
            },
            {
                "id": "p5-002",
                "materials": [{"task_key": "M1", "task_id": 929}],
            },
        ],
    }


class FakeClient:
    base_url = "http://127.0.0.1:18117"

    def __init__(self, *, reused: bool = False) -> None:
        self.reused = reused
        self.next_id = 1000
        self.texts: dict[int, str] = {}
        self.scene_calls: list[tuple[int, str]] = []

    def create_paste_task(self, text: str) -> dict:
        self.next_id += 1
        self.texts[self.next_id] = text
        return {"task_id": self.next_id, "reused": self.reused, "status": "PENDING"}

    def wait_done(self, task_id: int, *, timeout_s: float = 240.0) -> dict:
        return {
            "task_id": task_id,
            "status": "DONE",
            "transcript": self.texts[task_id],
            "scene": "meeting",
        }

    def force_scene(self, task_id: int, scene: str) -> dict:
        self.scene_calls.append((task_id, scene))
        return {"task_id": task_id, "scene": scene}


def _plans(limit: int | None = None, offset: int = 0):
    return build_sample_plans(_dataset(), load_visible(_visible()), limit=limit, offset=offset)


# ---------------- URL 闸 ----------------

def test_validate_base_url_accepts_isolation_stack():
    assert validate_base_url("http://127.0.0.1:18117") == "http://127.0.0.1:18117"
    assert validate_base_url("http://localhost:18117/") == "http://localhost:18117"


@pytest.mark.parametrize(
    "value",
    [
        "http://127.0.0.1:8080",
        "http://localhost:8080",
        "http://127.0.0.1:9999",
        "http://192.168.1.10:18117",
        "http://127.0.0.1:18117/api",
        "https://user:pass@127.0.0.1:18117",
        "",
    ],
)
def test_validate_base_url_rejects_non_isolation(value: str):
    with pytest.raises(ValueError):
        validate_base_url(value)


# ---------------- 输入校验 / 映射 ----------------

def test_build_sample_plans_limit_and_offset():
    assert len(_plans()) == 2
    assert [p["sample"]["id"] for p in _plans(limit=1)] == ["p5-001"]
    assert [p["sample"]["id"] for p in _plans(limit=1, offset=1)] == ["p5-002"]


def test_build_sample_plans_rejects_unknown_source_id():
    dataset = _dataset()
    dataset["samples"][0]["expected"]["action_items"][0]["source_task_id"] = "M9"
    with pytest.raises(RebuildError):
        build_sample_plans(dataset, load_visible(_visible()))


def test_rewrite_expected_maps_null_to_current_and_keeps_other_fields():
    sample = _dataset()["samples"][0]
    out = rewrite_expected(
        sample["expected"],
        new_ids={"M1": 9001, "M2": 9002},
        old_to_new={927: 9001, 928: 9002},
        current_key="M2",
    )
    assert out["action_items"][0]["source_task_id"] == 9002
    assert out["action_items"][1]["source_task_id"] == 9001
    assert out["summary"] == sample["expected"]["summary"]
    assert out["notes"] == sample["expected"]["notes"]
    assert [i["id"] for i in out["action_items"]] == ["a1", "a2"]


def test_rewrite_expected_maps_numeric_old_id():
    expected = {"summary": "s", "action_items": [{"source_task_id": "927"}], "notes": []}
    out = rewrite_expected(
        expected, new_ids={"M1": 9001}, old_to_new={927: 9001}, current_key="M1"
    )
    assert out["action_items"][0]["source_task_id"] == 9001


# ---------------- 端到端（假 client） ----------------

def _run(plans, tmp_path: Path, *, client=None, **kwargs):
    client = client or FakeClient()
    out = tmp_path / "p6.json"
    mapping = tmp_path / "p6-mapping.json"
    payload = rebuild_tasks.run_rebuild(
        plans,
        client=client,
        out=out,
        mapping_out=mapping,
        source_sha256="abc123",
        log=lambda *_a, **_k: None,
        **kwargs,
    )
    return payload, json.loads(out.read_text(encoding="utf-8")), json.loads(
        mapping.read_text(encoding="utf-8")
    ), client


def test_run_rebuild_output_schema_and_mapping(tmp_path: Path):
    payload, out, mapping, client = _run(_plans(), tmp_path)
    assert payload["dataset"] == "p6-50"
    assert payload["version"] == 1
    assert payload["frozen"] is True and payload["reviewed"] is True
    assert payload["source_sha256"] == "abc123"
    assert [s["id"] for s in payload["samples"]] == ["p5-001", "p5-002"]
    assert out["samples"][0]["materials"][1]["task_id"] == 1002
    assert out["samples"][1]["materials"][0]["task_id"] == 1003
    assert mapping["old_to_new"] == {"927": 1001, "928": 1002, "929": 1003}
    assert mapping["new_to_old"] == {"1001": 927, "1002": 928, "1003": 929}
    assert client.scene_calls[0] == (1001, "meeting")
    assert client.scene_calls[2] == (1003, "course")


def test_run_rebuild_only_source_task_id_changes(tmp_path: Path):
    _, out, _, _ = _run(_plans(), tmp_path)
    original = _dataset()["samples"][0]["expected"]
    rewritten = copy.deepcopy(out["samples"][0]["expected"])
    assert rewritten["action_items"][0]["source_task_id"] == 1002
    assert rewritten["action_items"][1]["source_task_id"] == 1001
    for before, after in zip(original["action_items"], rewritten["action_items"]):
        before = {k: v for k, v in before.items() if k != "source_task_id"}
        after = {k: v for k, v in after.items() if k != "source_task_id"}
        assert before == after


def test_run_rebuild_limit_writes_only_requested_samples(tmp_path: Path):
    payload, out, mapping, _ = _run(_plans(limit=1), tmp_path)
    assert len(payload["samples"]) == 1
    assert len(out["samples"][0]["materials"]) == 2
    assert mapping["count"] == 2


def test_run_rebuild_can_strip_transcripts(tmp_path: Path):
    payload, _, _, _ = _run(_plans(), tmp_path, strip_transcripts=True)
    assert "transcript" not in payload["samples"][0]["materials"][0]


def test_run_rebuild_refuses_reused_by_default(tmp_path: Path):
    with pytest.raises(RebuildError):
        _run(_plans(), tmp_path, client=FakeClient(reused=True))
    assert not (tmp_path / "p6.json").exists()


def test_run_rebuild_allows_reused_for_resume(tmp_path: Path):
    payload, _, _, _ = _run(
        _plans(), tmp_path, client=FakeClient(reused=True), allow_reused=True
    )
    assert len(payload["samples"]) == 2


# ---------------- CLI 闸 ----------------

def _write_inputs(tmp_path: Path) -> tuple[Path, Path]:
    set_path = tmp_path / "set.json"
    visible_path = tmp_path / "visible.json"
    set_path.write_text(json.dumps(_dataset(), ensure_ascii=False), encoding="utf-8")
    visible_path.write_text(json.dumps(_visible(), ensure_ascii=False), encoding="utf-8")
    return set_path, visible_path


def test_main_dry_run_does_not_create(tmp_path: Path, monkeypatch, capsys):
    set_path, visible_path = _write_inputs(tmp_path)
    out = tmp_path / "out.json"

    def _boom(*_a, **_k):
        raise AssertionError("dry-run 不应构造 APublicClient")

    monkeypatch.setattr(rebuild_tasks, "APublicClient", _boom)
    rc = rebuild_tasks.main(
        [
            "--base-url",
            "http://127.0.0.1:18117",
            "--set",
            str(set_path),
            "--visible",
            str(visible_path),
            "--out",
            str(out),
        ]
    )
    assert rc == 0
    assert not out.exists()
    assert "[dry-run]" in capsys.readouterr().out


def test_main_rejects_production_url(tmp_path: Path, capsys):
    set_path, visible_path = _write_inputs(tmp_path)
    rc = rebuild_tasks.main(
        [
            "--base-url",
            "http://127.0.0.1:8080",
            "--set",
            str(set_path),
            "--visible",
            str(visible_path),
            "--out",
            str(tmp_path / "out.json"),
        ]
    )
    assert rc == 2
    assert "8080" in capsys.readouterr().err


def test_main_allow_create_requires_token(tmp_path: Path, monkeypatch, capsys):
    set_path, visible_path = _write_inputs(tmp_path)
    monkeypatch.delenv("API_TOKEN", raising=False)
    rc = rebuild_tasks.main(
        [
            "--base-url",
            "http://127.0.0.1:18117",
            "--set",
            str(set_path),
            "--visible",
            str(visible_path),
            "--out",
            str(tmp_path / "out.json"),
            "--allow-create",
        ]
    )
    assert rc == 2
    assert "token" in capsys.readouterr().err.lower()


# ---------------- A 客户端请求形状（MockTransport） ----------------

def test_client_create_paste_posts_expected_payload():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"task_id": 77, "reused": False})

    client = APublicClient(
        "http://127.0.0.1:18117",
        "t",
        http_client=httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://127.0.0.1:18117",
        ),
    )
    try:
        payload = client.create_paste_task("材料")
    finally:
        client.close()
    assert payload["task_id"] == 77
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/api/v1/tasks"
    assert json.loads(seen[0].content) == {"text": "材料", "language": "zh"}
    assert seen[0].headers["Authorization"] == "Bearer t"


def test_client_force_scene_verifies_readback():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/scene"):
            return httpx.Response(202, json={"task_id": 9, "scene": "course", "status": "DONE"})
        return httpx.Response(
            200,
            json={"task_id": 9, "status": "DONE", "scene": "course", "transcript": "x"},
        )

    client = APublicClient(
        "http://127.0.0.1:18117",
        "t",
        http_client=httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://127.0.0.1:18117",
        ),
    )
    try:
        client.force_scene(9, "course")
    finally:
        client.close()
    assert "/api/v1/tasks/9/scene" in calls


def test_client_force_scene_mismatch_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/scene"):
            return httpx.Response(202, json={"task_id": 9, "scene": "meeting"})
        return httpx.Response(200, json={"task_id": 9, "status": "DONE", "scene": "meeting"})

    client = APublicClient(
        "http://127.0.0.1:18117",
        "t",
        http_client=httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="http://127.0.0.1:18117",
        ),
    )
    try:
        with pytest.raises(AEvalError):
            client.force_scene(9, "course")
    finally:
        client.close()