"""D-376 追问评测：数据集形状 + 确定性兜底规则（不联网）。"""

from __future__ import annotations

import json
from pathlib import Path

from eval.p6.followup import _covers, _says_missing

DATASET = Path(__file__).resolve().parents[1] / "eval" / "p6" / "followup-10.json"


def test_dataset_has_ten_pairs_covering_four_scenes():
    data = json.loads(DATASET.read_text(encoding="utf-8"))
    pairs = data["pairs"]
    assert len(pairs) == 10
    scenes = {pair["scene"] for pair in pairs}
    assert scenes == {"meeting", "course", "shortvideo", "generic"}
    for pair in pairs:
        assert 2 <= len(pair["materials"]) <= 5
        assert pair["q1"] and pair["q2"]
        assert isinstance(pair["points"], list)
    assert sum(1 for pair in pairs if pair["abstain"]) == 1


def test_covers_matches_paraphrase():
    assert _covers("周三晚（发群）", "王五在周三晚上把材料发到群里")
    assert not _covers("预算金额", "材料没有提到预算")


def test_says_missing_detects_abstain_phrases():
    assert _says_missing("材料里没有提到预算金额")
    assert _says_missing("未提及相关数字")
    assert not _says_missing("预算是一万元")