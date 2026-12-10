"""P5-C4 主干编排包。

对外入口：``Orchestrator.run()`` → ``RunResult``；CLI 见 ``app/cli.py``。
"""

from app.orchestrator.plan import PlanStep, RunContext, StepOutcome
from app.orchestrator.runner import MAX_STEPS, Orchestrator, RunResult
from app.orchestrator.store import Store

__all__ = [
    "MAX_STEPS",
    "Orchestrator",
    "PlanStep",
    "RunContext",
    "RunResult",
    "StepOutcome",
    "Store",
]