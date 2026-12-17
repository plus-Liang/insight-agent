"""P6-C3b 语义评测入口：逐样本跑 B CLI → 语义匹配 → 六指标 → 冻结阈值 → 报告。

用法（全量，Lead 执行）::

    python -m eval.p6.run

冒烟（不判定、不跑真 LLM）::

    python -m eval.p6.run --limit 2 --b-fake-a ok --judge fake

关键约束（卡面）：
- 只把 ``task_id`` 传给 B；不读/不传 transcript；
- 阈值只读 ``eval/p6/thresholds.json``，无覆盖入口；``--limit`` 只冒烟不判定；
- 全量任一指标不达标 → exit 1；配置/输入错误 → exit 2；
- judge 调用数/token/成本独立统计，报告单列，不计入 B 阈值成本。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from eval.p6 import b_cli, cost as cost_mod, gate, metrics, report
from eval.p6.eval_set import (
    EvalSample,
    EvalSet,
    EvalSetError,
    load_eval_set,
    resolve_source_task_id,
)
from eval.p6.judge_bridge import (
    BridgeConfig,
    DockerExecChatClient,
    JudgeBridgeError,
    start_bridge,
    stop_bridge,
)
from eval.p6.semantic import (
    ActionView,
    InternalChatClient,
    JudgeCache,
    JudgeLike,
    MatchOutcome,
    SemanticJudge,
    SimulatedJudge,
    match_actions,
    normalize_who,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EVAL_PATH = Path(r"D:\new\artifacts\P6-C3\p6-50-eval.json")
DEFAULT_THRESHOLDS = Path(__file__).resolve().parent / "thresholds.json"
DEFAULT_A_ENV_FILE = Path(r"D:\new\projects\meeting-notes-wt-p6c3\.env")
DEFAULT_REPORTS_DIR = REPO_ROOT / "reports"
DEFAULT_CACHE_PATH = REPO_ROOT / "data" / "eval" / "p6-judge-cache.json"
DEFAULT_JUDGE_MODEL = "deepseek-flash"
DEFAULT_DB_CONTAINER = "mn-p6c3-postgres-1"
DEFAULT_DB_USER = "mn"
DEFAULT_DB_NAME = "meetingnotes"


class ConfigError(RuntimeError):
    """运行配置缺失/非法（消息不含 token）。"""


@dataclass
class RunConfig:
    eval_path: Path
    thresholds_path: Path
    report_path: Path
    limit: int | None
    offset: int
    b: b_cli.BCliConfig
    judge_mode: str
    judge_model: str
    judge_cache_path: Path | None
    judge_bridge: str
    token: str = field(default="", repr=False)
    a_base_url: str = b_cli.DEFAULT_HOST_A_BASE_URL
    a_container: str = b_cli.DEFAULT_A_CONTAINER
    user_id: int = 1
    db_container: str = DEFAULT_DB_CONTAINER
    db_user: str = DEFAULT_DB_USER
    db_name: str = DEFAULT_DB_NAME
    precomputed_cost: dict[int, float] | None = None


@dataclass
class RunOutcome:
    eval_set: EvalSet
    outcomes: list[metrics.SampleOutcome]
    gate_result: gate.Gate
    metrics: list[gate.Metric]
    report_path: Path
    judge_stats: dict[str, Any]
    judge_records: list[Any]
    elapsed_s: float


def run_eval(
    config: RunConfig,
    *,
    b_runner: Callable[[int, str], b_cli.BResult] | None = None,
    judge: JudgeLike | None = None,
    cost_source: cost_mod.CostSource | None = None,
    now: datetime | None = None,
) -> RunOutcome:
    started_at = now or datetime.now().astimezone()
    clock = time.perf_counter()
    eval_set = load_eval_set(config.eval_path)
    thresholds = gate.load_thresholds(config.thresholds_path)
    samples = eval_set.samples[config.offset :]
    if config.limit is not None:
        samples = samples[: config.limit]
    if not samples:
        raise EvalSetError("--offset/--limit 选中 0 条样本")

    runner = b_runner or (
        lambda task_id, goal, materials=None, question=None: b_cli.run_b(
            task_id, goal, config.b, materials=materials, question=question
        )
    )
    source = cost_source or cost_mod.CostSource(
        precomputed=config.precomputed_cost,
        container=config.db_container,
        db_user=config.db_user,
        db_name=config.db_name,
    )
    bridge_name: str | None = None
    judge_impl = judge
    try:
        if judge_impl is None:
            judge_impl, bridge_name = _build_judge(config)
        # D-372：零编造口径 = 来源必须可解析到"该用户真实存在的任务"（含同场景 related 任务），
        # 而不是只认当前/M1——related carry-over 是产品特性，不该被判成编造。
        probe = TaskExistenceProbe(config)
        outcomes = [
            _run_one(
                sample, config, runner, judge_impl, source, eval_set.all_task_ids, probe
            )
            for sample in samples
        ]
    finally:
        if judge_impl is not None:
            judge_impl.flush()
            close = getattr(judge_impl, "close", None)
            if callable(close):
                close()
        if bridge_name is not None:
            stop_bridge(bridge_name)

    aggregated = metrics.aggregate(
        outcomes,
        cost_mode=source.mode,
        cost_error=source.error,
        cost_rows=source.rows,
    )
    smoke = config.limit is not None
    gate_result = gate.evaluate(aggregated, thresholds, smoke=smoke)
    meta = _meta(config, eval_set, outcomes, started_at, smoke, clock)
    text = report.render_report(
        meta=meta,
        gate=gate_result,
        rows=[item.row() for item in outcomes],
        judge_stats=judge_impl.stats.as_dict() if judge_impl is not None else {},
        judge_records=judge_impl.records if judge_impl is not None else [],
        thresholds=thresholds,
    )
    config.report_path.parent.mkdir(parents=True, exist_ok=True)
    config.report_path.write_text(text, encoding="utf-8")
    return RunOutcome(
        eval_set=eval_set,
        outcomes=outcomes,
        gate_result=gate_result,
        metrics=gate_result.metrics,
        report_path=config.report_path,
        judge_stats=judge_impl.stats.as_dict() if judge_impl is not None else {},
        judge_records=judge_impl.records if judge_impl is not None else [],
        elapsed_s=time.perf_counter() - clock,
    )


def _build_judge(config: RunConfig) -> tuple[JudgeLike, str | None]:
    if config.judge_mode == "fake":
        return SimulatedJudge(), None
    cache = JudgeCache(config.judge_cache_path, model=config.judge_model) if config.judge_cache_path else None
    if config.judge_bridge == "docker":
        bridge_name = start_bridge(
            BridgeConfig(
                image=config.b.image,
                a_container=config.a_container,
                user_id=config.user_id,
            ),
            config.token,
        )
        client = DockerExecChatClient(bridge_name, user_id=config.user_id)
        return SemanticJudge(client, model=config.judge_model, cache=cache), bridge_name
    client = InternalChatClient(config.a_base_url, config.token, user_id=config.user_id)
    return SemanticJudge(client, model=config.judge_model, cache=cache), None


def _run_one(
    sample: EvalSample,
    config: RunConfig,
    b_runner: Callable[..., b_cli.BResult],
    judge: JudgeLike,
    cost_source: cost_mod.CostSource,
    all_task_ids: set[int],
    probe: "TaskExistenceProbe | None" = None,
) -> metrics.SampleOutcome:
    task_id = sample.current_task_id
    started_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    started = time.perf_counter()
    # 跨材料样本走产品真实的"多选材料 + 提问"链路（P0）；单材料仍走单任务。
    material_ids = [m.task_id for m in sample.materials]
    multi = len(material_ids) > 1
    try:
        result = b_runner(
            task_id,
            sample.goal,
            materials=material_ids if multi else None,
            question=_multi_question(sample.goal) if multi else None,
        )
    except TypeError:  # 兼容旧的三方/测试 runner（只收两个位置参数）
        result = b_runner(task_id, sample.goal)
    latency = result.latency_s or (time.perf_counter() - started)
    b_cost = 0.0 if result.fake_a else cost_source.fetch(task_id, since=started_utc)
    outcome = metrics.SampleOutcome(
        sample=sample, ok=False, latency_s=latency, b_cost=b_cost, fake_a=result.fake_a
    )
    if result.exit_code != 0 or result.artifact is None or result.status != "succeeded":
        _mark_sample_failed(
            outcome,
            result.error_code
            or result.artifact_parse_error
            or f"B 返回 {result.status or '无状态'}（exit={result.exit_code}）",
        )
        return outcome
    outputs = _parse_outputs(sample, result.artifact)
    if outputs is None:
        _mark_sample_failed(outcome, "artifact.action_items 结构非法")
        return outcome
    outcome.outputs = outputs

    calls_before = judge.stats.calls
    hits_before = judge.stats.cache_hits
    tokens_before = judge.stats.prompt_tokens + judge.stats.completion_tokens
    outcome.match = match_actions(sample.expected, outputs, judge, task_id=task_id)
    outcome.judge_calls = judge.stats.calls - calls_before
    outcome.judge_cache_hits = judge.stats.cache_hits - hits_before
    outcome.judge_tokens = (
        judge.stats.prompt_tokens + judge.stats.completion_tokens - tokens_before
    )

    pair_map = {left: right for left, right in outcome.match.pairs}
    _source_checks(sample, outputs, outcome, all_task_ids, probe)
    _completeness_checks(sample, outputs, pair_map, outcome)
    _cross_checks(sample, outputs, pair_map, outcome)
    outcome.ok = True
    return outcome


def _multi_question(goal: str) -> str:
    """多选链路的问题：评测跨材料样本用它，保证 B 走 goal=ask 的产品路径。"""
    if goal == "weekly":
        return ("这两份材料里，本周还没做完、需要继续跟的事情有哪些？"
                "请逐条写进 action_items，并注明每条来自哪份材料（source_task_id）。")
    if goal == "study_plan":
        return ("这两份材料里，学习计划上还没完成的事项有哪些？"
                "请逐条写进 action_items，并注明每条来自哪份材料（source_task_id）。")
    return ("这两份材料里有哪些还没做完的待办？"
            "请逐条写进 action_items，并注明每条来自哪份材料（source_task_id）。")


class TaskExistenceProbe:
    """D-372：用 A 的 internal 端点判断"来源任务是否真实存在"（不再依赖 docker exec psql）。

    A 对该用户不存在/已删除的任务返回 404，存在返回 200；结果按 id 缓存。
    token/基址不可用时一律返回 False（退回旧口径，不阻塞评测）。
    """

    def __init__(self, config: RunConfig) -> None:
        self._base = (config.a_base_url or "").rstrip("/")
        self._token = config.token
        self._user = str(config.user_id)
        self._cache: dict[int, bool] = {}

    def exists(self, task_id: int) -> bool:
        if task_id in self._cache:
            return self._cache[task_id]
        ok = False
        if self._base and self._token:
            import urllib.error
            import urllib.request

            request = urllib.request.Request(
                f"{self._base}/api/v1/internal/agent/tasks/{int(task_id)}",
                headers={"X-Agent-Token": self._token, "X-User-Id": self._user},
            )
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    ok = response.status == 200
            except urllib.error.HTTPError as exc:
                ok = exc.code == 200
            except Exception:  # noqa: BLE001 — 探测失败按"不可追溯"处理
                ok = False
        self._cache[task_id] = ok
        return ok


def _mark_sample_failed(outcome: metrics.SampleOutcome, error: str) -> None:
    """B 失败/产物非法：期望项全部记 FN，完整率/跨材料分母照常计入，避免指标被“无输出”掩盖。"""
    sample = outcome.sample
    outcome.error = error
    outcome.ok = False
    outcome.outputs = []
    outcome.match = MatchOutcome(tp=0, fp=0, fn=len(sample.expected), pairs=())
    outcome.complete_total = sum(1 for item in sample.expected if normalize_who(item.who))
    if sample.cross_material and sample.m1_task_id != sample.current_task_id:
        for item in sample.expected:
            if item.source_task_id != str(sample.m1_task_id):
                continue
            outcome.cross_expected += 1
            outcome.cross_detail.append(f"{item.id.split('#')[-1]}=miss")


def _parse_outputs(sample: EvalSample, artifact: dict[str, Any]) -> list[ActionView] | None:
    items = artifact.get("action_items")
    if not isinstance(items, list):
        return None
    if any(not isinstance(item, dict) for item in items):
        return None
    return [
        ActionView.from_mapping(item, fallback_id=f"{sample.id}#out{index}")
        for index, item in enumerate(items, start=1)
    ]


def _source_checks(
    sample: EvalSample,
    outputs: Sequence[ActionView],
    outcome: metrics.SampleOutcome,
    all_task_ids: set[int],
    probe: "TaskExistenceProbe | None" = None,
) -> None:
    # D-372：合法来源 = 评测集材料 ∪ 该用户真实存在的任务（related carry-over 也是真实来源）。
    # 探测不可用（假 A / token 缺失）时退回旧口径，不影响单测与离线冒烟。
    valid_ids = set(sample.valid_source_ids) | set(all_task_ids)
    for output in outputs:
        resolved = resolve_source_task_id(output.source_task_id, sample)
        outcome.source_total += 1
        if resolved in valid_ids:
            outcome.source_ok += 1
            continue
        if resolved is not None and probe is not None and probe.exists(resolved):
            outcome.source_ok += 1
            continue
        outcome.source_violations.append(
            {
                "sample_id": sample.id,
                "item_id": output.id,
                "source_task_id": output.source_task_id,
                "reason": (
                    "缺少可解析的 source_task_id"
                    if resolved is None
                    else f"source_task_id={resolved} 不是该用户可追溯的任务（当前/M1/related 均不含）"
                ),
            }
        )


def _completeness_checks(
    sample: EvalSample,
    outputs: Sequence[ActionView],
    pair_map: dict[int, int],
    outcome: metrics.SampleOutcome,
) -> None:
    for index, expected in enumerate(sample.expected):
        if not normalize_who(expected.who):
            continue
        outcome.complete_total += 1
        right = pair_map.get(index)
        if right is not None and normalize_who(outputs[right].who):
            outcome.complete += 1


def _cross_checks(
    sample: EvalSample,
    outputs: Sequence[ActionView],
    pair_map: dict[int, int],
    outcome: metrics.SampleOutcome,
) -> None:
    if not sample.cross_material or sample.m1_task_id == sample.current_task_id:
        return
    for index, expected in enumerate(sample.expected):
        if expected.source_task_id != str(sample.m1_task_id):
            continue
        outcome.cross_expected += 1
        right = pair_map.get(index)
        hit = right is not None and (
            resolve_source_task_id(outputs[right].source_task_id, sample) == sample.m1_task_id
        )
        if hit:
            outcome.cross_hits += 1
        item_id = expected.id.split("#")[-1]
        outcome.cross_detail.append(f"{item_id}={'hit' if hit else 'miss'}")


def _meta(
    config: RunConfig,
    eval_set: EvalSet,
    outcomes: Sequence[metrics.SampleOutcome],
    started_at: datetime,
    smoke: bool,
    clock: float,
) -> dict[str, Any]:
    branch, head = _git_info(config.b.repo_root)
    return {
        "dataset_label": eval_set.dataset or "p6-50",
        "generated_at": started_at.isoformat(timespec="seconds"),
        "mode_label": "SMOKE（--limit 抽样；不判定）" if smoke else "FULL（冻结阈值判定）",
        "dataset_path": str(eval_set.path),
        "dataset_sha256": eval_set.sha256,
        "sample_count": len(outcomes),
        "total_count": len(eval_set.samples),
        "b_branch": branch,
        "b_head": head,
        "b_mode": config.b.mode + ("（--fake-a 模拟）" if config.b.fake_a else ""),
        "a_base": config.a_base_url,
        "judge_mode": "fake（确定性替代，不调用 LLM）" if config.judge_mode == "fake" else "real（A internal chat）",
        "judge_model": config.judge_model,
        "elapsed_s": time.perf_counter() - clock,
        "report_path": str(config.report_path),
    }


def _git_info(repo_root: Path) -> tuple[str, str]:
    def run(args: list[str]) -> str:
        try:
            completed = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
                check=False,
            )
            return (completed.stdout or "").strip()
        except (OSError, subprocess.TimeoutExpired):
            return ""

    return run(["rev-parse", "--abbrev-ref", "HEAD"]) or "unknown", run(
        ["rev-parse", "--short", "HEAD"]
    ) or "unknown"


def read_env_file(path: Path | None) -> dict[str, str]:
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


def build_config(argv: Sequence[str] | None = None) -> RunConfig:
    parser = argparse.ArgumentParser(prog="python -m eval.p6.run", description="P6-C3b 语义评测")
    parser.add_argument("--eval", default=os.environ.get("P6_EVAL_JSON", str(DEFAULT_EVAL_PATH)))
    parser.add_argument("--thresholds", default=str(DEFAULT_THRESHOLDS))
    parser.add_argument("--limit", type=int, default=None, help="冒烟样本数；设置后不判定阈值")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--report", default=None)
    parser.add_argument("--a-env-file", default=os.environ.get("P6_A_ENV_FILE", str(DEFAULT_A_ENV_FILE)))
    parser.add_argument("--a-base-url", default=os.environ.get("P6_A_BASE_URL", b_cli.DEFAULT_HOST_A_BASE_URL))
    parser.add_argument("--a-container", default=os.environ.get("P6_A_CONTAINER", b_cli.DEFAULT_A_CONTAINER))
    parser.add_argument("--b-mode", choices=("auto", "docker", "host"), default="auto")
    parser.add_argument("--b-image", default=os.environ.get("P6_B_IMAGE", b_cli.DEFAULT_IMAGE))
    parser.add_argument("--b-timeout", type=float, default=float(os.environ.get("P6_B_TIMEOUT", "180")))
    parser.add_argument("--b-fake-a", nargs="?", const="ok", default=None)
    parser.add_argument("--judge", choices=("real", "fake"), default="real")
    parser.add_argument("--judge-model", default=os.environ.get("P6_JUDGE_MODEL", ""))
    parser.add_argument("--judge-cache", default=os.environ.get("P6_JUDGE_CACHE", str(DEFAULT_CACHE_PATH)))
    parser.add_argument("--no-judge-cache", action="store_true")
    parser.add_argument("--judge-bridge", choices=("auto", "docker", "direct"), default="auto")
    parser.add_argument("--db-container", default=os.environ.get("EVAL_DB_CONTAINER", DEFAULT_DB_CONTAINER))
    parser.add_argument("--db-user", default=os.environ.get("EVAL_DB_USER", ""))
    parser.add_argument("--db-name", default=os.environ.get("EVAL_DB_NAME", ""))
    parser.add_argument("--user", default=os.environ.get("EVAL_A_USER_ID", "1"))
    args = parser.parse_args(argv)

    if args.limit is not None and args.limit < 1:
        raise ConfigError("--limit 必须 >= 1")
    if args.offset < 0:
        raise ConfigError("--offset 不能为负")
    env_file = read_env_file(Path(args.a_env_file) if args.a_env_file else None)
    token = (
        os.environ.get("AGENT_INTERNAL_TOKEN", "").strip()
        or env_file.get("AGENT_INTERNAL_TOKEN", "").strip()
    )
    db_user = args.db_user or env_file.get("POSTGRES_USER", "") or DEFAULT_DB_USER
    db_name = args.db_name or env_file.get("POSTGRES_DB", "") or DEFAULT_DB_NAME
    judge_model = (
        args.judge_model.strip()
        or env_file.get("LLM_MODEL", "").strip()
        or DEFAULT_JUDGE_MODEL
    )
    b_mode = args.b_mode
    if b_mode == "auto":
        # 默认宿主机直连 A 隔离栈（18117）：P6 栈已把宿主来源加入 AGENT_ALLOWED_CIDRS。
        # DSH 沙箱等无法从 Python 子进程访问 Docker API 的环境必须走 host；
        # 需要容器网络命名空间时显式 --b-mode docker。
        b_mode = "host"
    judge_bridge = args.judge_bridge
    if judge_bridge == "auto":
        judge_bridge = "docker" if b_mode == "docker" else "direct"
    if args.judge == "real" and not token:
        raise ConfigError("judge=real 需要 AGENT_INTERNAL_TOKEN（--a-env-file 或环境变量）")
    if b_mode == "docker" and not args.b_fake_a and not token:
        raise ConfigError("B docker 模式需要 AGENT_INTERNAL_TOKEN（--a-env-file 或环境变量）")
    cache_path = None if args.no_judge_cache else Path(args.judge_cache)
    run_stamp = datetime.now().strftime("%H%M%S")
    report_path = Path(args.report) if args.report else _default_report_path(args.limit, run_stamp)
    precomputed_cost = _precomputed_cost()
    return RunConfig(
        eval_path=Path(args.eval),
        thresholds_path=Path(args.thresholds),
        report_path=report_path,
        limit=args.limit,
        offset=args.offset,
        b=b_cli.BCliConfig(
            mode=b_mode,
            image=args.b_image,
            a_container=args.a_container,
            host_a_base_url=args.a_base_url.rstrip("/"),
            timeout_s=args.b_timeout,
            user_id=str(args.user),
            fake_a=args.b_fake_a,
            token=token,
            agent_db_path=_agent_db_path(b_mode, run_stamp),
        ),
        judge_mode=args.judge,
        judge_model=judge_model,
        judge_cache_path=cache_path,
        judge_bridge=judge_bridge,
        token=token,
        a_base_url=args.a_base_url.rstrip("/"),
        a_container=args.a_container,
        user_id=int(args.user),
        db_container=args.db_container,
        db_user=db_user,
        db_name=db_name,
        precomputed_cost=precomputed_cost,
    )


def _precomputed_cost() -> dict[int, float] | None:
    try:
        return cost_mod.parse_cost_env(os.environ.get("EVAL_COST_JSON"))
    except cost_mod.CostQueryError as exc:
        raise ConfigError(f"EVAL_COST_JSON 非法：{exc}") from None


def _default_report_path(limit: int | None, stamp: str) -> Path:
    date = datetime.now().strftime("%Y%m%d")
    slug = f"p6-{date}-smoke" if limit is not None else f"p6-{date}"
    candidate = DEFAULT_REPORTS_DIR / f"{slug}.md"
    if candidate.exists():
        candidate = DEFAULT_REPORTS_DIR / f"{slug}-{stamp}.md"
    return candidate


def _agent_db_path(mode: str, stamp: str) -> str:
    if mode == "docker":
        return f"/tmp/p6-eval-agent-{stamp}.db"
    return f"./data/p6-eval-agent-{stamp}.db"


def main(
    argv: Sequence[str] | None = None,
    *,
    b_runner: Callable[[int, str], b_cli.BResult] | None = None,
    judge: JudgeLike | None = None,
    cost_source: cost_mod.CostSource | None = None,
    now: datetime | None = None,
) -> int:
    try:
        config = build_config(argv)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    try:
        outcome = run_eval(
            config, b_runner=b_runner, judge=judge, cost_source=cost_source, now=now
        )
    except (EvalSetError, gate.ThresholdError, JudgeBridgeError, RuntimeError) as exc:
        print(f"run error: {exc}", file=sys.stderr)
        return 2

    smoke = config.limit is not None
    print("SMOKE（不判定）" if smoke else "FULL（冻结阈值判定）")
    print(f"samples: {len(outcome.outcomes)}")
    for metric in outcome.metrics:
        status = "—" if metric.passed is None else ("PASS" if metric.passed else "FAIL")
        print(
            f"{metric.key}: {metric.format_value()} "
            f"({metric.format_ratio()}) {metric.format_threshold()} {status}"
        )
    stats = outcome.judge_stats
    print(
        "judge: calls={calls} cache_hits={cache_hits} failures={failures} "
        "cost_cny={cost:.6f}".format(cost=float(stats.get("cost_cny", 0.0)), **stats)
    )
    print(f"report: {outcome.report_path}")
    if smoke:
        print("gate: SKIP（--limit 冒烟不判定）")
        return 0
    print(f"gate: {'PASS' if outcome.gate_result.passed else 'FAIL'}")
    return 0 if outcome.gate_result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
