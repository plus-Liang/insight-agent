"""P6-C4 真实会议评测集（AISHELL-4，CC BY-SA 4.0）的加载与校验。

为什么不直接进 ``run.py``：真实会议没有 A 侧的结构化纪要（summary/keypoints/todos），
而 B 的上下文是字段白名单（不含 transcript）——实测一场 10 分钟会议只有 3 句进上下文
（``MAX_SNIPPETS=3``）。所以这一集先作为**标注资产 + 校验器**落地，等这批会议通过
A 的 ASR→纪要流水线之后，才能跑与 ``p6-40.json`` 同口径的 B 端到端基线。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class RealMeetingError(ValueError):
    """评测集结构不合法（缺字段 / id 重复 / 说话人对不上）。"""


REQUIRED_ACTION_KEYS = ("who", "what")


def load(path: str | Path) -> list[dict[str, Any]]:
    """读取并校验真实会议评测集；任何一条不合格都抛 ``RealMeetingError``。"""
    target = Path(path)
    if not target.is_file():
        raise RealMeetingError(f"评测集不存在: {target}")
    try:
        samples = json.loads(target.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise RealMeetingError(f"评测集 JSON 解析失败：{type(exc).__name__}") from None
    if not isinstance(samples, list) or not samples:
        raise RealMeetingError("评测集必须是非空数组")

    seen: set[str] = set()
    for index, sample in enumerate(samples):
        label = sample.get("id") or f"#{index}"
        if not isinstance(sample, dict):
            raise RealMeetingError(f"{label}: 样本必须是对象")
        if not sample.get("id"):
            raise RealMeetingError(f"{label}: 缺少 id")
        if sample["id"] in seen:
            raise RealMeetingError(f"{label}: id 重复")
        seen.add(sample["id"])
        utterances = sample.get("utterances")
        if not isinstance(utterances, list) or not utterances:
            raise RealMeetingError(f"{label}: utterances 为空")
        speakers = sample.get("speakers")
        if not isinstance(speakers, dict) or not speakers:
            raise RealMeetingError(f"{label}: speakers 为空")
        for utterance in utterances:
            if not isinstance(utterance, dict) or not str(utterance.get("text") or "").strip():
                raise RealMeetingError(f"{label}: 有空的 utterance")
            if utterance.get("speaker") not in speakers:
                raise RealMeetingError(f"{label}: 说话人 {utterance.get('speaker')} 不在 speakers 映射里")
        actions = sample.get("expected_actions")
        if not isinstance(actions, list):
            raise RealMeetingError(f"{label}: expected_actions 必须是数组（可以为空）")
        for action in actions:
            if not isinstance(action, dict):
                raise RealMeetingError(f"{label}: expected_actions 项必须是对象")
            if not str(action.get("what") or "").strip():
                raise RealMeetingError(f"{label}: expected_actions 项缺少 what")
            if set(action) - set(REQUIRED_ACTION_KEYS) - {"when", "note"}:
                raise RealMeetingError(f"{label}: expected_actions 项含有未知字段")
        if not sample.get("label_status"):
            raise RealMeetingError(f"{label}: 缺少 label_status（标注状态必须显式声明）")
    return samples


def summary(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """一条命令能打印出来的规模信息（样本/句子/期望条数/标注状态）。"""
    return {
        "samples": len(samples),
        "utterances": sum(len(sample["utterances"]) for sample in samples),
        "expected_actions": sum(len(sample["expected_actions"]) for sample in samples),
        "empty_label_samples": sum(1 for sample in samples if not sample["expected_actions"]),
        "label_status": sorted({sample["label_status"] for sample in samples}),
        "speakers": sorted({spk for sample in samples for spk in sample["speakers"]}),
    }