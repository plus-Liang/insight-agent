"""P5-C4 主干编排包。

对外入口：``Orchestrator.run()`` → ``RunResult``；CLI 见 ``app/cli.py``。

``runner`` 依赖 ``app.tools``，而 ``app.tools.actions`` 又复用本包的 ``context`` /
``prompts``。为避免包初始化时的循环导入，这里对 runner/store 用 PEP 562 懒加载；
``from app.orchestrator import Orchestrator`` 的旧用法保持不变。
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from app.orchestrator.plan import PlanStep, RunContext, StepOutcome

_LAZY = {
    "MAX_STEPS": ("app.orchestrator.runner", "MAX_STEPS"),
    "Orchestrator": ("app.orchestrator.runner", "Orchestrator"),
    "RunResult": ("app.orchestrator.runner", "RunResult"),
    "Store": ("app.orchestrator.store", "Store"),
}

__all__ = [
    "MAX_STEPS",
    "Orchestrator",
    "PlanStep",
    "RunContext",
    "RunResult",
    "StepOutcome",
    "Store",
]


def __getattr__(name: str) -> Any:
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    value = getattr(import_module(module_name), attribute)
    globals()[name] = value
    return value
