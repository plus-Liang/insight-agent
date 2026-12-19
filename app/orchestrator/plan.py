"""计划 DAG 的原语：一步一个工具，``depends_on`` 只允许指向更早的步骤。

默认计划由编排层按「问材料（ask）」的两条路径生成（选材料 / 不选材料），
上限 6 步由执行器强制（``STEP_LIMIT``）。工具函数通过 ``run`` 闭包注入，
测试可直接构造自定义计划来验证步数/超时等边界，不需要真 A。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class StepOutcome:
    """单步结果：只带 token 计数，不带正文。"""

    tokens: int = 0


@dataclass
class RunContext:
    """一次会话的可变执行上下文（仅在内存里，落库的只有元数据）。"""

    session_id: str
    user_id: str
    task_id: str
    goal: str
    context: dict[str, Any] = field(default_factory=dict)
    raw_output: str = ""
    artifact: dict[str, Any] | None = None
    llm_calls: int = 0
    total_tokens: int = 0
    #: P0 多选：勾选的 1..5 条材料 id（字符串形式，顺序即用户勾选顺序）。
    material_ids: list[str] = field(default_factory=list)
    #: P0 多选：用户的自由问题（创建会话时落 run_meta，重试时原样复用）。
    question: str = ""
    #: P0 多选：逐条材料的 ``{task, result}``（只保留结构化字段，不含 transcript）。
    materials: list[dict[str, Any]] = field(default_factory=list)
    #: D-376 会话短记忆：最近 ≤8 轮（问题/答摘要/材料 id），有界、不含正文。
    history: list[dict[str, Any]] = field(default_factory=list)
    #: D-382 自动检索的"提示材料"：用户选的材料优先检索，无命中再全库。
    hint_material_ids: list[str] = field(default_factory=list)
    #: D-404 时间窗标签（"上个月"/"最近3天"…）；非空表示材料已按时间筛过。
    time_window: str | None = None
    #: D-406 邻近窗口：问题指向"这段/这里"时，只取命中片段前后各 N 段连续原文。
    window_task_id: str | None = None
    window_span: tuple[int, int] | None = None
    #: D-415：用户勾选了材料（这时是硬过滤，回答要注明"仅基于勾选的 N 份"）。
    selected_by_user: bool = False


@dataclass(frozen=True)
class PlanStep:
    """计划中的一步。

    ``optional=True`` 的工具失败只记 WARN + 该步 ``failed``，不拖垮整个会话。
    """

    no: int
    tool: str
    depends_on: tuple[int, ...]
    run: Callable[[RunContext], StepOutcome]
    optional: bool = False


def validate_plan(plan: list[PlanStep]) -> None:
    """校验 DAG 形状：步骤号唯一且递增，依赖只能指向更早的步骤。"""
    seen: set[int] = set()
    for step in plan:
        if step.no < 1 or step.no in seen:
            raise ValueError(f"invalid plan: duplicate or non-positive step number {step.no}")
        missing = [dep for dep in step.depends_on if dep not in seen]
        if missing:
            raise ValueError(f"invalid plan: step {step.no} depends on non-previous steps {missing}")
        seen.add(step.no)
