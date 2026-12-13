"""P6-C3b 指标聚合：语义 F1 / 跨材料 / 零编造 / 完整率 / 成本 / P95。

分母口径：
- F1：TP/FP/FN 按全部样本累计；
- 跨材料：分母 = 多材料样本中 ``source_task_id=M1`` 的 carry-over 期望项数；
- 零编造：分母 = 全部输出 action_items 数（任一条来源非法即整体 < 1）；
- 完整率：分母 = expected ``who`` 非空的行动项数；
- 成本：B 会话 ``usage_record(source='agent')`` 合计 / 样本数（元/样本）；
- P95：全部 B 会话墙钟耗时的 95 分位。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from eval.p6.eval_set import EvalSample
from eval.p6.gate import Metric
from eval.p6.semantic import ActionView, MatchOutcome, p95_latency


@dataclass
class SampleOutcome:
    sample: EvalSample
    ok: bool
    error: str = ""
    latency_s: float = 0.0
    outputs: list[ActionView] = field(default_factory=list)
    match: MatchOutcome = field(default_factory=lambda: MatchOutcome(0, 0, 0, ()))
    source_ok: int = 0
    source_total: int = 0
    source_violations: list[dict[str, Any]] = field(default_factory=list)
    complete: int = 0
    complete_total: int = 0
    cross_expected: int = 0
    cross_hits: int = 0
    cross_detail: list[str] = field(default_factory=list)
    judge_calls: int = 0
    judge_cache_hits: int = 0
    judge_tokens: int = 0
    b_cost: float | None = None
    fake_a: bool = False

    def row(self) -> dict[str, Any]:
        row = {
            "sample_id": self.sample.id,
            "scene": self.sample.scene,
            "goal": self.sample.goal,
            "ok": self.ok,
            "task_ids": self.sample.task_labels,
            "actions": len(self.outputs),
            "tp": self.match.tp,
            "fp": self.match.fp,
            "fn": self.match.fn,
            "f1": self.match.f1,
            "source_ok": self.source_ok,
            "source_total": self.source_total,
            "complete": self.complete,
            "complete_total": self.complete_total,
            "cross_hits": self.cross_hits,
            "cross_expected": self.cross_expected,
            "cross_detail": "; ".join(self.cross_detail),
            "judge_calls": self.judge_calls,
            "latency_s": self.latency_s,
            "b_cost": self.b_cost,
            "source_violations": self.source_violations,
            "note": self.error,
        }
        return row


def aggregate(
    outcomes: Sequence[SampleOutcome],
    *,
    cost_mode: str,
    cost_error: str,
    cost_rows: int,
) -> list[Metric]:
    tp = sum(item.match.tp for item in outcomes)
    fp = sum(item.match.fp for item in outcomes)
    fn = sum(item.match.fn for item in outcomes)
    precision, recall = _precision(tp, fp, fn), _recall(tp, fp, fn)
    f1 = 0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall)

    cross_expected = sum(item.cross_expected for item in outcomes)
    cross_hits = sum(item.cross_hits for item in outcomes)
    cross_value = 1.0 if cross_expected == 0 else cross_hits / cross_expected

    source_ok = sum(item.source_ok for item in outcomes)
    source_total = sum(item.source_total for item in outcomes)
    zero_value = 0.0 if source_total == 0 else source_ok / source_total
    zero_note = (
        "无输出：零编造按 0 计（无来源可验证）"
        if source_total == 0
        else "每条输出 source_task_id 必须可解析到当前任务或 M1"
    )

    complete = sum(item.complete for item in outcomes)
    complete_total = sum(item.complete_total for item in outcomes)
    complete_value = 1.0 if complete_total == 0 else complete / complete_total

    known_costs = [item.b_cost for item in outcomes if item.b_cost is not None]
    if len(known_costs) != len(outcomes) or not outcomes:
        cost_metric = Metric(
            key="cost_cny",
            value=None,
            numerator=sum(known_costs) if known_costs else None,
            denominator=len(outcomes) or None,
            note=f"{cost_mode}；成本不可得：{cost_error or '部分样本查询失败'}",
        )
    else:
        rows_note = f"；{cost_rows} 行 usage_record" if cost_rows else ""
        cost_metric = Metric(
            key="cost_cny",
            value=sum(known_costs) / len(outcomes),
            numerator=sum(known_costs),
            denominator=len(outcomes),
            note=f"{cost_mode}{rows_note}（judge 成本单列）",
        )

    latencies = [item.latency_s for item in outcomes]
    p95 = p95_latency(latencies)
    return [
        Metric(
            key="action_f1",
            value=f1,
            numerator=tp,
            denominator=tp + fp + fn,
            note=f"P={precision:.4f} R={recall:.4f}；TP={tp} FP={fp} FN={fn}",
        ),
        Metric(
            key="cross_material_accuracy",
            value=cross_value,
            numerator=cross_hits,
            denominator=cross_expected,
            note="分母 = source_task_id=M1 的 carry-over 期望项；命中需 what 语义匹配 + 输出来源=M1",
        ),
        Metric(
            key="zero_fabrication",
            value=zero_value,
            numerator=source_ok,
            denominator=source_total,
            note=zero_note,
        ),
        Metric(
            key="field_completeness",
            value=complete_value,
            numerator=complete,
            denominator=complete_total,
            note="分母 = expected who 非空的行动项",
        ),
        cost_metric,
        Metric(
            key="p95_latency_s",
            value=p95,
            numerator=len(latencies),
            denominator=len(outcomes),
            note="B 会话墙钟（不含 A 建任务/转写）",
        ),
    ]


def _precision(tp: int, fp: int, fn: int) -> float:
    if tp + fp == 0:
        return 1.0 if fn == 0 else 0.0
    return tp / (tp + fp)


def _recall(tp: int, fp: int, fn: int) -> float:
    if tp + fn == 0:
        return 1.0 if fp == 0 else 0.0
    return tp / (tp + fn)