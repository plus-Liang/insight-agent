"""P6 judge 翻转对人工裁决包生成（候选版；不调 LLM、不重跑 B、不做最终裁决）。

输入是 ``reports/p6-judge-flips.md``（``eval/p6/flip_audit.py`` 的产物）里的翻转对，
输出是 ``reports/p6-judge-flips-review.md``：每对摊开 expected/output 的 who/what/when/
source、old 与上一版 new 的 reason，并按收紧后的**三条件**给「建议裁决」初筛。

三条件（必须同时成立，与 ``eval/p6/semantic.py::_JUDGE_SYSTEM`` 一致）：
1. same actor：候选对已按 who 相等筛选（前置校验，本包复核一次）；
2. same concrete action AND object；
3. deadline normalized equal：输出缺截止日而 expected 有 → 不等价；两边都 null 才等价。

确定性初筛规则（写死、可复现，**不是最终裁决**）：
- actor 不一致 / deadline 不满足 → 建议不等价；
- what 归一化后完全一致 → 建议等价；
- 一侧有「与另一侧零词面重合」的子句 → 建议不等价（多出/漏掉独立动作或子动作）；
- 其余动作/对象差异（同义改写、限定词增删等）无法用确定性规则判定 → 建议存疑。
每条建议都标注「待人工/外部确认」，本模块不替人做最终裁决。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from eval.p6.semantic import normalize_text, who_equal

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FLIPS_PATH = REPO_ROOT / "reports" / "p6-judge-flips.md"
DEFAULT_OUTPUT_PATH = REPO_ROOT / "reports" / "p6-judge-flips-review.md"
RULE_VERSION = "three-conditions-v1"

VERDICT_EQUIVALENT = "equivalent"
VERDICT_NOT_EQUIVALENT = "not_equivalent"
VERDICT_UNCERTAIN = "uncertain"
_VERDICT_LABEL = {
    VERDICT_EQUIVALENT: "等价",
    VERDICT_NOT_EQUIVALENT: "不等价",
    VERDICT_UNCERTAIN: "存疑",
}

_HEADER = re.compile(
    r"^####\s+(\d+)\)\s*`(?P<sample>[^`]+)`\s*/\s*expected_id=`(?P<expected_id>[^`]+)`"
    r"\s*（task_id=(?P<task_id>\d+)）"
)
_KV = re.compile(r"([A-Za-z_]+)=(?:`([^`]*)`|([^；;\s]+))")
_CLAUSE_SPLIT = re.compile(
    r"[，,。；;、:：！!？?\s]+|并且|同时|然后|以及|(?<![合兼吞归])并"
)
_LATIN_WORD = re.compile(r"[a-z0-9]{2,}")
_DEADLINE_FILLERS = (("之前", "前"), ("这周", "本周"), ("本周内", "本周"))


class ReviewConfigError(RuntimeError):
    """输入/配置非法（消息不含 token）。"""


@dataclass(frozen=True)
class FlipCase:
    """一对 old=false → new=true 翻转（字段来自 flip_audit 报告）。"""

    sample_id: str
    task_id: int
    expected_id: str
    output_id: str
    direction: str
    expected_who: str | None
    expected_what: str
    expected_when: str | None
    expected_source: str | None
    output_who: str | None
    output_what: str
    output_when: str | None
    output_source: str | None
    old_equivalent: bool | None
    old_reason: str
    new_equivalent: bool | None
    new_reason: str


@dataclass(frozen=True)
class ConditionCheck:
    """三条件逐条状态与建议裁决；``None`` 表示确定性规则无法判定。"""

    actor_same: bool
    action_object_same: bool | None
    deadline_same: bool
    verdict: str
    basis: tuple[str, ...]


@dataclass(frozen=True)
class CaseReview:
    case: FlipCase
    check: ConditionCheck
    missing_clauses: tuple[str, ...]
    extra_clauses: tuple[str, ...]
    expected_only_fragments: tuple[str, ...]
    output_only_fragments: tuple[str, ...]


# --------------------------------------------------------------------------- #
# 读 flips 报告（Markdown）
# --------------------------------------------------------------------------- #


def parse_flips_markdown(text: str) -> list[FlipCase]:
    """解析 ``reports/p6-judge-flips.md`` 的 §4 明细；结构不合法 → ReviewConfigError。"""
    cases: list[FlipCase] = []
    direction: str | None = None
    body: dict[str, str] | None = None
    header: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal body, header
        if body is None or header is None:
            body, header = None, None
            return
        expected = _kv(body.get("expected", ""), "expected")
        output = _kv(body.get("output", ""), "output")
        old = _kv(body.get("old", ""), "old")
        new = _kv(body.get("new", ""), "new")
        cases.append(
            FlipCase(
                sample_id=header["sample"],
                task_id=header["task_id"],
                expected_id=header["expected_id"],
                output_id=_text_or_none(output.get("id")) or "",
                direction=direction or "unknown",
                expected_who=_text_or_none(expected.get("who")),
                expected_what=_text_or_none(expected.get("what")) or "",
                expected_when=_text_or_none(expected.get("when")),
                expected_source=_text_or_none(expected.get("source_task_id")),
                output_who=_text_or_none(output.get("who")),
                output_what=_text_or_none(output.get("what")) or "",
                output_when=_text_or_none(output.get("when")),
                output_source=_text_or_none(output.get("source_task_id")),
                old_equivalent=_parse_bool(old.get("equivalent"), "old"),
                old_reason=_text_or_none(old.get("reason")) or "",
                new_equivalent=_parse_bool(new.get("equivalent"), "new"),
                new_reason=_text_or_none(new.get("reason")) or "",
            )
        )
        body, header = None, None

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("### 4.1"):
            flush()
            direction = "old_false_new_true"
            continue
        if stripped.startswith("### 4.2"):
            flush()
            direction = "old_true_new_false"
            continue
        match = _HEADER.match(stripped)
        if match:
            flush()
            header = {
                "sample": match.group("sample"),
                "expected_id": match.group("expected_id"),
                "task_id": int(match.group("task_id")),
            }
            body = {}
            continue
        if header is None or body is None:
            continue
        for key in ("expected", "output", "old", "new"):
            if stripped.startswith(f"- {key}："):
                body[key] = stripped[len(f"- {key}：") :]
                break
    flush()
    if not cases:
        raise ReviewConfigError("flips 报告里没有解析到任何翻转对（期望 `#### N)` + `- expected：` 结构）")
    return cases


def _kv(payload: str, label: str) -> dict[str, str]:
    if not payload:
        raise ReviewConfigError(f"翻转对缺少 `- {label}：` 行")
    return {
        key: (quoted or plain)
        for key, quoted, plain in _KV.findall(payload)
    }


def _parse_bool(value: str | None, label: str) -> bool | None:
    if value is None:
        raise ReviewConfigError(f"翻转对缺少 `- {label}：` 判定")
    text = value.strip().lower()
    if text == "true":
        return True
    if text == "false":
        return False
    return None


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# --------------------------------------------------------------------------- #
# 三条件确定性初筛
# --------------------------------------------------------------------------- #


def normalize_deadline(value: Any) -> str:
    """截止日归一化：去标点空白/大小写，并折叠常见同义填充词。"""
    text = normalize_text(value)
    for source, target in _DEADLINE_FILLERS:
        text = text.replace(source, target)
    return text


def _content_tokens(text: str) -> set[str]:
    """归一化文本的 char bigram + 长度 >=2 的拉丁词（用于零重合判断）。"""
    normalized = normalize_text(text)
    tokens = {normalized[index : index + 2] for index in range(len(normalized) - 1)}
    tokens.update(_LATIN_WORD.findall(normalized))
    return {token for token in tokens if token}


def _clauses(text: str) -> list[tuple[str, str]]:
    """粗切子句；返回 ``(原文片段, 归一化片段)``，丢掉归一化后 <2 字的碎片。"""
    result: list[tuple[str, str]] = []
    for raw in _CLAUSE_SPLIT.split(text or ""):
        piece = raw.strip()
        normalized = normalize_text(piece)
        if len(normalized) >= 2:
            result.append((piece, normalized))
    return result


def _clause_diff(
    expected_what: str, output_what: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """返回 (expected 侧无对应的子句, output 侧无对应的子句)，均取原文片段。"""
    expected_clauses = _clauses(expected_what)
    output_clauses = _clauses(output_what)
    expected_tokens = _content_tokens(expected_what)
    output_tokens = _content_tokens(output_what)
    missing = tuple(
        piece
        for piece, _normalized in expected_clauses
        if not (_content_tokens(piece) & output_tokens)
    )
    extra = tuple(
        piece
        for piece, _normalized in output_clauses
        if not (_content_tokens(piece) & expected_tokens)
    )
    return missing, extra


def _fragment_diff(expected_what: str, output_what: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """返回 (expected 独有片段, output 独有片段)：连续缺失 bigram 合并成的片段。"""
    expected_norm = normalize_text(expected_what)
    output_norm = normalize_text(output_what)
    output_tokens = _content_tokens(output_what)
    expected_tokens = _content_tokens(expected_what)
    return (
        _missing_runs(expected_norm, output_tokens),
        _missing_runs(output_norm, expected_tokens),
    )


def _missing_runs(text: str, other_tokens: set[str]) -> tuple[str, ...]:
    """取「没有任何一个 bigram 落在另一侧」的字符连续段（近似“独有片段”）。"""
    if len(text) < 2:
        return ()
    covered = [False] * len(text)
    for index in range(len(text) - 1):
        if text[index : index + 2] in other_tokens:
            covered[index] = True
            covered[index + 1] = True
    runs: list[str] = []
    start: int | None = None
    for index, flag in enumerate(covered + [True]):
        if not flag and start is None:
            start = index
        elif flag and start is not None:
            fragment = text[start:index]
            if len(fragment) >= 2:
                runs.append(fragment if len(fragment) <= 24 else fragment[:23] + "…")
            start = None
    return tuple(runs)


def check_three_conditions(case: FlipCase) -> ConditionCheck:
    """按三条件给建议裁决（确定性初筛，不作最终裁决）。"""
    actor_same = who_equal(case.expected_who, case.output_who)
    action_norm_same = normalize_text(case.expected_what) == normalize_text(case.output_what)
    deadline_same = normalize_deadline(case.expected_when) == normalize_deadline(
        case.output_when
    )
    missing, extra = _clause_diff(case.expected_what, case.output_what)
    action_same: bool | None
    if action_norm_same:
        action_same = True
    elif missing or extra:
        action_same = False
    else:
        action_same = None

    basis: list[str] = [
        f"actor：{'一致' if actor_same else '不一致'}（候选对已按 who 相等筛选，本包复核）"
    ]
    if action_norm_same:
        basis.append("action/object：归一化后 what 完全一致")
    elif missing:
        basis.append("action/object：expected 有子句在 output 中无对应：" + "、".join(missing))
    elif extra:
        basis.append("action/object：output 多出子句：" + "、".join(extra))
    else:
        basis.append("action/object：归一化后 what 不同，且无零重合子句，需人工判断")

    expected_deadline = normalize_deadline(case.expected_when)
    output_deadline = normalize_deadline(case.output_when)
    if expected_deadline == output_deadline:
        basis.append(
            "deadline：两边都为空" if not expected_deadline else f"deadline：归一化相等（{expected_deadline}）"
        )
    elif not output_deadline:
        basis.append(f"deadline：输出缺截止日（expected={expected_deadline}，output=空）→ 不满足")
    elif not expected_deadline:
        basis.append(f"deadline：output 多出截止日（expected=空，output={output_deadline}）→ 不满足")
    else:
        basis.append(f"deadline：归一化不同（expected={expected_deadline}，output={output_deadline}）→ 不满足")

    if not actor_same or not deadline_same or action_same is False:
        verdict = VERDICT_NOT_EQUIVALENT
    elif action_same is True:
        verdict = VERDICT_EQUIVALENT
    else:
        verdict = VERDICT_UNCERTAIN
    return ConditionCheck(
        actor_same=actor_same,
        action_object_same=action_same,
        deadline_same=deadline_same,
        verdict=verdict,
        basis=tuple(basis),
    )


def review_case(case: FlipCase) -> CaseReview:
    expected_only, output_only = _fragment_diff(case.expected_what, case.output_what)
    missing, extra = _clause_diff(case.expected_what, case.output_what)
    return CaseReview(
        case=case,
        check=check_three_conditions(case),
        missing_clauses=missing,
        extra_clauses=extra,
        expected_only_fragments=expected_only,
        output_only_fragments=output_only,
    )


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ").replace("`", "'").strip()


def _clip(value: str, limit: int = 160) -> str:
    text = (value or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _mark(value: bool | None) -> str:
    if value is True:
        return "✅"
    if value is False:
        return "❌"
    return "⚠️"


def _verdict_lines(check: ConditionCheck) -> list[str]:
    return [f"- 三条件：{_cell(item)}" for item in check.basis]


def render_review(
    cases: Sequence[FlipCase],
    *,
    source_path: Path,
    source_sha256: str,
    generated_at: str,
) -> str:
    """渲染人工裁决包（候选版）。"""
    reviews = [review_case(case) for case in cases]
    counts = {verdict: 0 for verdict in _VERDICT_LABEL}
    for review in reviews:
        counts[review.check.verdict] += 1
    lines: list[str] = []
    lines.append("# P6 judge 翻转对人工裁决包（候选版）— p6-50")
    lines.append("")
    lines.append("> **这是候选版，未人工确认，不得当正式指标。**")
    lines.append(">")
    lines.append(
        f"> 来源：`{_cell(source_path)}`（SHA-256 `{source_sha256}`）的 {len(cases)} 对翻转，"
        "由 `python -m eval.p6.flip_review` 生成；不调用 LLM、不重跑 B、不改标签/阈值/产品。"
    )
    lines.append("")
    lines.append("## 0. 怎么读（口径）")
    lines.append("")
    lines.append(
        "- **三条件（必须同时成立）**：① same actor（候选对已按 who 相等筛选，本包再复核一次）；"
        "② same concrete action AND object；③ deadline normalized equal。"
    )
    lines.append(
        "- **deadline**：去标点/空白/大小写，并折叠 `之前`→`前`、`这周`→`本周`、`本周内`→`本周`；"
        "输出缺截止日而 expected 有 → 不满足；两边都 null 才等价；其余必须归一化后完全相等。"
    )
    lines.append(
        "- **action/object**：归一化后完全一致 → 满足；规则检出**子句级零词面重合**（一侧有子句、"
        "另一侧没有对应内容）→ 不满足（多出/漏掉独立动作或子动作）；其余（同义改写、限定词增删等）"
        "确定性规则无法判定 → 记「存疑」，交人工。"
    )
    lines.append(
        "- **`new reason` 的口径**：它来自上一版宽松 new prompt（SHA-256 "
        "`44ce86945cac82c8f4b1984d98ab297517d42ae3310651c2367059e3bc98d600`）；"
        "本包生成时收紧后的 prompt 尚未重跑，因此 `new reason` **不是**收紧后的判定，不能当结论证据。"
    )
    lines.append(
        "- **建议裁决只是规则初筛**：每对的最终裁决都标「待人工/外部确认」，本包不替人做最终裁决。"
    )
    lines.append("")
    lines.append("## 1. 汇总（全部待人工/外部确认）")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| 翻转对总数 | {len(cases)} |")
    for verdict, label in _VERDICT_LABEL.items():
        lines.append(f"| 建议裁决：{label}（规则初筛） | {counts[verdict]} |")
    lines.append(
        "| 方向 | "
        + "、".join(
            f"{direction}×{sum(1 for case in cases if case.direction == direction)}"
            for direction in sorted({case.direction for case in cases})
        )
        + " |"
    )
    lines.append(
        f"| 上一版 new 判定 | true×{sum(1 for case in cases if case.new_equivalent is True)} / "
        f"false×{sum(1 for case in cases if case.new_equivalent is False)} |"
    )
    lines.append(
        f"| old 判定 | true×{sum(1 for case in cases if case.old_equivalent is True)} / "
        f"false×{sum(1 for case in cases if case.old_equivalent is False)} |"
    )
    lines.append(f"| 规则版本 | `{RULE_VERSION}`（确定性初筛，非最终裁决） |")
    lines.append(
        "| 建议分布解读 | 不等价 = 按三条件规则已可判不通过；存疑 = 需要人工看动作/对象是否真的不同 |"
    )
    lines.append("")
    lines.append("## 2. 逐对裁决包")
    lines.append("")
    for number, review in enumerate(reviews, start=1):
        case = review.case
        check = review.check
        lines.append(
            f"### {number:02d}) `{_cell(case.sample_id)}` / expected_id=`{_cell(case.expected_id)}`"
            f"（task_id={case.task_id}）"
        )
        lines.append("")
        lines.append(f"- 翻转方向：`{_cell(case.direction)}`")
        lines.append(
            f"- expected：who=`{_cell(case.expected_who)}`；what=`{_clip(case.expected_what)}`；"
            f"when=`{_cell(case.expected_when)}`；source_task_id=`{_cell(case.expected_source)}`"
        )
        lines.append(
            f"- output：id=`{_cell(case.output_id)}`；who=`{_cell(case.output_who)}`；"
            f"what=`{_clip(case.output_what)}`；when=`{_cell(case.output_when)}`；"
            f"source_task_id=`{_cell(case.output_source)}`"
        )
        lines.append(
            f"- old：equivalent={str(case.old_equivalent).lower()}；reason=`{_clip(case.old_reason, 220)}`"
        )
        lines.append(
            f"- 上一版 new：equivalent={str(case.new_equivalent).lower()}；"
            f"reason=`{_clip(case.new_reason, 220)}`"
        )
        lines.append(
            f"- 三条件状态：actor {_mark(check.actor_same)}｜action/object {_mark(check.action_object_same)}"
            f"｜deadline {_mark(check.deadline_same)}"
        )
        lines.extend(_verdict_lines(check))
        if review.expected_only_fragments or review.output_only_fragments:
            evidence: list[str] = []
            if review.expected_only_fragments:
                evidence.append(
                    "expected 独有片段：" + "、".join(f"`{fragment}`" for fragment in review.expected_only_fragments)
                )
            if review.output_only_fragments:
                evidence.append(
                    "output 独有片段：" + "、".join(f"`{fragment}`" for fragment in review.output_only_fragments)
                )
            lines.append("- 词面差异（供人工核对，不等于判据）：" + "；".join(evidence))
        lines.append(
            f"- 建议裁决：**{_VERDICT_LABEL[check.verdict]}**（规则初筛，按三条件，非最终裁决）"
        )
        lines.append("- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）")
        lines.append("")
    lines.append("## 3. 限制与未验证项")
    lines.append("")
    lines.append(
        "- 未调用 LLM：收紧后的 `_JUDGE_SYSTEM` 只改了 prompt 与解析契约，尚未对 24 对重跑真 judge；"
        "本包不能说明收紧后 judge 的实际判定，也不能当正式指标。"
    )
    lines.append(
        "- 未重跑 B、未改标签/阈值/产品；输入是 `reports/p6-judge-flips.md` 的既有 24 对，"
        "原始逐对判定受 judge 端非确定性影响。"
    )
    lines.append(
        "- 初筛规则是启发式：子句切分/零重合只用于提示，可能误报（同义改写被判成多句）；"
        "「存疑」必须人工逐对确认。"
    )
    lines.append(
        f"- 规则版本 `{RULE_VERSION}`；生成时间 {generated_at}；"
        f"输入 SHA-256 `{source_sha256}`。"
    )
    lines.append("")
    lines.append("## 4. 复现")
    lines.append("")
    lines.append("```powershell")
    lines.append(
        "python -m eval.p6.flip_review --flips reports\\p6-judge-flips.md "
        "--out reports\\p6-judge-flips-review.md"
    )
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
    ) as handle:
        handle.write(text)
        temp_name = handle.name
    os.replace(temp_name, path)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.p6.flip_review",
        description="P6 judge 翻转对人工裁决包（候选版；不调 LLM）",
    )
    parser.add_argument("--flips", default=str(DEFAULT_FLIPS_PATH))
    parser.add_argument("--out", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument("--generated-at", default="")
    args = parser.parse_args(argv)

    try:
        source_path = Path(args.flips)
        if not source_path.is_file():
            raise ReviewConfigError(f"flips 报告不存在：{source_path}")
        text = source_path.read_text(encoding="utf-8-sig")
        cases = parse_flips_markdown(text)
        report = render_review(
            cases,
            source_path=source_path,
            source_sha256=_sha256_text(text),
            generated_at=args.generated_at
            or datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        out_path = Path(args.out)
        _write_text(out_path, report)
    except ReviewConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    counts: dict[str, int] = {}
    for case in cases:
        verdict = check_three_conditions(case).verdict
        counts[verdict] = counts.get(verdict, 0) + 1
    print(
        json.dumps(
            {
                "flips": len(cases),
                "verdicts": {_VERDICT_LABEL[key]: value for key, value in counts.items()},
                "out": str(out_path),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())