"""P6-C3b 冻结阈值：只读 ``eval/p6/thresholds.json``，无覆盖入口。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

METRIC_KEYS = (
    "action_f1",
    "cross_material_accuracy",
    "zero_fabrication",
    "field_completeness",
    "cost_cny",
    "p95_latency_s",
)

LABELS = {
    "action_f1": "语义 F1",
    "cross_material_accuracy": "跨材料准确率",
    "zero_fabrication": "零编造",
    "field_completeness": "字段完整率",
    "cost_cny": "单次成本（元/样本）",
    "p95_latency_s": "P95 耗时（秒）",
}


class ThresholdError(RuntimeError):
    """阈值文件缺失/未冻结/结构不符。"""


@dataclass(frozen=True)
class Thresholds:
    metrics: dict[str, tuple[str, float]]
    path: Path
    sha256: str


def load_thresholds(path: str | Path) -> Thresholds:
    """读取并校验冻结阈值；``frozen != true`` 直接拒绝运行。"""
    target = Path(path)
    if not target.is_file():
        raise ThresholdError(f"阈值文件不存在: {target}")
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ThresholdError(f"阈值文件解析失败：{type(exc).__name__}") from None
    if not isinstance(raw, dict) or raw.get("frozen") is not True:
        raise ThresholdError("阈值文件未冻结（frozen != true），拒绝运行")
    metrics_raw = raw.get("metrics")
    if not isinstance(metrics_raw, dict):
        raise ThresholdError("thresholds.metrics 缺失")
    unknown = set(metrics_raw) - set(METRIC_KEYS)
    missing = set(METRIC_KEYS) - set(metrics_raw)
    if unknown or missing:
        raise ThresholdError(f"阈值键不匹配：缺少={sorted(missing)} 多出={sorted(unknown)}")
    metrics: dict[str, tuple[str, float]] = {}
    for key in METRIC_KEYS:
        spec = metrics_raw[key]
        if not isinstance(spec, dict):
            raise ThresholdError(f"阈值 {key} 必须是对象")
        op, value = spec.get("op"), spec.get("value")
        if op not in (">=", "<=", "==") or isinstance(value, bool) or not isinstance(
            value, (int, float)
        ):
            raise ThresholdError(f"阈值 {key} 的 op/value 非法")
        metrics[key] = (op, float(value))
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    return Thresholds(metrics=metrics, path=target, sha256=digest)


def passes(value: float | None, op: str, threshold: float) -> bool:
    if value is None:
        return False
    if op == ">=":
        return value >= threshold
    if op == "<=":
        return value <= threshold
    return abs(value - threshold) <= 1e-9


@dataclass
class Metric:
    key: str
    value: float | None
    numerator: float | None = None
    denominator: float | None = None
    note: str = ""
    op: str = ""
    threshold: float = 0.0
    passed: bool | None = None

    @property
    def label(self) -> str:
        return LABELS.get(self.key, self.key)

    def format_value(self) -> str:
        if self.value is None:
            return "n/a"
        if self.key == "cost_cny":
            return f"{self.value:.4f}"
        if self.key == "p95_latency_s":
            return f"{self.value:.1f}"
        if self.key == "zero_fabrication":
            return f"{self.value:.4f}"
        return f"{self.value:.4f}"

    def format_threshold(self) -> str:
        value = f"{self.threshold:.2f}" if self.key not in ("p95_latency_s",) else f"{self.threshold:.0f}"
        return f"{self.op} {value}"

    def format_ratio(self) -> str:
        if self.numerator is None or self.denominator is None:
            return "—"
        return f"{_num(self.numerator)}/{_num(self.denominator)}"


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.4f}"


@dataclass
class Gate:
    metrics: list[Metric]
    passed: bool
    smoke: bool = False
    failures: list[str] = field(default_factory=list)


def evaluate(metrics: list[Metric], thresholds: Thresholds, *, smoke: bool) -> Gate:
    """给指标填 op/threshold/passed；smoke 模式只展示不判定。"""
    ordered: list[Metric] = []
    failures: list[str] = []
    for key in METRIC_KEYS:
        metric = next((item for item in metrics if item.key == key), None)
        if metric is None:
            metric = Metric(key=key, value=None, note="指标缺失")
        metric.op, metric.threshold = thresholds.metrics[key]
        metric.passed = passes(metric.value, metric.op, metric.threshold) if not smoke else None
        if not smoke and not metric.passed:
            failures.append(f"{key}={metric.format_value()} 未达 {metric.format_threshold()}")
        ordered.append(metric)
    return Gate(metrics=ordered, passed=not failures, smoke=smoke, failures=failures)