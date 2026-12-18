"""``report_usage`` 工具：从 step / run_meta 汇总本会话 token，**不写 A、不写库**。

数据口径：
- ``total_tokens``：优先显式传入（编排内存里最权威），否则读 ``run_meta.total_tokens``，
  最后回退到 step.tokens 之和；
- ``llm_calls``：同上，回退到 ``answer_question`` 成功步数；
- ``by_tool``：按 step.tool 聚合 tokens，只用于本地观测。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol


class StoreLike(Protocol):
    def list_steps(self, session_id: str) -> list[dict[str, Any]]: ...

    def list_meta(self, session_id: str) -> dict[str, str]: ...


@dataclass(frozen=True)
class UsageReport:
    session_id: str
    steps: int = 0
    llm_calls: int = 0
    total_tokens: int = 0
    by_tool: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "steps": self.steps,
            "llm_calls": self.llm_calls,
            "total_tokens": self.total_tokens,
            "by_tool": dict(self.by_tool),
        }


def _int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


class ReportUsageTool:
    """汇总 token；只读 ``Store`` 的 step/run_meta，没有任何 A 客户端依赖。"""

    name = "report_usage"
    read_only = True

    def __init__(self, store: StoreLike | None = None) -> None:
        self._store = store

    def run(
        self,
        session_id: str,
        *,
        steps: Iterable[dict[str, Any]] | None = None,
        llm_calls: int | None = None,
        total_tokens: int | None = None,
    ) -> UsageReport:
        rows = list(steps) if steps is not None else self._read_steps(session_id)
        meta = self._read_meta(session_id)

        by_tool: dict[str, int] = {}
        for row in rows:
            tool = str(row.get("tool") or "unknown")
            by_tool[tool] = by_tool.get(tool, 0) + _int(row.get("tokens"))

        step_tokens = sum(by_tool.values())
        resolved_tokens = (
            _int(total_tokens)
            if total_tokens is not None
            else _int(meta.get("total_tokens"), step_tokens)
        )
        if llm_calls is not None:
            resolved_calls = _int(llm_calls)
        elif "llm_calls" in meta:
            resolved_calls = _int(meta.get("llm_calls"))
        else:
            resolved_calls = sum(
                1
                for row in rows
                if row.get("tool") == "answer_question" and row.get("status") == "succeeded"
            )
        return UsageReport(
            session_id=session_id,
            steps=len(rows),
            llm_calls=resolved_calls,
            total_tokens=resolved_tokens,
            by_tool=by_tool,
        )

    def _read_steps(self, session_id: str) -> list[dict[str, Any]]:
        return list(self._store.list_steps(session_id)) if self._store is not None else []

    def _read_meta(self, session_id: str) -> dict[str, str]:
        return dict(self._store.list_meta(session_id)) if self._store is not None else {}
