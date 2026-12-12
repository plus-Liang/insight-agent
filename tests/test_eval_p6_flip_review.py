"""翻转对人工裁决包生成单测：不调 LLM、不读真实 reports/。"""

from __future__ import annotations

from pathlib import Path

import pytest

from eval.p6 import flip_review
from eval.p6.flip_review import (
    VERDICT_EQUIVALENT,
    VERDICT_NOT_EQUIVALENT,
    VERDICT_UNCERTAIN,
    FlipCase,
    ReviewConfigError,
    check_three_conditions,
    parse_flips_markdown,
    render_review,
    review_case,
)

FLIPS_MD = """# P6 judge 翻转对（测试夹具）

### 4.1 old=false → new=true（放宽方向，需要人工重点看）（2 对）

#### 1) `p5-001` / expected_id=`p5-001#a1` （task_id=945）

- expected：who=`李四`；what=`周三前交报告`；when=`周三前`；source_task_id=`945`
- output：id=`act-1`；who=`李四`；what=`周三前提交报告，并发群`；when=`周三之前`；source_task_id=`945`
- old：equivalent=false；reason=`多了发群`
- new：equivalent=true；reason=`minor wording`

#### 2) `p5-002` / expected_id=`p5-002#a2` （task_id=947）

- expected：who=`王五`；what=`周五前交文案`；when=`周五前`；source_task_id=`947`
- output：id=`act-4`；who=`王五`；what=`周五前提交文案`；when=``；source_task_id=`947`
- old：equivalent=false；reason=`缺截止日`
- new：equivalent=true；reason=`compatible`

### 4.2 old=true → new=false（收紧方向）（0 对）

无。
"""


def _case(
    *,
    expected_what: str,
    output_what: str,
    expected_when: str | None = None,
    output_when: str | None = None,
    expected_who: str | None = "张三",
    output_who: str | None = "张三",
) -> FlipCase:
    return FlipCase(
        sample_id="s",
        task_id=1,
        expected_id="s#a1",
        output_id="o1",
        direction="old_false_new_true",
        expected_who=expected_who,
        expected_what=expected_what,
        expected_when=expected_when,
        expected_source="1",
        output_who=output_who,
        output_what=output_what,
        output_when=output_when,
        output_source="1",
        old_equivalent=False,
        old_reason="old",
        new_equivalent=True,
        new_reason="new",
    )


def test_parse_flips_markdown_reads_all_fields() -> None:
    cases = parse_flips_markdown(FLIPS_MD)
    assert len(cases) == 2
    first, second = cases
    assert (first.sample_id, first.task_id, first.expected_id) == ("p5-001", 945, "p5-001#a1")
    assert first.expected_who == "李四" and first.output_id == "act-1"
    assert first.expected_what == "周三前交报告"
    assert first.output_when == "周三之前"
    assert first.expected_source == "945" and first.output_source == "945"
    assert first.old_equivalent is False and first.new_equivalent is True
    assert first.old_reason == "多了发群"
    assert first.direction == "old_false_new_true"
    assert second.expected_when == "周五前" and second.output_when is None


def test_parse_flips_markdown_rejects_empty_report() -> None:
    with pytest.raises(ReviewConfigError):
        parse_flips_markdown("# 没有明细\n\n### 4.1 old=false → new=true（0 对）\n")


def test_deadline_normalization_folds_common_fillers() -> None:
    assert flip_review.normalize_deadline("周五之前") == flip_review.normalize_deadline("周五前")
    assert flip_review.normalize_deadline("这周") == flip_review.normalize_deadline("本周")
    assert flip_review.normalize_deadline(None) == ""


def test_missing_deadline_is_not_equivalent() -> None:
    check = check_three_conditions(
        _case(expected_what="周五前交文案", output_what="周五前提交文案", expected_when="周五前")
    )
    assert check.deadline_same is False
    assert check.verdict == VERDICT_NOT_EQUIVALENT
    assert any("输出缺截止日" in item for item in check.basis)


def test_extra_action_clause_is_not_equivalent() -> None:
    review = review_case(
        _case(expected_what="周三前交报告", output_what="周三前提交报告，并发群")
    )
    assert review.check.verdict == VERDICT_NOT_EQUIVALENT
    assert review.extra_clauses == ("发群",)
    assert any("output 多出子句" in item for item in review.check.basis)


def test_missing_sub_action_clause_is_not_equivalent() -> None:
    review = review_case(
        _case(expected_what="周五前交设备清单并办理卫生许可", output_what="周五前提交设备清单")
    )
    assert review.check.verdict == VERDICT_NOT_EQUIVALENT
    assert "办理卫生许可" in "".join(review.missing_clauses)


def test_paraphrase_without_clause_diff_is_uncertain() -> None:
    review = review_case(_case(expected_what="整理项目排期", output_what="整理排期"))
    assert review.check.action_object_same is None
    assert review.check.verdict == VERDICT_UNCERTAIN
    assert any("需人工判断" in item for item in review.check.basis)


def test_identical_normalized_what_is_equivalent() -> None:
    check = check_three_conditions(
        _case(expected_what="提交 报告！", output_what="提交报告", expected_when=None, output_when=None)
    )
    assert check.actor_same is True
    assert check.action_object_same is True
    assert check.deadline_same is True
    assert check.verdict == VERDICT_EQUIVALENT


def test_who_mismatch_is_not_equivalent() -> None:
    check = check_three_conditions(
        _case(expected_what="提交报告", output_what="提交报告", output_who="李四")
    )
    assert check.actor_same is False
    assert check.verdict == VERDICT_NOT_EQUIVALENT


def test_render_review_marks_candidate_and_pending_confirmation() -> None:
    cases = parse_flips_markdown(FLIPS_MD)
    text = render_review(
        cases,
        source_path=Path("reports/p6-judge-flips.md"),
        source_sha256="deadbeef",
        generated_at="2026-12-12T22:00:00+08:00",
    )
    assert "这是候选版，未人工确认，不得当正式指标" in text
    assert "待人工/外部确认" in text
    assert "建议裁决：**不等价**" in text
    assert "p5-001" in text and "p5-002" in text
    assert "多了发群" in text and "minor wording" in text
    assert "`new reason` **不是**收紧后的判定" in text
    assert "| 翻转对总数 | 2 |" in text
    assert "规则版本" in text and "three-conditions-v1" in text


def test_main_writes_package_and_returns_zero(tmp_path: Path) -> None:
    source = tmp_path / "flips.md"
    source.write_text(FLIPS_MD, encoding="utf-8")
    out = tmp_path / "review.md"
    assert flip_review.main(["--flips", str(source), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "这是候选版" in text and "p5-002" in text


def test_main_returns_two_on_missing_input(tmp_path: Path) -> None:
    assert (
        flip_review.main(
            ["--flips", str(tmp_path / "nope.md"), "--out", str(tmp_path / "out.md")]
        )
        == 2
    )


def test_main_returns_two_on_malformed_input(tmp_path: Path) -> None:
    source = tmp_path / "flips.md"
    source.write_text("# 空\n", encoding="utf-8")
    assert (
        flip_review.main(["--flips", str(source), "--out", str(tmp_path / "out.md")]) == 2
    )