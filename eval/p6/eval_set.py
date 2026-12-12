"""P6-C3b 评测集读取与校验（``p6-50-eval.json``，无 transcript）。

校验口径：样本 id 唯一、scene/goal 合法、materials 1..2 条且 task_id 为正整数、
expected.action_items 的 ``source_task_id`` 必须落在本样本材料 task_id 内；
数据集必须 ``frozen=true``。任何结构问题直接拒绝运行（消息不含正文）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from eval.p6.semantic import ActionView

SCENES = {"meeting", "course", "shortvideo", "generic"}
GOALS = ("action_items", "weekly", "study_plan")
MAX_MATERIALS = 2


class EvalSetError(RuntimeError):
    """评测集缺失/结构不符（消息不含材料正文）。"""


@dataclass(frozen=True)
class Material:
    task_key: str
    task_id: int
    title: str = ""


@dataclass
class EvalSample:
    id: str
    scene: str
    goal: str
    materials: list[Material]
    expected: list[ActionView]
    expected_summary: str = ""
    expected_notes: list[str] = field(default_factory=list)

    @property
    def current_task_id(self) -> int:
        return self.materials[-1].task_id

    @property
    def m1_task_id(self) -> int:
        return self.materials[0].task_id

    @property
    def valid_source_ids(self) -> set[int]:
        """零编造口径：只允许当前任务或 M1（单材料时两者相同）。"""
        return {self.current_task_id, self.m1_task_id}

    @property
    def cross_material(self) -> bool:
        return len(self.materials) > 1

    @property
    def task_labels(self) -> str:
        return ", ".join(f"{item.task_key}={item.task_id}" for item in self.materials)


@dataclass
class EvalSet:
    path: Path
    sha256: str
    dataset: str
    version: Any
    frozen: bool
    reviewed: bool
    samples: list[EvalSample]

    @property
    def all_task_ids(self) -> set[int]:
        """评测集内全部真实任务 id（同用户/同场景集合），用于零编造来源校验。"""
        return {m.task_id for s in self.samples for m in s.materials}


def load_eval_set(path: str | Path) -> EvalSet:
    target = Path(path)
    if not target.is_file():
        raise EvalSetError(f"评测集不存在: {target}")
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise EvalSetError(f"评测集读取/解析失败：{type(exc).__name__}") from None
    if not isinstance(raw, dict):
        raise EvalSetError("评测集根必须是对象")
    if raw.get("frozen") is not True:
        raise EvalSetError("评测集未冻结（frozen != true），拒绝运行")
    samples_raw = raw.get("samples")
    if not isinstance(samples_raw, list) or not samples_raw:
        raise EvalSetError("评测集缺少非空 samples 数组")
    samples: list[EvalSample] = []
    seen_ids: set[str] = set()
    for sample_raw in samples_raw:
        sample = _parse_sample(sample_raw)
        if sample.id in seen_ids:
            raise EvalSetError(f"重复 sample id：{sample.id}")
        seen_ids.add(sample.id)
        samples.append(sample)
    return EvalSet(
        path=target,
        sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
        dataset=str(raw.get("dataset") or ""),
        version=raw.get("version"),
        frozen=True,
        reviewed=bool(raw.get("reviewed")),
        samples=samples,
    )


def _parse_sample(raw: Any) -> EvalSample:
    if not isinstance(raw, dict):
        raise EvalSetError("samples 存在非对象项")
    sid = raw.get("id")
    if not isinstance(sid, str) or not sid.strip():
        raise EvalSetError("sample.id 非法")
    scene = raw.get("scene")
    if scene not in SCENES:
        raise EvalSetError(f"{sid} 的 scene 非法：{scene!r}")
    goal = raw.get("goal")
    if goal not in GOALS:
        raise EvalSetError(f"{sid} 的 goal 非法：{goal!r}")
    materials_raw = raw.get("materials")
    if not isinstance(materials_raw, list) or not (1 <= len(materials_raw) <= MAX_MATERIALS):
        raise EvalSetError(f"{sid} 的 materials 必须是 1..{MAX_MATERIALS} 条")
    materials: list[Material] = []
    seen_tasks: set[int] = set()
    for index, item in enumerate(materials_raw, start=1):
        if not isinstance(item, dict):
            raise EvalSetError(f"{sid} 的 material 不是对象")
        task_key = item.get("task_key")
        expected_key = f"M{index}"
        if task_key != expected_key:
            raise EvalSetError(f"{sid} 的 task_key 必须是 {expected_key}（得到 {task_key!r}）")
        task_id = item.get("task_id")
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
            raise EvalSetError(f"{sid}/{task_key} 的 task_id 非法：{task_id!r}")
        if task_id in seen_tasks:
            raise EvalSetError(f"{sid} 的 task_id 重复：{task_id}")
        seen_tasks.add(task_id)
        materials.append(
            Material(task_key=task_key, task_id=task_id, title=str(item.get("title") or ""))
        )
    valid_ids = seen_tasks
    expected_raw = raw.get("expected")
    if not isinstance(expected_raw, dict):
        raise EvalSetError(f"{sid} 缺少 expected 对象")
    items = expected_raw.get("action_items", [])
    if not isinstance(items, list):
        raise EvalSetError(f"{sid} 的 expected.action_items 不是数组")
    expected: list[ActionView] = []
    seen_item_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise EvalSetError(f"{sid} 的 expected.action_item 不是对象")
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id.strip() or item_id in seen_item_ids:
            raise EvalSetError(f"{sid} 的 expected.action_item.id 非法或重复：{item_id!r}")
        seen_item_ids.add(item_id)
        what = item.get("what")
        if not isinstance(what, str) or not what.strip():
            raise EvalSetError(f"{sid}/{item_id} 的 what 为空")
        source = item.get("source_task_id")
        if isinstance(source, bool) or not isinstance(source, int) or source not in valid_ids:
            raise EvalSetError(f"{sid}/{item_id} 的 source_task_id 非法：{source!r}")
        expected.append(
            ActionView(
                id=f"{sid}#{item_id}",
                who=_who_or_none(item.get("who")),
                what=what.strip(),
                when=_who_or_none(item.get("when")),
                source_task_id=str(source),
            )
        )
    return EvalSample(
        id=sid,
        scene=scene,
        goal=goal,
        materials=materials,
        expected=expected,
        expected_summary=str(expected_raw.get("summary") or ""),
        expected_notes=[
            str(note) for note in expected_raw.get("notes", []) if isinstance(note, str)
        ],
    )


def _who_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def resolve_source_task_id(value: Any, sample: EvalSample) -> int | None:
    """解析输出 source_task_id：接受数字、数字串、M1/M2；空/越界返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    for material in sample.materials:
        if text == material.task_key:
            return material.task_id
    if text.isdigit():
        return int(text)
    return None