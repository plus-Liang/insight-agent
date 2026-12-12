"""P6 judge 新旧 prompt 翻转配对审计（只读；不改产品/阈值/标签/B 行为）。

目的：把 judge prompt 从 old 换成 new 后语义 F1（0.2045 → 0.3037）的变化逐对摊开，
供人工/外部裁决区分「纠正误判」与「放宽放水」。本模块只读 B 的 artifacts DB，
不重跑 B；old/new system prompt 通过参数传入（git ref 或文件），不改
``eval/p6/semantic.py`` 里的 prompt，也不改现有 run 的行为。

口径：
- 候选对与 ``eval.p6.semantic.match_actions`` 同口径：先归一化精确匹配
  （who 相等 + what 归一化相等，Kuhn 最大匹配），未匹配的 expected 项在 who 相等
  前提下按 char bigram/词重叠取 top3；
- 每个候选对分别用 old/new prompt 各调一次 LLM judge（同模型、temperature=0、
  max_tokens=1024、无缓存）；调用失败/解析失败记 ``error``，**不当作 pass**；
- TP/FP/FN 由每对判定按同一匹配算法重建（精确边 + 等价边 + 最大匹配），
  仅用于对照，不作产品 gate；翻转只在 old/new 都成功且判定相反时统计。

用法::

    python -m eval.p6.flip_audit                         # 全量（252 对 / 504 次 judge）
    python -m eval.p6.flip_audit --limit 10              # 先跑 10 条样本
    python -m eval.p6.flip_audit --dry-run               # 只打印候选对规模，不调 LLM
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from eval.p6.eval_set import EvalSet, EvalSetError, load_eval_set
from eval.p6.judge_bridge import (
    BridgeConfig,
    DockerExecChatClient,
    JudgeBridgeError,
    start_bridge,
    stop_bridge,
)
from eval.p6.semantic import (
    JUDGE_MAX_TOKENS,
    JUDGE_TEMPERATURE,
    ActionView,
    InternalChatClient,
    JudgeError,
    JudgeParseError,
    _max_matching,  # 复用评测 harness 的最大匹配实现，避免审计口径漂移（只读引用）
    f1_score,
    judge_cost,
    normalize_text,
    parse_judge_content,
    precision,
    recall,
    shortlist,
    who_equal,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EVAL_PATH = Path(r"D:\new\artifacts\P6-C3\p6-50-eval.json")
DEFAULT_ARTIFACTS_DB = REPO_ROOT / "data" / "p6-eval-agent-183423.db"
DEFAULT_A_ENV_FILE = Path(r"D:\new\projects\meeting-notes-wt-p6c3\.env")
DEFAULT_REPORT_PATH = REPO_ROOT / "reports" / "p6-judge-flips.md"
DEFAULT_JSON_PATH = REPO_ROOT.parents[1] / "artifacts" / "P6-C3" / "p6-judge-flips.json"
DEFAULT_OLD_PROMPT_SPEC = "git:9077326:eval/p6/semantic.py"
DEFAULT_JUDGE_MODEL = "deepseek-v4.1-flash"
SYSTEM_PROMPT_NAME = "_JUDGE_SYSTEM"
A_BASE_URL = "http://127.0.0.1:18117"
A_CONTAINER = "mn-p6c3-app-1"
B_IMAGE = "insight-agent:0.1.0"


class AuditConfigError(RuntimeError):
    """配置/输入非法（消息不含 token / prompt 正文）。"""


class AuditError(RuntimeError):
    """审计运行失败（judge 连续失败等）。"""


# --------------------------------------------------------------------------- #
# 数据模型
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PromptSource:
    name: str  # old / new
    origin: str  # 例如 git:9077326:eval/p6/semantic.py
    system: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.system.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SampleAuditInput:
    sample_id: str
    task_id: int
    expected: tuple[ActionView, ...]
    outputs: tuple[ActionView, ...]
    exact_pairs: tuple[tuple[int, int], ...]
    artifact_missing: bool = False
    artifact_error: str = ""


@dataclass(frozen=True)
class CandidatePair:
    sample_id: str
    task_id: int
    expected_index: int
    output_index: int
    rank: int
    expected: ActionView
    output: ActionView


@dataclass(frozen=True)
class Judgment:
    source: str  # judge | error
    equivalent: bool | None
    reason: str = ""
    error: str = ""


@dataclass(frozen=True)
class PairRun:
    pair: CandidatePair
    old: Judgment
    new: Judgment
    prompt_tokens: int = 0
    completion_tokens: int = 0
    new_votes: tuple[Judgment, ...] = ()


def aggregate_new_votes(votes: Sequence[Judgment]) -> Judgment:
    """把 new judge 的 N 次重复判定聚合成一个多数结果。

    规则（写死、可复现）：成功次数里 true 多于 false → true；否则 false（平票按 false，
    保守）；全部失败 → error。波动（既有 true 又有 false）由调用方另行统计。
    """
    if not votes:
        return Judgment("error", None, "", "no_votes")
    successes = [vote for vote in votes if vote.equivalent is not None]
    if not successes:
        return Judgment("error", None, "", votes[0].error)
    true_votes = sum(1 for vote in successes if vote.equivalent is True)
    false_votes = len(successes) - true_votes
    majority = true_votes > false_votes
    reason = next(
        (vote.reason for vote in successes if vote.equivalent is majority and vote.reason),
        "",
    )
    if len(votes) > 1:
        error_votes = len(votes) - len(successes)
        reason = (
            f"repeat {len(votes)}x ({true_votes}T/{false_votes}F/{error_votes}err): {reason}"
        ).strip()
    return Judgment("judge", majority, reason, "")


def vote_summary(votes: Sequence[Judgment]) -> dict[str, Any]:
    """每对 new 侧重复判定的分布（顺序即重跑次数）。"""
    true_votes = sum(1 for vote in votes if vote.equivalent is True)
    false_votes = sum(1 for vote in votes if vote.equivalent is False)
    error_votes = len(votes) - true_votes - false_votes
    return {
        "total": len(votes),
        "true": true_votes,
        "false": false_votes,
        "error": error_votes,
        "volatile": true_votes > 0 and false_votes > 0,
        "majority": (true_votes > false_votes) if true_votes + false_votes else None,
    }


@dataclass
class Tally:
    tp: int = 0
    fp: int = 0
    fn: int = 0

    @property
    def precision(self) -> float:
        return precision(self.tp, self.fp, self.fn)

    @property
    def recall(self) -> float:
        return recall(self.tp, self.fp, self.fn)

    @property
    def f1(self) -> float:
        return f1_score(self.tp, self.fp, self.fn)

    def as_dict(self) -> dict[str, Any]:
        return {
            "tp": self.tp,
            "fp": self.fp,
            "fn": self.fn,
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "f1": round(self.f1, 4),
        }


@dataclass
class AuditBundle:
    eval_path: Path
    eval_sha256: str
    eval_total_samples: int
    artifacts_db: Path
    artifacts_sha256: str
    sessions: int
    artifacts_count: int
    samples: list[SampleAuditInput]
    pairs: list[CandidatePair]
    runs: list[PairRun]
    old_prompt: PromptSource
    new_prompt: PromptSource
    model: str
    temperature: float
    max_tokens: int
    concurrency: int
    elapsed_s: float
    repo_head: str
    repo_branch: str
    generated_at: str
    limit: int | None = None
    command: str = ""
    repeat: int = 1


# --------------------------------------------------------------------------- #
# 输入读取
# --------------------------------------------------------------------------- #


def load_artifacts(db_path: Path) -> tuple[dict[int, dict[str, Any]], int]:
    """只读打开 artifacts DB；返回 ``task_id -> artifact`` 与会话总数。"""
    if not db_path.is_file():
        raise AuditConfigError(f"artifacts DB 不存在：{db_path}")
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise AuditConfigError(f"artifacts DB 打不开：{exc}") from None
    conn.row_factory = sqlite3.Row
    artifacts: dict[int, dict[str, Any]] = {}
    duplicates: set[int] = set()
    try:
        sessions = int(conn.execute("select count(*) from session").fetchone()[0])
        rows = conn.execute(
            "select s.task_id as task_id, m.value as artifact from session s "
            "join run_meta m on m.session_id = s.id and m.key = 'artifact'"
        )
        for row in rows:
            try:
                task_id = int(row["task_id"])
            except (TypeError, ValueError):
                continue
            try:
                payload = json.loads(row["artifact"])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if task_id in artifacts:
                duplicates.add(task_id)
            artifacts[task_id] = payload
    except sqlite3.Error as exc:
        raise AuditConfigError(f"artifacts DB 结构非法：{exc}") from None
    finally:
        conn.close()
    if duplicates:
        names = ", ".join(str(item) for item in sorted(duplicates)[:5])
        raise AuditConfigError(f"artifacts DB 存在重复 task_id 的 artifact：{names}")
    return artifacts, sessions


def collect_samples(
    eval_set: EvalSet, artifacts: dict[int, dict[str, Any]]
) -> list[SampleAuditInput]:
    """把评测集与 B artifacts 拼成审计输入（含精确匹配结果）。"""
    collected: list[SampleAuditInput] = []
    for sample in eval_set.samples:
        artifact = artifacts.get(sample.current_task_id)
        outputs: tuple[ActionView, ...] = ()
        artifact_missing = artifact is None
        artifact_error = ""
        if artifact is not None:
            items = artifact.get("action_items")
            if isinstance(items, list) and all(isinstance(item, dict) for item in items):
                outputs = tuple(
                    ActionView.from_mapping(item, fallback_id=f"{sample.id}#out{index}")
                    for index, item in enumerate(items, start=1)
                )
            else:
                artifact_error = "artifact.action_items 结构非法"
        exact_pairs = _exact_pairs(sample.expected, outputs)
        collected.append(
            SampleAuditInput(
                sample_id=sample.id,
                task_id=sample.current_task_id,
                expected=tuple(sample.expected),
                outputs=outputs,
                exact_pairs=exact_pairs,
                artifact_missing=artifact_missing,
                artifact_error=artifact_error,
            )
        )
    return collected


def _exact_pairs(
    expected: Sequence[ActionView], outputs: Sequence[ActionView]
) -> tuple[tuple[int, int], ...]:
    """与 ``match_actions`` 相同：who 相等 + what 归一化相等的最大二分匹配。"""
    adjacency: list[set[int]] = [set() for _ in expected]
    for left, expected_item in enumerate(expected):
        what = normalize_text(expected_item.what)
        for right, output_item in enumerate(outputs):
            if who_equal(expected_item.who, output_item.who) and what == normalize_text(
                output_item.what
            ):
                adjacency[left].add(right)
    return tuple(_max_matching([sorted(row) for row in adjacency], len(outputs)))


def plan_pairs(samples: Sequence[SampleAuditInput], *, top_k: int = 3) -> list[CandidatePair]:
    """候选对：精确匹配之外，按 who 相等 + bigram/词重叠 top3（与 harness 同口径）。"""
    pairs: list[CandidatePair] = []
    for sample in samples:
        matched_left = {left for left, _right in sample.exact_pairs}
        matched_right = {right for _left, right in sample.exact_pairs}
        candidates = [right for right in range(len(sample.outputs)) if right not in matched_right]
        for left, expected_item in enumerate(sample.expected):
            if left in matched_left:
                continue
            selected = shortlist(expected_item, sample.outputs, candidates, top_k=top_k)
            for rank, right in enumerate(selected, start=1):
                pairs.append(
                    CandidatePair(
                        sample_id=sample.sample_id,
                        task_id=sample.task_id,
                        expected_index=left,
                        output_index=right,
                        rank=rank,
                        expected=expected_item,
                        output=sample.outputs[right],
                    )
                )
    return pairs


# --------------------------------------------------------------------------- #
# prompt 读取（只读；old=git ref / new=工作区文件）
# --------------------------------------------------------------------------- #


def load_system_prompt(spec: str, *, name: str, repo_root: Path = REPO_ROOT) -> PromptSource:
    """从 ``git:<ref>:<path>`` 或文件读取 ``_JUDGE_SYSTEM``（也接受纯 prompt 文本副本）。"""
    if spec.startswith("git:"):
        parts = spec.split(":", 2)
        if len(parts) != 3 or not parts[1] or not parts[2]:
            raise AuditConfigError(f"prompt 引用非法：{spec}（期望 git:<ref>:<path>）")
        ref, relative = parts[1], parts[2]
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{ref}:{relative}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if completed.returncode != 0:
            raise AuditConfigError(f"读取 git prompt 失败：{ref}:{relative}")
        origin = f"git:{ref}:{relative}"
        return PromptSource(
            name=name,
            origin=origin,
            system=_extract_system_prompt(completed.stdout, origin=origin, expect_python=True),
        )
    target = Path(spec)
    if not target.is_absolute():
        target = repo_root / target
    if not target.is_file():
        raise AuditConfigError(f"prompt 文件不存在：{target}")
    origin = f"file:{target}"
    return PromptSource(
        name=name,
        origin=origin,
        system=_extract_system_prompt(
            target.read_text(encoding="utf-8-sig"),
            origin=origin,
            expect_python=target.suffix == ".py",
        ),
    )


def _extract_system_prompt(text: str, *, origin: str, expect_python: bool) -> str:
    """优先 AST 提取 ``_JUDGE_SYSTEM``；纯 prompt 文本副本按整段使用。"""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        if expect_python:
            raise AuditConfigError(f"{origin} 不是合法 Python，且不是纯 prompt 文本") from None
        prompt = text.strip()
        if not prompt:
            raise AuditConfigError(f"{origin} 为空")
        return prompt
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name) or target.id != SYSTEM_PROMPT_NAME:
                continue
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                raise AuditConfigError(f"{origin} 的 {SYSTEM_PROMPT_NAME} 不是字符串字面量") from None
            if not isinstance(value, str) or not value.strip():
                raise AuditConfigError(f"{origin} 的 {SYSTEM_PROMPT_NAME} 为空")
            return value
    if expect_python:
        raise AuditConfigError(f"{origin} 中找不到 {SYSTEM_PROMPT_NAME}")
    prompt = text.strip()
    if not prompt:
        raise AuditConfigError(f"{origin} 为空")
    return prompt


# --------------------------------------------------------------------------- #
# judge 调用
# --------------------------------------------------------------------------- #


def build_messages(
    system_prompt: str, expected: ActionView, output: ActionView
) -> list[dict[str, str]]:
    """与 ``semantic.build_judge_messages`` 同样的 user 载荷，system 由参数注入。"""
    payload = {
        "expected": {"who": expected.who, "what": expected.what, "when": expected.when},
        "output": {"who": output.who, "what": output.what, "when": output.when},
    }
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


class PromptJudge:
    """用指定 system prompt 调 judge；失败/解析失败都记 ``error``，不当作 pass。"""

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        max_tokens: int = JUDGE_MAX_TOKENS,
        temperature: float = JUDGE_TEMPERATURE,
    ) -> None:
        self.client = client
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature

    def judge(
        self, prompt: PromptSource, expected: ActionView, output: ActionView, *, task_id: int
    ) -> tuple[Judgment, int, int]:
        try:
            reply = self.client.chat(
                task_id=task_id,
                messages=build_messages(prompt.system, expected, output),
                max_tokens=self.max_tokens,
                temperature=self.temperature,
            )
        except Exception as exc:  # noqa: BLE001 - 调用失败必须显式记录，不能静默 pass
            return Judgment("error", None, "", _error_text(exc)), 0, 0
        prompt_tokens = max(0, int(getattr(reply, "prompt_tokens", 0) or 0))
        completion_tokens = max(0, int(getattr(reply, "completion_tokens", 0) or 0))
        try:
            equivalent, reason = parse_judge_content(reply.content)
        except (JudgeParseError, JudgeError) as exc:
            return (
                Judgment("error", None, "", _error_text(exc)),
                prompt_tokens,
                completion_tokens,
            )
        return Judgment("judge", equivalent, reason), prompt_tokens, completion_tokens


def _error_text(exc: BaseException) -> str:
    text = str(exc).strip()
    if text:
        return text[:200]
    return type(exc).__name__


def flip_direction(run: PairRun) -> str | None:
    """old/new 都成功且判定相反时返回方向；任一侧 error 返回 None（不可比）。"""
    if run.old.equivalent is None or run.new.equivalent is None:
        return None
    if run.old.equivalent == run.new.equivalent:
        return None
    return "old_false_new_true" if run.new.equivalent else "old_true_new_false"


def run_audit(
    pairs: Sequence[CandidatePair],
    *,
    judge_old: PromptJudge,
    judge_new: PromptJudge,
    old_prompt: PromptSource,
    new_prompt: PromptSource,
    concurrency: int = 4,
    max_consecutive_failures: int = 10,
    repeat: int = 1,
    progress: Callable[[int, int, PairRun], None] | None = None,
) -> tuple[list[PairRun], float]:
    """并发跑判定；old 每对 1 次，new 每对 ``repeat`` 次（默认 1），返回与 ``pairs`` 同序。"""
    if repeat < 1:
        raise AuditConfigError("--repeat 必须 >= 1")
    if not pairs:
        return [], 0.0
    started = time.perf_counter()
    results: list[PairRun | None] = [None] * len(pairs)

    def work(item: tuple[int, CandidatePair]) -> tuple[int, PairRun]:
        index, pair = item
        old, old_prompt_tokens, old_completion_tokens = judge_old.judge(
            old_prompt, pair.expected, pair.output, task_id=pair.task_id
        )
        votes: list[Judgment] = []
        prompt_tokens = old_prompt_tokens
        completion_tokens = old_completion_tokens
        for _ in range(repeat):
            vote, vote_prompt_tokens, vote_completion_tokens = judge_new.judge(
                new_prompt, pair.expected, pair.output, task_id=pair.task_id
            )
            votes.append(vote)
            prompt_tokens += vote_prompt_tokens
            completion_tokens += vote_completion_tokens
        new = votes[0] if repeat == 1 else aggregate_new_votes(votes)
        return index, PairRun(
            pair=pair,
            old=old,
            new=new,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            new_votes=tuple(votes),
        )

    consecutive_failures = 0
    completed = 0
    pool = ThreadPoolExecutor(max_workers=max(1, concurrency))
    try:
        futures = {pool.submit(work, item): item[0] for item in enumerate(pairs)}
        for future in as_completed(futures):
            index, run = future.result()
            results[index] = run
            completed += 1
            failed = run.old.source == "error" or run.new.source == "error"
            consecutive_failures = consecutive_failures + 1 if failed else 0
            if progress is not None:
                progress(completed, len(pairs), run)
            if (
                max_consecutive_failures > 0
                and consecutive_failures >= max_consecutive_failures
            ):
                for pending in futures:
                    pending.cancel()
                raise AuditError(
                    f"judge 连续失败 {consecutive_failures} 次，中止审计（已完成 {completed}/{len(pairs)} 对）"
                )
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    elapsed = time.perf_counter() - started
    return [item for item in results if item is not None], elapsed


# --------------------------------------------------------------------------- #
# 统计 / 重建
# --------------------------------------------------------------------------- #


def _bucket(judgment: Judgment) -> str:
    if judgment.equivalent is True:
        return "true"
    if judgment.equivalent is False:
        return "false"
    return "error"


def _tally_for(
    sample: SampleAuditInput, runs: Sequence[PairRun], which: str
) -> tuple[int, int, int]:
    adjacency: list[set[int]] = [set() for _ in sample.expected]
    for left, right in sample.exact_pairs:
        adjacency[left].add(right)
    for run in runs:
        judgment = run.old if which == "old" else run.new
        if judgment.equivalent is True:
            adjacency[run.pair.expected_index].add(run.pair.output_index)
    pairs = _max_matching([sorted(row) for row in adjacency], len(sample.outputs))
    tp = len(pairs)
    return tp, len(sample.outputs) - tp, len(sample.expected) - tp


def sample_rows(bundle: AuditBundle) -> tuple[list[dict[str, Any]], Tally, Tally]:
    """逐样本重建 TP/FP/FN（精确边 + 等价边 + 最大匹配）。"""
    by_sample: dict[str, list[PairRun]] = {}
    for run in bundle.runs:
        by_sample.setdefault(run.pair.sample_id, []).append(run)
    rows: list[dict[str, Any]] = []
    old_total, new_total = Tally(), Tally()
    for sample in bundle.samples:
        runs = by_sample.get(sample.sample_id, [])
        old_tp, old_fp, old_fn = _tally_for(sample, runs, "old")
        new_tp, new_fp, new_fn = _tally_for(sample, runs, "new")
        old_tally = Tally(old_tp, old_fp, old_fn)
        new_tally = Tally(new_tp, new_fp, new_fn)
        old_total.tp += old_tp
        old_total.fp += old_fp
        old_total.fn += old_fn
        new_total.tp += new_tp
        new_total.fp += new_fp
        new_total.fn += new_fn
        flips = sum(1 for run in runs if flip_direction(run))
        rows.append(
            {
                "sample_id": sample.sample_id,
                "task_id": sample.task_id,
                "artifact_missing": sample.artifact_missing,
                "artifact_error": sample.artifact_error,
                "expected": len(sample.expected),
                "outputs": len(sample.outputs),
                "exact_pairs": len(sample.exact_pairs),
                "candidate_pairs": len(runs),
                "flips": flips,
                "old": old_tally.as_dict(),
                "new": new_tally.as_dict(),
            }
        )
    return rows, old_total, new_total


def summarize(bundle: AuditBundle) -> dict[str, Any]:
    direction = {"old_false_new_true": 0, "old_true_new_false": 0}
    matrix = {
        old: {"true": 0, "false": 0, "error": 0}
        for old in ("true", "false", "error")
    }
    for run in bundle.runs:
        matrix[_bucket(run.old)][_bucket(run.new)] += 1
        arrow = flip_direction(run)
        if arrow is not None:
            direction[arrow] += 1

    flips = [run for run in bundle.runs if flip_direction(run)]
    failures = [
        run for run in bundle.runs if run.old.source == "error" or run.new.source == "error"
    ]
    old_calls = sum(1 for run in bundle.runs if run.old.source == "judge")
    new_calls = sum(
        1
        for run in bundle.runs
        for vote in (run.new_votes or (run.new,))
        if vote.source == "judge"
    )
    old_failures = sum(1 for run in bundle.runs if run.old.source == "error")
    new_failures = sum(
        1
        for run in bundle.runs
        for vote in (run.new_votes or (run.new,))
        if vote.source == "error"
    )
    vote_rows = [vote_summary(run.new_votes or (run.new,)) for run in bundle.runs]
    volatile_pairs = sum(1 for votes in vote_rows if votes["volatile"])
    prompt_tokens = sum(run.prompt_tokens for run in bundle.runs)
    completion_tokens = sum(run.completion_tokens for run in bundle.runs)
    rows, old_tally, new_tally = sample_rows(bundle)
    return {
        "pairs": len(bundle.pairs),
        "samples_with_pairs": sum(1 for row in rows if row["candidate_pairs"] > 0),
        "samples_without_pairs": sum(1 for row in rows if row["candidate_pairs"] == 0),
        "flips": flips,
        "flip_counts": {
            **direction,
            "total": direction["old_false_new_true"] + direction["old_true_new_false"],
            "incomparable": len(failures),
        },
        "matrix": matrix,
        "failures": failures,
        "calls": {"old": old_calls, "new": new_calls, "total": old_calls + new_calls},
        "failures_count": {"old": old_failures, "new": new_failures, "total": old_failures + new_failures},
        "repeat": bundle.repeat,
        "repeat_stats": {
            "repeat": bundle.repeat,
            "volatile_pairs": volatile_pairs,
            "stable_pairs": len(vote_rows) - volatile_pairs,
            "true_votes": sum(votes["true"] for votes in vote_rows),
            "false_votes": sum(votes["false"] for votes in vote_rows),
            "error_votes": sum(votes["error"] for votes in vote_rows),
        },
        "vote_rows": vote_rows,
        "tokens": {
            "prompt": prompt_tokens,
            "completion": completion_tokens,
            "total": prompt_tokens + completion_tokens,
            "cost_cny": round(judge_cost(prompt_tokens, completion_tokens), 6),
        },
        "rows": rows,
        "old_tally": old_tally,
        "new_tally": new_tally,
        "expected_total": sum(len(sample.expected) for sample in bundle.samples),
        "outputs_total": sum(len(sample.outputs) for sample in bundle.samples),
        "artifact_missing": [
            sample.sample_id for sample in bundle.samples if sample.artifact_missing
        ],
        "artifact_error": [
            sample.sample_id for sample in bundle.samples if sample.artifact_error
        ],
    }


def _judgment_dict(judgment: Judgment) -> dict[str, Any]:
    return {
        "source": judgment.source,
        "equivalent": judgment.equivalent,
        "reason": judgment.reason,
        "error": judgment.error,
    }


def bundle_to_json(bundle: AuditBundle, *, summary: dict[str, Any]) -> dict[str, Any]:
    flips = []
    for run in summary["flips"]:
        flips.append(
            {
                "sample_id": run.pair.sample_id,
                "task_id": run.pair.task_id,
                "expected_id": run.pair.expected.id,
                "output_id": run.pair.output.id,
                "expected_index": run.pair.expected_index,
                "output_index": run.pair.output_index,
                "rank": run.pair.rank,
                "direction": flip_direction(run),
                "expected": {
                    "who": run.pair.expected.who,
                    "what": run.pair.expected.what,
                    "when": run.pair.expected.when,
                    "source_task_id": run.pair.expected.source_task_id,
                },
                "output": {
                    "who": run.pair.output.who,
                    "what": run.pair.output.what,
                    "when": run.pair.output.when,
                    "source_task_id": run.pair.output.source_task_id,
                },
                "old": _judgment_dict(run.old),
                "new": _judgment_dict(run.new),
                "new_votes": [
                    _judgment_dict(vote) for vote in (run.new_votes or (run.new,))
                ],
            }
        )
    failures = [
        {
            "sample_id": run.pair.sample_id,
            "expected_id": run.pair.expected.id,
            "output_id": run.pair.output.id,
            "prompt": "old" if run.old.source == "error" else "new",
            "old": _judgment_dict(run.old),
            "new": _judgment_dict(run.new),
        }
        for run in summary["failures"]
    ]
    return {
        "version": 1,
        "generated_at": bundle.generated_at,
        "command": bundle.command,
        "repo": {"head": bundle.repo_head, "branch": bundle.repo_branch},
        "eval": {
            "path": str(bundle.eval_path),
            "sha256": bundle.eval_sha256,
            "samples": len(bundle.samples),
            "total_samples": bundle.eval_total_samples,
            "expected_total": summary["expected_total"],
        },
        "artifacts": {
            "path": str(bundle.artifacts_db),
            "sha256": bundle.artifacts_sha256,
            "sessions": bundle.sessions,
            "artifacts": bundle.artifacts_count,
        },
        "judge": {
            "model": bundle.model,
            "temperature": bundle.temperature,
            "max_tokens": bundle.max_tokens,
            "concurrency": bundle.concurrency,
            "elapsed_s": round(bundle.elapsed_s, 2),
            "old_prompt": {
                "origin": bundle.old_prompt.origin,
                "sha256": bundle.old_prompt.sha256,
                "system": bundle.old_prompt.system,
            },
            "new_prompt": {
                "origin": bundle.new_prompt.origin,
                "sha256": bundle.new_prompt.sha256,
                "system": bundle.new_prompt.system,
            },
            "calls": summary["calls"],
            "failures": summary["failures_count"],
            "tokens": summary["tokens"],
            "repeat": summary["repeat"],
            "repeat_stats": summary["repeat_stats"],
        },
        "candidate_pairs": summary["pairs"],
        "limit": bundle.limit,
        "flips": flips,
        "non_flip": {
            "matrix": summary["matrix"],
            "total": len(bundle.runs),
            "incomparable": summary["flip_counts"]["incomparable"],
            "repeat": summary["repeat_stats"],
        },
        "metrics": {
            "old": summary["old_tally"].as_dict(),
            "new": summary["new_tally"].as_dict(),
        },
        "samples": summary["rows"],
        "failures": failures,
        "notes": [
            "历史 old-owner 0.2045 来自另一轮 B 输出（227 条）且含 17 次缓存命中"
            "（缓存键不含 prompt 版本/max_tokens），不是受控基线。",
            "本轮 old/new 为同一批候选对上的受控重判；TP/FP/FN 仅对照，不作产品 gate。",
            "候选对限定为 who 相等 + bigram/词重叠 top3，与产品 match_actions 同口径。",
            "judge 为单轮采样（temperature=0 仍可能非严格确定），未做重复采样。",
        ],
        "artifact_missing": summary["artifact_missing"],
        "artifact_error": summary["artifact_error"],
    }


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ").replace("`", "'").strip()


def _clip(value: str, limit: int = 160) -> str:
    text = (value or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render_report(bundle: AuditBundle, *, summary: dict[str, Any] | None = None) -> str:
    s = summary or summarize(bundle)
    flip_counts = s["flip_counts"]
    head = bundle.repo_head or "unknown"
    lines: list[str] = []
    lines.append("# P6 judge 新旧 prompt 翻转配对审计 — p6-50")
    lines.append("")
    lines.append(
        "> 只读审计：不重跑 B、不改 `eval/p6/semantic.py` 的 prompt、不调阈值、不改标签；"
        "结论供人工/外部裁决：翻转是「纠正误判」还是「放宽放水」。"
    )
    lines.append("")
    lines.append("## 1. 元数据")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| 生成时间 | {_cell(bundle.generated_at)} |")
    lines.append(
        f"| 审计工具 | `eval/p6/flip_audit.py`（B 仓 `feat/p6-quality` @ `{head}`，分支 `{_cell(bundle.repo_branch)}`） |"
    )
    lines.append(
        f"| 评测集 | `{_cell(bundle.eval_path)}`（SHA-256 `{bundle.eval_sha256}`，"
        f"本次 {len(bundle.samples)} / 全量 {bundle.eval_total_samples} 条样本） |"
    )
    lines.append(
        f"| B artifacts | `{_cell(bundle.artifacts_db)}`（SHA-256 `{bundle.artifacts_sha256}`，"
        f"session {bundle.sessions} 条，artifact {bundle.artifacts_count} 条） |"
    )
    limit_note = f"（`--limit {bundle.limit}` 抽样，非全量）" if bundle.limit else ""
    lines.append(
        f"| 候选对 | {s['pairs']} 对，来自 {s['samples_with_pairs']} 个样本；"
        f"{s['samples_without_pairs']} 个样本无候选对{limit_note} |"
    )
    lines.append(f"| judge 模型 | `{_cell(bundle.model)}`（A internal chat） |")
    lines.append(
        f"| temperature / max_tokens | {bundle.temperature} / {bundle.max_tokens} |"
    )
    lines.append(
        f"| new judge 重复 | 每对 {bundle.repeat} 次（old 每对仍 1 次，逻辑不变） |"
    )
    lines.append(
        f"| old prompt | `{_cell(bundle.old_prompt.origin)} :: _JUDGE_SYSTEM`（SHA-256 `{bundle.old_prompt.sha256}`） |"
    )
    lines.append(
        f"| new prompt | `{_cell(bundle.new_prompt.origin)} :: _JUDGE_SYSTEM`（SHA-256 `{bundle.new_prompt.sha256}`） |"
    )
    lines.append(
        f"| judge 调用 | old {s['calls']['old']} + new {s['calls']['new']} = {s['calls']['total']}；"
        f"失败 {s['failures_count']['total']}（old {s['failures_count']['old']} / new {s['failures_count']['new']}） |"
    )
    lines.append(
        f"| judge token / 成本估算 | 输入 {s['tokens']['prompt']} / 输出 {s['tokens']['completion']}；"
        f"≈ ¥{s['tokens']['cost_cny']:.6f}（按 0.3/1.2 元每百万 token 估算） |"
    )
    lines.append(f"| 并发 / 耗时 | {bundle.concurrency} / {bundle.elapsed_s:.1f} s |")
    lines.append("")
    lines.append("## 2. 口径（为什么这样摊开）")
    lines.append("")
    lines.append(
        "- 候选对与产品评测 `match_actions` 同口径：先 who 相等 + what 归一化相等的精确匹配"
        "（Kuhn 最大匹配），剩余 expected 项在 who 相等前提下按 char bigram/词重叠取 top3；"
        + (
            f"本次共 {s['pairs']} 对，与 `reports/p6-c3-full-calibrated.md` 的 judge 调用合计 252 一致，"
            "说明候选面与产品跑法相同。"
            if bundle.limit is None and s["pairs"] == 252
            else f"本次共 {s['pairs']} 对（本轮为抽样或输入不同，未与历史 252 对做逐对对齐）。"
        )
    )
    lines.append(
        "- **受控 A/B**：同一批候选对分别用 old/new prompt 各调一次 judge（同模型、temperature=0、"
        "max_tokens=1024、无缓存），因此翻转只归因于 prompt，而不是 B 输出或缓存。"
    )
    lines.append(
        "- 旧报告的 `action_f1=0.2045` 来自**另一轮 B 输出**（227 条输出），与本轮 artifacts（224 条）"
        "不是逐条同一份数据；且该历史 run 的 judge 统计为 240 次真实调用 + 17 次缓存命中"
        "（缓存键不含 prompt 版本/max_tokens），因此 `0.2045` 不是干净的单次基线。"
        "本审计不把两轮结果硬逐对比，而是对本轮候选对做受控重判，并在 §3.2 同时给出重建指标与 `0.3037` 的对照。"
    )
    lines.append(
        "- 调用失败/解析失败记为 `error`（**不当作 equivalent**），不计入翻转；"
        "翻转只在 old/new 都成功且判定相反时统计。"
    )
    lines.append(
        "- TP/FP/FN 由每对判定按 `match_actions` 同一算法重建（精确边 + 等价边 + 最大匹配），"
        "**仅用于对照，不是产品 gate**。"
    )
    lines.append("")
    lines.append("## 3. 统计总览")
    lines.append("")
    lines.append("### 3.1 翻转与一致性")
    lines.append("")
    lines.append("| 项 | 对数 |")
    lines.append("|---|---|")
    lines.append(f"| 总候选对 | {s['pairs']} |")
    lines.append(f"| old=false → new=true | {flip_counts['old_false_new_true']} |")
    lines.append(f"| old=true → new=false | {flip_counts['old_true_new_false']} |")
    lines.append(f"| 翻转合计 | {flip_counts['total']} |")
    lines.append(f"| 一致（都 true） | {s['matrix']['true']['true']} |")
    lines.append(f"| 一致（都 false） | {s['matrix']['false']['false']} |")
    lines.append(
        f"| 不可比（任一侧 error） | {flip_counts['incomparable']} |"
    )
    lines.append("")
    lines.append("### 3.2 重建指标（对照用，不作产品 gate）")
    lines.append("")
    lines.append("| 口径 | TP | FP | FN | P | R | F1 | 说明 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    old_t, new_t = s["old_tally"], s["new_tally"]
    lines.append(
        f"| 本轮 old prompt 重判 | {old_t.tp} | {old_t.fp} | {old_t.fn} | {old_t.precision:.4f} | "
        f"{old_t.recall:.4f} | {old_t.f1:.4f} | 同一批候选对 + 同一批 B 输出 |"
    )
    lines.append(
        f"| 本轮 new prompt 重判 | {new_t.tp} | {new_t.fp} | {new_t.fn} | {new_t.precision:.4f} | "
        f"{new_t.recall:.4f} | {new_t.f1:.4f} | 同上，仅 prompt 不同 |"
    )
    lines.append(
        "| 历史 old-owner 报告 | 36 | 191 | 89 | 0.1586 | 0.2880 | 0.2045 | "
        "`reports/p6-c3-full-owner.md`，**另一轮 B 输出（227 条）** |"
    )
    lines.append(
        "| 历史 calibrated 报告 | 53 | 171 | 72 | 0.2366 | 0.4240 | 0.3037 | "
        "`reports/p6-c3-full-calibrated.md`，本轮同批 B 输出（224 条） |"
    )
    lines.append("")
    lines.append(
        (
            f"说明：本轮 new 重建 F1={new_t.f1:.4f}，历史 calibrated=0.3037；"
            "差异来自 judge 端非确定性（温度 0 仍非严格确定）与失败样本计法，未做重复采样校准；"
            "历史 0.2045 另受 17 次缓存命中与 B 输出差异影响，故只把本轮 old/new 视为受控对照。"
            if bundle.limit is None
            else f"说明：本次为 --limit {bundle.limit} 抽样（new 重建 F1={new_t.f1:.4f}），"
            "**不能与全量 0.3037 直接比较**；全量结论以去掉 --limit 的重跑为准。"
        )
    )
    lines.append("")
    lines.append("### 3.3 new judge 重复判定（`--repeat`）")
    lines.append("")
    repeat_stats = s["repeat_stats"]
    if bundle.repeat <= 1:
        lines.append(
            f"本轮 `--repeat {bundle.repeat}`：new 侧每对只判 1 次，未做重复采样，"
            "因此**判定波动未测**（temperature=0 仍可能有 provider 端非确定性）。"
        )
    else:
        lines.append("| 项 | 值 |")
        lines.append("|---|---|")
        lines.append(f"| 每对重复次数 | {repeat_stats['repeat']} |")
        lines.append(f"| true / false / error 票数 | {repeat_stats['true_votes']} / "
                     f"{repeat_stats['false_votes']} / {repeat_stats['error_votes']} |")
        lines.append(f"| 波动对（true/false 不一致） | {repeat_stats['volatile_pairs']} |")
        lines.append(f"| 稳定对 | {repeat_stats['stable_pairs']} |")
        lines.append("")
        lines.append(
            "口径：new 侧多数结果 = true 票多于 false 票，否则 false（平票按 false，保守）；"
            "old 侧仍只判 1 次，不参与重复统计；TP/FP/FN 用 new 的多数结果重建。"
        )
    lines.append("")
    lines.append("## 4. 翻转对明细")
    lines.append("")
    if flip_counts["total"] == 0:
        lines.append("无翻转对。")
        lines.append("")
    for arrow, title in (
        ("old_false_new_true", "4.1 old=false → new=true（放宽方向，需要人工重点看）"),
        ("old_true_new_false", "4.2 old=true → new=false（收紧方向）"),
    ):
        subset = [run for run in s["flips"] if flip_direction(run) == arrow]
        lines.append(f"### {title}（{len(subset)} 对）")
        lines.append("")
        if not subset:
            lines.append("无。")
            lines.append("")
            continue
        for number, run in enumerate(subset, start=1):
            expected, output = run.pair.expected, run.pair.output
            lines.append(
                f"#### {number}) `{_cell(run.pair.sample_id)}` / expected_id=`{_cell(expected.id)}` "
                f"（task_id={run.pair.task_id}）"
            )
            lines.append("")
            lines.append(
                f"- expected：who=`{_cell(expected.who)}`；what=`{_clip(expected.what)}`；"
                f"when=`{_cell(expected.when)}`；source_task_id=`{_cell(expected.source_task_id)}`"
            )
            lines.append(
                f"- output：id=`{_cell(output.id)}`；who=`{_cell(output.who)}`；"
                f"what=`{_clip(output.what)}`；when=`{_cell(output.when)}`；"
                f"source_task_id=`{_cell(output.source_task_id)}`"
            )
            lines.append(
                f"- old：equivalent={str(run.old.equivalent).lower()}；"
                f"reason=`{_clip(run.old.reason, 200)}`"
            )
            lines.append(
                f"- new：equivalent={str(run.new.equivalent).lower()}；"
                f"reason=`{_clip(run.new.reason, 200)}`"
            )
            if bundle.repeat > 1:
                votes = run.new_votes or (run.new,)
                counts = vote_summary(votes)
                lines.append(
                    f"- new 重复（{counts['total']} 次）：true×{counts['true']} / false×{counts['false']} / "
                    f"error×{counts['error']}；多数={str(counts['majority']).lower()}；"
                    f"波动={'是' if counts['volatile'] else '否'}"
                )
            lines.append("")
    lines.append("## 5. 非翻转对汇总")
    lines.append("")
    lines.append("| old \\ new | true | false | error |")
    lines.append("|---|---|---|---|")
    for old_key in ("true", "false", "error"):
        row = s["matrix"][old_key]
        lines.append(
            f"| {old_key} | {row['true']} | {row['false']} | {row['error']} |"
        )
    lines.append("")
    lines.append(
        f"- 一致对（old==new）：{s['matrix']['true']['true'] + s['matrix']['false']['false']} 对；"
        f"翻转对：{flip_counts['total']} 对；不可比（任一侧 error）："
        f"{flip_counts['incomparable']} 对。"
    )
    lines.append(
        "- 说明：old/new 都判 false 的对是双方都不认可（不是翻转）；"
        "不可比对无法归因，不计入翻转统计。"
    )
    lines.append("")
    lines.append("## 6. judge 调用失败明细")
    lines.append("")
    if not s["failures"]:
        lines.append("无（0 次失败）。")
        lines.append("")
    else:
        lines.append("| sample_id | expected_id | output_id | 失败侧 | 错误 |")
        lines.append("|---|---|---|---|---|")
        for run in s["failures"]:
            side = "old" if run.old.source == "error" else "new"
            error = run.old.error if side == "old" else run.new.error
            lines.append(
                f"| {_cell(run.pair.sample_id)} | {_cell(run.pair.expected.id)} | "
                f"{_cell(run.pair.output.id)} | {side} | {_cell(error)} |"
            )
        lines.append("")
    lines.append("## 7. 逐样本重建（附录 A）")
    lines.append("")
    lines.append("| sample_id | task_id | expected | outputs | 精确对 | 候选对 | 翻转 | old TP/FP/FN | new TP/FP/FN | 备注 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for row in s["rows"]:
        note = ""
        if row["artifact_missing"]:
            note = "无 artifact"
        elif row["artifact_error"]:
            note = row["artifact_error"]
        old_m = row["old"]
        new_m = row["new"]
        lines.append(
            f"| {_cell(row['sample_id'])} | {row['task_id']} | {row['expected']} | "
            f"{row['outputs']} | {row['exact_pairs']} | {row['candidate_pairs']} | {row['flips']} | "
            f"{old_m['tp']}/{old_m['fp']}/{old_m['fn']} | {new_m['tp']}/{new_m['fp']}/{new_m['fn']} | "
            f"{_cell(note)} |"
        )
    lines.append("")
    lines.append("## 8. 限制与未验证项")
    lines.append("")
    lines.append(
        "- 只读审计：没有重跑 B，也没有改产品/阈值/标签；`0.2045` 与 `0.3037` 的逐对归因"
        "以本次同批候选对受控重判为准。"
    )
    lines.append(
        "- judge 单轮 temperature=0 仍可能有 provider 端非确定性；"
        + (
            f"new 侧已重复 {bundle.repeat} 次并按多数结果统计（波动 {s['repeat_stats']['volatile_pairs']} 对），"
            "但仍是抽样估计；old 侧只判 1 次。"
            if bundle.repeat > 1
            else "本轮未做重复采样，因此个别对可能与历史 run 判定不同。"
        )
    )
    lines.append(
        "- 候选面只覆盖 who 相等且 bigram/词重叠 top3 的对；top3 之外不做 judge，"
        "与产品口径一致（这也是产品 F1 的一部分限制）。"
    )
    missing = s["artifact_missing"]
    if missing:
        lines.append(
            f"- 无 B artifact 的样本：{', '.join(missing)}（B 侧失败或结构非法，无候选对；"
            "其期望项在重建指标中记为 FN）。"
        )
    lines.append(
        "- 成本为按 A catalog 单价的估算值，不是 A 侧 usage_record 实测；B 未重跑，无 B 成本。"
    )
    lines.append("")
    lines.append("## 9. prompt 原文与复现（附录 B）")
    lines.append("")
    lines.append("### old prompt（`git 9077326:eval/p6/semantic.py`）")
    lines.append("")
    lines.append("```text")
    lines.append(bundle.old_prompt.system)
    lines.append("```")
    lines.append("")
    lines.append("### new prompt（当前工作区 `eval/p6/semantic.py`）")
    lines.append("")
    lines.append("```text")
    lines.append(bundle.new_prompt.system)
    lines.append("```")
    lines.append("")
    lines.append("复现：")
    lines.append("")
    lines.append("```powershell")
    lines.append(
        "python -m eval.p6.flip_audit "
        "--eval D:\\new\\artifacts\\P6-C3\\p6-50-eval.json "
        "--artifacts-db data\\p6-eval-agent-183423.db "
        "--old-prompt-ref git:9077326:eval/p6/semantic.py "
        "--new-prompt-file eval/p6/semantic.py"
        + (f" --limit {bundle.limit}" if bundle.limit else "")
        + (f" --repeat {bundle.repeat}" if bundle.repeat > 1 else "")
    )
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
    ) as handle:
        handle.write(text)
        temp_name = handle.name
    os.replace(temp_name, path)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    _write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


@dataclass
class AuditConfig:
    eval_path: Path
    artifacts_db: Path
    old_prompt_spec: str
    new_prompt_file: Path
    report_path: Path
    json_path: Path
    judge_model: str
    temperature: float
    max_tokens: int
    concurrency: int
    limit: int | None
    a_env_file: Path
    a_base_url: str
    a_container: str
    judge_bridge: str
    user_id: int
    dry_run: bool
    max_consecutive_failures: int
    repeat: int = 1
    token: str = field(default="", repr=False)


def _read_env_file(path: Path | None) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def build_config(argv: Sequence[str] | None = None) -> AuditConfig:
    parser = argparse.ArgumentParser(
        prog="python -m eval.p6.flip_audit", description="P6 judge 新旧 prompt 翻转配对审计（只读）"
    )
    parser.add_argument("--eval", default=os.environ.get("P6_EVAL_JSON", str(DEFAULT_EVAL_PATH)))
    parser.add_argument(
        "--artifacts-db",
        default=os.environ.get("P6_ARTIFACTS_DB", str(DEFAULT_ARTIFACTS_DB)),
    )
    parser.add_argument(
        "--old-prompt-ref",
        default=os.environ.get("P6_OLD_PROMPT_REF", DEFAULT_OLD_PROMPT_SPEC),
        help="old prompt 来源：git:<ref>:<path> 或文件",
    )
    parser.add_argument(
        "--new-prompt-file",
        default=os.environ.get("P6_NEW_PROMPT_FILE", str(REPO_ROOT / "eval" / "p6" / "semantic.py")),
    )
    parser.add_argument(
        "--report",
        default=os.environ.get("P6_FLIPS_REPORT", str(DEFAULT_REPORT_PATH)),
    )
    parser.add_argument(
        "--json-out",
        default=os.environ.get("P6_FLIPS_JSON", str(DEFAULT_JSON_PATH)),
    )
    parser.add_argument("--judge-model", default=os.environ.get("P6_JUDGE_MODEL", ""))
    parser.add_argument(
        "--temperature",
        type=float,
        default=float(os.environ.get("P6_JUDGE_TEMPERATURE", str(JUDGE_TEMPERATURE))),
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=int(os.environ.get("P6_JUDGE_MAX_TOKENS", str(JUDGE_MAX_TOKENS))),
    )
    parser.add_argument("--concurrency", type=int, default=int(os.environ.get("P6_FLIPS_CONCURRENCY", "4")))
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--a-env-file", default=os.environ.get("P6_A_ENV_FILE", str(DEFAULT_A_ENV_FILE)))
    parser.add_argument("--a-base-url", default=os.environ.get("P6_A_BASE_URL", A_BASE_URL))
    parser.add_argument("--a-container", default=os.environ.get("P6_A_CONTAINER", A_CONTAINER))
    parser.add_argument("--judge-bridge", choices=("auto", "docker", "direct"), default="auto")
    parser.add_argument("--user", default=os.environ.get("EVAL_A_USER_ID", "1"))
    parser.add_argument("--max-consecutive-failures", type=int, default=10)
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="new judge 每对重复次数（默认 1）；old judge 仍只判 1 次",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印候选对规模，不调 LLM")
    parser.add_argument("--token", default="", help="一般不用；优先 AGENT_INTERNAL_TOKEN 或 --a-env-file")
    args = parser.parse_args(argv)

    if args.limit is not None and args.limit < 1:
        raise AuditConfigError("--limit 必须 >= 1")
    if args.concurrency < 1:
        raise AuditConfigError("--concurrency 必须 >= 1")
    if args.max_tokens < 1:
        raise AuditConfigError("--max-tokens 必须 >= 1")
    if not 0.0 <= args.temperature <= 2.0:
        raise AuditConfigError("--temperature 必须在 0..2")
    if args.repeat < 1:
        raise AuditConfigError("--repeat 必须 >= 1")

    env_file = _read_env_file(Path(args.a_env_file) if args.a_env_file else None)
    token = (
        args.token.strip()
        or os.environ.get("AGENT_INTERNAL_TOKEN", "").strip()
        or env_file.get("AGENT_INTERNAL_TOKEN", "").strip()
    )
    model = (
        args.judge_model.strip()
        or env_file.get("LLM_MODEL", "").strip()
        or DEFAULT_JUDGE_MODEL
    )
    bridge = args.judge_bridge
    if bridge == "auto":
        bridge = "direct"
    return AuditConfig(
        eval_path=Path(args.eval),
        artifacts_db=Path(args.artifacts_db),
        old_prompt_spec=args.old_prompt_ref,
        new_prompt_file=Path(args.new_prompt_file),
        report_path=Path(args.report),
        json_path=Path(args.json_out),
        judge_model=model,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        concurrency=args.concurrency,
        limit=args.limit,
        a_env_file=Path(args.a_env_file) if args.a_env_file else DEFAULT_A_ENV_FILE,
        a_base_url=args.a_base_url.rstrip("/"),
        a_container=args.a_container,
        judge_bridge=bridge,
        user_id=int(args.user),
        dry_run=args.dry_run,
        max_consecutive_failures=args.max_consecutive_failures,
        repeat=args.repeat,
        token=token,
    )


def _git(repo_root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    return (completed.stdout or "").strip() if completed.returncode == 0 else ""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_judge_client(config: AuditConfig, token: str) -> tuple[Any, Callable[[], None]]:
    if config.judge_bridge == "docker":
        bridge = start_bridge(
            BridgeConfig(image=B_IMAGE, a_container=config.a_container, user_id=config.user_id),
            token,
        )
        client = DockerExecChatClient(bridge, user_id=config.user_id)
        return client, lambda: stop_bridge(bridge)
    client = InternalChatClient(config.a_base_url, token, user_id=config.user_id)
    return client, client.close


def _progress(done: int, total: int, _run: PairRun) -> None:
    if done == total or done % 25 == 0:
        print(f"[flip-audit] {done}/{total} 对已判", file=sys.stderr, flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        config = build_config(argv)
    except AuditConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2

    try:
        eval_set = load_eval_set(config.eval_path)
        artifacts, sessions = load_artifacts(config.artifacts_db)
        old_prompt = load_system_prompt(config.old_prompt_spec, name="old")
        new_prompt = load_system_prompt(str(config.new_prompt_file), name="new")
        if old_prompt.system == new_prompt.system:
            raise AuditConfigError("old/new prompt 完全相同，无需翻转审计")
        samples = collect_samples(eval_set, artifacts)
        if config.limit is not None:
            samples = samples[: config.limit]
        pairs = plan_pairs(samples)
        if config.dry_run:
            print(
                json.dumps(
                    {
                        "samples": len(samples),
                        "candidate_pairs": len(pairs),
                        "judge_calls": len(pairs) * (1 + config.repeat),
                        "repeat": config.repeat,
                        "old_prompt_origin": old_prompt.origin,
                        "new_prompt_origin": new_prompt.origin,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if not pairs:
            raise AuditError("选中样本没有候选对，无可审计内容")
        if not config.token:
            raise AuditConfigError(
                "judge 需要 AGENT_INTERNAL_TOKEN（--a-env-file 或环境变量）"
            )
        client, close_client = _build_judge_client(config, config.token)
        judge_kwargs = {
            "model": config.judge_model,
            "max_tokens": config.max_tokens,
            "temperature": config.temperature,
        }
        try:
            runs, elapsed = run_audit(
                pairs,
                judge_old=PromptJudge(client, **judge_kwargs),
                judge_new=PromptJudge(client, **judge_kwargs),
                old_prompt=old_prompt,
                new_prompt=new_prompt,
                concurrency=config.concurrency,
                max_consecutive_failures=config.max_consecutive_failures,
                repeat=config.repeat,
                progress=_progress,
            )
        finally:
            close_client()
        bundle = AuditBundle(
            eval_path=config.eval_path,
            eval_sha256=eval_set.sha256,
            eval_total_samples=len(eval_set.samples),
            artifacts_db=config.artifacts_db,
            artifacts_sha256=_sha256_file(config.artifacts_db),
            sessions=sessions,
            artifacts_count=len(artifacts),
            samples=samples,
            pairs=pairs,
            runs=runs,
            old_prompt=old_prompt,
            new_prompt=new_prompt,
            model=config.judge_model,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            concurrency=config.concurrency,
            elapsed_s=elapsed,
            repo_head=_git(REPO_ROOT, "rev-parse", "--short", "HEAD"),
            repo_branch=_git(REPO_ROOT, "rev-parse", "--abbrev-ref", "HEAD"),
            generated_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            limit=config.limit,
            command=" ".join(sys.argv[1:]),
            repeat=config.repeat,
        )
        summary = summarize(bundle)
        report = render_report(bundle, summary=summary)
        payload = bundle_to_json(bundle, summary=summary)
        _write_text(config.report_path, report)
        _write_json(config.json_path, payload)
        print(
            json.dumps(
                {
                    "candidate_pairs": summary["pairs"],
                    "flips": summary["flip_counts"],
                    "calls": summary["calls"],
                    "failures": summary["failures_count"],
                    "old_f1": round(summary["old_tally"].f1, 4),
                    "new_f1": round(summary["new_tally"].f1, 4),
                    "report": str(config.report_path),
                    "json": str(config.json_path),
                },
                ensure_ascii=False,
            )
        )
        return 0
    except AuditError as exc:
        print(f"审计中止：{exc}", file=sys.stderr)
        return 3
    except (AuditConfigError, EvalSetError, JudgeBridgeError) as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())