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


def _safe_div(numerator: float, denominator: float) -> float | None:
    if not denominator:
        return None
    return numerator / denominator


def scene_breakdown(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 ``scene`` 聚合指标（微平均 P/R/F1 + 宏平均 F1 + 完整率 + 来源违规 + 延迟）。

    分工口径（与报告正文一致）：

    - 微平均：该场景所有样本的 TP/FP/FN 先求和再算 P/R/F1——"这个场景一共做对多少"；
    - 宏平均 F1：逐条 F1 的算术平均（逐条无 TP/FP/FN 的样本按 0 计入，不剔除）——"典型一条"；
    - 完整率：已匹配行动项里的字段完整数 / 应填数（分母为 0 → ``n/a``，不按 0 分充数）；
    - 来源违规：该场景累计违规条数（0 才算"零编造"）。

    场景按名称排序，保证同一份数据两次渲染结果一致（可 diff）。
    """

    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        scene = str(row.get("scene") or "（未标注）")
        bucket = buckets.setdefault(
            scene,
            {
                "scene": scene,
                "samples": 0,
                "ok": 0,
                "tp": 0,
                "fp": 0,
                "fn": 0,
                "f1_sum": 0.0,
                "complete": 0,
                "complete_total": 0,
                "violations": 0,
                "latency_sum": 0.0,
                "latency_n": 0,
            },
        )
        bucket["samples"] += 1
        if row.get("ok") is True:
            bucket["ok"] += 1
        bucket["tp"] += int(row.get("tp") or 0)
        bucket["fp"] += int(row.get("fp") or 0)
        bucket["fn"] += int(row.get("fn") or 0)
        bucket["f1_sum"] += float(row.get("f1") or 0.0)
        bucket["complete"] += int(row.get("complete") or 0)
        bucket["complete_total"] += int(row.get("complete_total") or 0)
        bucket["violations"] += len(row.get("source_violations") or [])
        latency = row.get("latency_s")
        if isinstance(latency, (int, float)):
            bucket["latency_sum"] += float(latency)
            bucket["latency_n"] += 1

    result: list[dict[str, Any]] = []
    for scene in sorted(buckets):
        bucket = buckets[scene]
        precision = _safe_div(bucket["tp"], bucket["tp"] + bucket["fp"])
        recall = _safe_div(bucket["tp"], bucket["tp"] + bucket["fn"])
        if precision is None or recall is None:
            f1 = None
        elif precision + recall == 0:
            f1 = 0.0
        else:
            f1 = 2 * precision * recall / (precision + recall)
        completeness = (
            f"{bucket['complete']}/{bucket['complete_total']}"
            if bucket["complete_total"]
            else "n/a"
        )
        result.append(
            {
                "scene": scene,
                "samples": bucket["samples"],
                "ok": bucket["ok"],
                "precision": precision,
                "recall": recall,
                "f1": f1,
                "macro_f1": bucket["f1_sum"] / bucket["samples"] if bucket["samples"] else None,
                "completeness": completeness,
                "violations": bucket["violations"],
                "latency_s": _safe_div(bucket["latency_sum"], bucket["latency_n"]),
            }
        )
    return result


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
    add("## 3. 五项指标")
    add("")
    add("| # | 指标 | 数值 | 阈值 | 分子/分母 | 判定 | 说明 |")
    add("|---|---|---|---|---|---|---|")
    for index, metric in enumerate(gate.metrics, start=1):
        add(
            f"| {index} | {metric.label} | {metric.format_value()} | {metric.format_threshold()} | "
            f"{metric.format_ratio()} | {_status(metric.passed)} | {metric.note or ''} |"
        )
    add("")
    add("## 4. 分场景指标")
    add("")
    add("> 微平均（该场景所有样本的 TP/FP/FN 先求和再算 P/R/F1）回答“这个场景一共做对多少”；" +
        "宏平均 F1 是逐条 F1 的算术平均，回答“典型一条好不好”。两者都看，避免单条长尾拉偏。")
    add("")
    add("| 场景 | 样本 | B 成功 | 微 P | 微 R | 微 F1 | 宏 F1 | 完整率 | 来源违规 | 平均延迟(s) |")
    add("|---|---|---|---|---|---|---|---|---|---|")
    for scene in scene_breakdown(rows):
        add(
            f"| {scene['scene']} | {scene['samples']} | {scene['ok']}/{scene['samples']} | "
            f"{_fmt(scene['precision'])} | {_fmt(scene['recall'])} | {_fmt(scene['f1'])} | "
            f"{_fmt(scene['macro_f1'])} | {scene['completeness']} | {scene['violations']} | "
            f"{_fmt(scene['latency_s'], 2)} |"
        )
    add("")
    add("## 5. 逐条明细")
    add("")
    add(
        "| sample_id | scene | goal | B 成功 | task_ids | 输出条数 | TP/FP/FN | F1 | 来源 OK/总 | "
        "完整 | judge 调用 | latency_s | B 成本(元) | 备注 |"
    )
    add("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for row in rows:
        add(
            f"| {row['sample_id']} | {row['scene']} | {row['goal']} | {_fmt(row['ok'])} | "
            f"{row['task_ids']} | {row['actions']} | {row['tp']}/{row['fp']}/{row['fn']} | "
            f"{_fmt(row['f1'])} | {row['source_ok']}/{row['source_total']} | "
            f"{row['complete']}/{row['complete_total']} | {row['judge_calls']} | "
            f"{_fmt(row['latency_s'], 2)} | {_fmt(row['b_cost'])} | {row.get('note') or ''} |"
        )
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
    add("1. 样本来自 `p6-40.json`（D-374 清理后：40 条单材料样本，多材料/跨材料样本已移除）；" +
        "B 只拿到 task_id，本 harness 不把 transcript 送 B。")
    add("2. 语义 F1：先做 who+what 归一化精确匹配；未命中项用 char bigram/词重叠 top 3 候选调 A " +
        "`/internal/agent/chat` 做 LLM judge（`max_tokens=256`、`temperature=0`、严格 JSON）。" +
        "judge 失败/解析失败一律回退“不匹配”并记录，不伪造命中。")
    add("3. 零编造：每条输出 action_item 的 `source_task_id` 必须能解析到该用户真实存在的任务" +
        "（含同场景 related），任一条非法则全局为 0。字段完整率（D-375 正交化）分母 = " +
        "**已匹配上的**、expected `who` 非空的行动项；召回缺口由 F1 recall 反映。")
    add("4. B 成本来自 A `usage_record(source='agent')`，在 B 会话结束后、judge 调用前取快照；" +
        "judge 成本按 token×catalog 单价单独估算，**不计入** B 阈值成本。宿主进程若无法访问 " +
        "Docker API，可用 `EVAL_COST_JSON={task_id: amount}` 预查询（口径需同为 B 会话窗口）。")
    add("5. judge 缓存的键是 `expected_id + 输出 who/what/when 哈希`；命中缓存不产生新的模型调用。")
    add("6. 已知风险：judge 被冻结为 `max_tokens=256`；推理模型（deepseek-flash）的思考 token " +
        "可能占满额度导致 JSON 截断，截断按“不匹配”回退并计入失败，会拉低 F1。")
    add("7. 未验证项：全量 40 样本、真实 judge 在 `max_tokens=256` 下的稳定性、" +
        "冻结阈值在真实 B 输出上的通过情况，均由 Lead 跑全量后确认。")
    add("")
    return "\n".join(lines)
