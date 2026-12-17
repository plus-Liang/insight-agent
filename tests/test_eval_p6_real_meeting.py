"""真实会议评测集（P6-C4 / AISHELL-4）校验器单测。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.p6.real_meeting import RealMeetingError, load, summary

REAL_PATH = Path(r"D:\new\artifacts\P6-C4\real-meeting-5.json")


def _sample(**overrides):
    sample = {
        "id": "L_X",
        "source": {"corpus": "AISHELL-4 test", "file": "L_X.TextGrid", "license": "CC BY-SA 4.0"},
        "speakers": {"S1": "001-M", "S2": "002-F"},
        "utterances": [
            {"t": 1.0, "speaker": "S1", "text": "这个方案周五前给出来"},
            {"t": 5.0, "speaker": "S2", "text": "好，我来整理附件"},
        ],
        "expected_actions": [{"who": "S2", "what": "整理附件", "when": None}],
        "label_status": "draft-待用户确认（口径 D-387）",
    }
    sample.update(overrides)
    return sample


def _write(tmp_path: Path, samples) -> Path:
    target = tmp_path / "set.json"
    target.write_text(json.dumps(samples, ensure_ascii=False), encoding="utf-8")
    return target


def test_valid_dataset_loads_and_summarizes(tmp_path) -> None:
    samples = load(_write(tmp_path, [_sample(), _sample(id="L_Y", expected_actions=[])]))

    assert [item["id"] for item in samples] == ["L_X", "L_Y"]
    stats = summary(samples)
    assert stats["samples"] == 2
    assert stats["utterances"] == 4
    assert stats["expected_actions"] == 1
    assert stats["empty_label_samples"] == 1


def test_empty_label_is_legal(tmp_path) -> None:
    samples = load(_write(tmp_path, [_sample(expected_actions=[])]))

    assert samples[0]["expected_actions"] == []


def test_duplicate_id_rejected(tmp_path) -> None:
    with pytest.raises(RealMeetingError, match="id 重复"):
        load(_write(tmp_path, [_sample(), _sample()]))


def test_unknown_speaker_rejected(tmp_path) -> None:
    bad = _sample()
    bad["utterances"][0]["speaker"] = "S9"
    with pytest.raises(RealMeetingError, match="不在 speakers"):
        load(_write(tmp_path, [bad]))


def test_empty_utterance_text_rejected(tmp_path) -> None:
    bad = _sample()
    bad["utterances"][0]["text"] = "  "
    with pytest.raises(RealMeetingError, match="空的 utterance"):
        load(_write(tmp_path, [bad]))


def test_action_without_what_rejected(tmp_path) -> None:
    with pytest.raises(RealMeetingError, match="缺少 what"):
        load(_write(tmp_path, [_sample(expected_actions=[{"who": "S2", "what": ""}])]))


def test_action_with_unknown_field_rejected(tmp_path) -> None:
    with pytest.raises(RealMeetingError, match="未知字段"):
        load(_write(tmp_path, [_sample(expected_actions=[{"who": None, "what": "整理", "x": 1}])]))


def test_missing_label_status_rejected(tmp_path) -> None:
    with pytest.raises(RealMeetingError, match="label_status"):
        load(_write(tmp_path, [_sample(label_status="")]))


def test_missing_file_rejected(tmp_path) -> None:
    with pytest.raises(RealMeetingError, match="不存在"):
        load(tmp_path / "nope.json")


@pytest.mark.skipif(not REAL_PATH.is_file(), reason="本机没有 P6-C4 真实会议样本")
def test_local_real_meeting_set_is_valid() -> None:
    samples = load(REAL_PATH)
    stats = summary(samples)

    assert stats["samples"] == 5
    assert stats["empty_label_samples"] == 1  # 交警年终总结那条是"零行动项"负样本
    assert stats["utterances"] > 400