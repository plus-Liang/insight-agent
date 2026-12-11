"""P6-C3 数据集读写与校验（不发起网络；供 rebuild_tasks 复用）。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DATASET_NAME = "p6-50"
SCENES = {"meeting", "course", "shortvideo", "generic"}
MAX_TEXT_CHARS = 100_000


class RebuildError(RuntimeError):
    """重建输入/流程不合法（消息不含 token）。"""


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RebuildError(f"读取失败：{path}（{exc}）") from None
    except json.JSONDecodeError as exc:
        raise RebuildError(f"JSON 非法：{path}（{exc}）") from None


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_visible(doc: Any) -> dict[str, dict[str, int]]:
    """visible.json → {sample_id: {task_key: 旧 task_id}}。"""
    samples = doc.get("samples") if isinstance(doc, dict) else None
    if not isinstance(samples, list):
        raise RebuildError("visible.json 缺少 samples 数组")
    out: dict[str, dict[str, int]] = {}
    for sample in samples:
        if not isinstance(sample, dict):
            raise RebuildError("visible.samples 存在非对象项")
        sid = sample.get("id")
        if not isinstance(sid, str) or not sid:
            raise RebuildError("visible.sample.id 非法")
        if sid in out:
            raise RebuildError(f"visible.samples 重复 id：{sid}")
        mapping: dict[str, int] = {}
        for material in sample.get("materials", []):
            key = material.get("task_key")
            tid = material.get("task_id")
            if not isinstance(key, str) or not key:
                raise RebuildError(f"{sid} 的 material.task_key 非法")
            if key in mapping:
                raise RebuildError(f"{sid} 的 task_key 重复：{key}")
            if isinstance(tid, bool) or not isinstance(tid, int) or tid <= 0:
                raise RebuildError(f"{sid}/{key} 的旧 task_id 非法：{tid!r}")
            mapping[key] = tid
        out[sid] = mapping
    return out


def _valid_source_id(value: Any, old_ids: dict[str, int]) -> bool:
    if value is None or value == "":
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        if value in old_ids:
            return True
        if value.isdigit():
            return int(value) in set(old_ids.values())
        return False
    if isinstance(value, int):
        return value in set(old_ids.values())
    return False


def build_sample_plans(
    dataset: Any,
    visible: dict[str, dict[str, int]],
    *,
    limit: int | None = None,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """校验输入并生成逐样本计划（不发起网络）。"""
    samples = dataset.get("samples") if isinstance(dataset, dict) else None
    if not isinstance(samples, list) or not samples:
        raise RebuildError("p5-50.json 缺少非空 samples 数组")
    if offset < 0:
        raise RebuildError("--offset 不能为负")
    if limit is not None and limit < 1:
        raise RebuildError("--limit 必须 >= 1")
    sliced = samples[offset:] if limit is None else samples[offset: offset + limit]
    plans: list[dict[str, Any]] = []
    for sample in sliced:
        sid = sample.get("id")
        if not isinstance(sid, str) or not sid:
            raise RebuildError("sample.id 非法")
        scene = sample.get("scene")
        if scene not in SCENES:
            raise RebuildError(f"{sid} 的 scene 非法：{scene!r}")
        if sid not in visible:
            raise RebuildError(f"{sid} 不在 visible 映射中")
        old_ids = visible[sid]
        materials = sample.get("materials")
        if not isinstance(materials, list) or not materials:
            raise RebuildError(f"{sid} 缺少 materials")
        keys: list[str] = []
        for material in materials:
            key = material.get("task_key")
            if not isinstance(key, str) or not key:
                raise RebuildError(f"{sid} 的 material.task_key 非法")
            if key in keys:
                raise RebuildError(f"{sid} 的 task_key 重复：{key}")
            if key not in old_ids:
                raise RebuildError(f"{sid}/{key} 不在 visible 映射中")
            text = material.get("transcript")
            if not isinstance(text, str) or not text.strip():
                raise RebuildError(f"{sid}/{key} 的 transcript 为空")
            if len(text) > MAX_TEXT_CHARS:
                raise RebuildError(f"{sid}/{key} 的 transcript 超过 {MAX_TEXT_CHARS} 字符")
            mat_scene = material.get("scene") or scene
            if mat_scene not in SCENES:
                raise RebuildError(f"{sid}/{key} 的 scene 非法：{mat_scene!r}")
            keys.append(key)
        expected = sample.get("expected")
        if not isinstance(expected, dict):
            raise RebuildError(f"{sid} 缺少 expected 对象")
        items = expected.get("action_items", [])
        if not isinstance(items, list):
            raise RebuildError(f"{sid} 的 expected.action_items 不是数组")
        for item in items:
            if not isinstance(item, dict):
                raise RebuildError(f"{sid} 的 action_item 不是对象")
            value = item.get("source_task_id")
            if not _valid_source_id(value, old_ids):
                raise RebuildError(f"{sid} 的 source_task_id 无法解析：{value!r}")
        plans.append(
            {
                "sample": sample,
                "old_ids": old_ids,
                "keys": keys,
                "current_key": keys[-1],
            }
        )
    return plans


def rewrite_expected(
    expected: dict[str, Any],
    *,
    new_ids: dict[str, int],
    old_to_new: dict[int, int],
    current_key: str,
) -> dict[str, Any]:
    """只改写 source_task_id；其余字段逐字保留。"""
    rewritten = copy.deepcopy(expected)
    items = rewritten.get("action_items", [])
    if not isinstance(items, list):
        raise RebuildError("expected.action_items 不是数组")
    for item in items:
        value = item.get("source_task_id")
        if value is None or value == "":
            item["source_task_id"] = new_ids[current_key]
        elif isinstance(value, str) and value in new_ids:
            item["source_task_id"] = new_ids[value]
        elif isinstance(value, bool):
            raise RebuildError(f"source_task_id 非法：{value!r}")
        elif isinstance(value, int):
            if value not in old_to_new:
                raise RebuildError(f"旧 source_task_id 未映射：{value}")
            item["source_task_id"] = old_to_new[value]
        elif isinstance(value, str) and value.isdigit():
            old = int(value)
            if old not in old_to_new:
                raise RebuildError(f"旧 source_task_id 未映射：{value}")
            item["source_task_id"] = old_to_new[old]
        else:
            raise RebuildError(f"source_task_id 无法解析：{value!r}")
    return rewritten


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
    ) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temp_name = handle.name
    os.replace(temp_name, path)


def mapping_payload(
    old_to_new: dict[int, int], *, source_sha256: str, base_url: str
) -> dict[str, Any]:
    return {
        "dataset": DATASET_NAME,
        "source_sha256": source_sha256,
        "base_url": base_url,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "count": len(old_to_new),
        "old_to_new": {str(k): v for k, v in sorted(old_to_new.items())},
        "new_to_old": {str(v): k for k, v in sorted(old_to_new.items())},
    }