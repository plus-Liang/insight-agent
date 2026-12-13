"""P6-C3b 报告渲染：``reports/p6-<date>.md``（六指标 / 分母 / 逐条明细 / judge 分列）。"""

from __future__ import annotations

from typing import Any, Sequence

from eval.p6.gate import Gate, Thresholds
from eval.p6.semantic import JudgeRecord


def _fmt(value: Any, digits: int = 4) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _ratio(numerator: Any, denominator: Any) -> str:
    if numerator is None or denominator is None:
        return "—"
    return f"{numerator}/{denominator}"


def _status(value: bool | None) -> str:
    if value is None:
        return "不判定"
    return "PASS" if value else "FAIL"


def render_report(
    *,
    meta: dict[str, Any],
    gate: Gate,
    rows: Sequence[dict[str, Any]],
    judge_stats: dict[str, Any],
    judge_records: Sequence[JudgeRecord],
    thresholds: Thresholds,
) -> str:
    lines: list[str] = []
    add = lines.append
    add(f"# P6-C3b 语义评测报告 — {meta.get('dataset_label', 'p6-50')}")
    add("")
    add("> 本报告是写码方自测输出，不是验收报告；评测结论由 Lead 验收 + 外部异构复核决定。")
    add("")
    add("## 1. 运行元数据")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    for label, value in (
        ("生成时间", meta.get("generated_at")),
        ("运行模式", meta.get("mode_label")),
        ("评测集", f"`{meta.get('dataset_path')}`"),
        ("评测集 SHA-256", f"`{meta.get('dataset_sha256')}`"),
        ("样本数", f"{meta.get('sample_count')} / 全量 {meta.get('total_count')}"),
        ("阈值文件", f"`{thresholds.path}`（SHA-256 `{thresholds.sha256}`，frozen=true）"),
        ("B 仓库", f"`{meta.get('b_branch')}` @ `{meta.get('b_head')}`"),
        ("B 执行方式", meta.get("b_mode")),
        ("A 隔离栈", meta.get("a_base")),
        ("judge", f"{meta.get('judge_mode')}（model={meta.get('judge_model')}）"),
        ("总耗时", f"{_fmt(meta.get('elapsed_s'), 2)} s"),
        ("报告文件", f"`{meta.get('report_path')}`"),
    ):
        add(f"| {label} | {value} |")
    add("")
    add("## 2. 结论")
    add("")
    if gate.smoke:
        add("**SMOKE（--limit 抽样；不判定通过/失败）**")
    elif gate.passed:
        add("**PASS：六项指标全部达到冻结阈值。**")
    else:
        add("**FAIL：以下指标未达冻结阈值 → exit 1**")
        add("")
        for failure in gate.failures:
            add(f"- {failure}")
    add("")
    add("## 3. 六项指标")
    add("")
    add("| # | 指标 | 数值 | 阈值 | 分子/分母 | 判定 | 说明 |")
    add("|---|---|---|---|---|---|---|")
    for index, metric in enumerate(gate.metrics, start=1):
        add(
            f"| {index} | {metric.label} | {metric.format_value()} | {metric.format_threshold()} | "
            f"{metric.format_ratio()} | {_status(metric.passed)} | {metric.note or ''} |"
        )
    add("")
    add("## 4. 逐条明细")
    add("")
    add(
        "| sample_id | scene | goal | B 成功 | task_ids | 输出条数 | TP/FP/FN | F1 | 来源 OK/总 | "
        "完整 | 跨材料命中/期望 | judge 调用 | latency_s | B 成本(元) | 备注 |"
    )
    add("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for row in rows:
        add(
            f"| {row['sample_id']} | {row['scene']} | {row['goal']} | {_fmt(row['ok'])} | "
            f"{row['task_ids']} | {row['actions']} | {row['tp']}/{row['fp']}/{row['fn']} | "
            f"{_fmt(row['f1'])} | {row['source_ok']}/{row['source_total']} | "
            f"{row['complete']}/{row['complete_total']} | "
            f"{row['cross_hits']}/{row['cross_expected']} | {row['judge_calls']} | "
            f"{_fmt(row['latency_s'], 2)} | {_fmt(row['b_cost'])} | {row.get('note') or ''} |"
        )
    add("")
    add("## 5. 跨材料明细")
    add("")
    add("| sample_id | 期望 M1 carry-over | 命中 | 准确率 | 逐项 |")
    add("|---|---|---|---|---|")
    cross_rows = [row for row in rows if row["cross_expected"]]
    for row in cross_rows:
        accuracy = row["cross_hits"] / row["cross_expected"] if row["cross_expected"] else 0.0
        add(
            f"| {row['sample_id']} | {row['cross_expected']} | {row['cross_hits']} | "
            f"{accuracy:.4f} | {row.get('cross_detail') or ''} |"
        )
    if not cross_rows:
        add("| — | 0 | 0 | — | 本次无跨材料样本 |")
    add("")
    add("## 6. 零编造：来源违规清单")
    add("")
    violations = [item for row in rows for item in row.get("source_violations", [])]
    if not violations:
        add("本次没有来源非法的输出行动项。")
    else:
        add("| sample_id | item_id | source_task_id | 原因 |")
        add("|---|---|---|---|")
        for item in violations:
            add(
                f"| {item['sample_id']} | {item['item_id']} | {item['source_task_id']} | "
                f"{item['reason']} |"
            )
    add("")
    add("## 7. judge 调用与成本（独立于 B 阈值成本）")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| judge 调用数 | {judge_stats.get('calls', 0)} |")
    add(f"| 缓存命中 | {judge_stats.get('cache_hits', 0)} |")
    add(f"| 调用失败 | {judge_stats.get('failures', 0)} |")
    add(f"| 熔断跳过 | {judge_stats.get('circuit_skips', 0)} |")
    add(f"| prompt tokens | {judge_stats.get('prompt_tokens', 0)} |")
    add(f"| completion tokens | {judge_stats.get('completion_tokens', 0)} |")
    add(f"| judge 成本（元） | {_fmt(judge_stats.get('cost_cny'), 6)} |")
    add("")
    failures = [record for record in judge_records if record.source in ("error", "circuit")]
    if failures:
        add("### judge 失败明细")
        add("")
        add("| expected_id | task_id | 原因 |")
        add("|---|---|---|")
        for record in failures[:50]:
            add(f"| {record.expected_id} | {record.task_id} | {record.error or record.reason} |")
        if len(failures) > 50:
            add(f"| … | — | 其余 {len(failures) - 50} 条省略 |")
        add("")
    add("## 8. 口径与已知限制")
    add("")
    add("1. 样本来自 `p6-50-eval.json`（C3a 重建，50 samples / 60 tasks，无 transcript）；B 只拿到 task_id，" +
        "本 harness 不把 transcript 送 B。")
    add("2. 语义 F1：先做 who+what 归一化精确匹配；未命中项用 char bigram/词重叠 top 3 候选调 A " +
        "`/internal/agent/chat` 做 LLM judge（`max_tokens=256`、`temperature=0`、严格 JSON）。" +
        "judge 失败/解析失败一律回退“不匹配”并记录，不伪造命中。")
    add("3. 跨材料准确率分母 = 多材料样本中 `source_task_id=M1`（carry-over）的期望项；" +
        "命中要求 what 语义匹配且输出 source_task_id 指向 M1。")
    add("4. 零编造：每条输出 action_item 的 `source_task_id` 必须能解析到当前任务或 M1，" +
        "任一条非法则全局为 0。只带 `source_turn`、无 `source_task_id` 的输出无法在本口径内" +
        "验证（B 不拿 transcript），按非法来源计。字段完整率分母 = expected `who` 非空的行动项。")
    add("5. B 成本来自 A `usage_record(source='agent')`，在 B 会话结束后、judge 调用前取快照；" +
        "judge 成本按 token×catalog 单价单独估算，**不计入** B 阈值成本。宿主进程若无法访问 " +
        "Docker API，可用 `EVAL_COST_JSON={task_id: amount}` 预查询（口径需同为 B 会话窗口）。")
    add("6. judge 缓存的键是 `expected_id + 输出 who/what/when 哈希`；命中缓存不产生新的模型调用。")
    add("7. 已知风险：judge 被冻结为 `max_tokens=256`；推理模型（deepseek-flash）的思考 token " +
        "可能占满额度导致 JSON 截断，截断按“不匹配”回退并计入失败，会拉低 F1。")
    add("8. 未验证项：全量 50 样本、真实 judge 在 `max_tokens=256` 下的稳定性、" +
        "冻结阈值在真实 B 输出上的通过情况，均由 Lead 跑全量后确认。")
    add("")
    return "\n".join(lines)