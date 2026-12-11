"""P6-C3b 成本口径：A ``usage_record(source='agent')`` 只读查询 / ``EVAL_COST_JSON``。

- 阈值判定使用 A 的 ``usage_record(source='agent')`` 金额；
  ``EVAL_DB_CONTAINER`` 指向 A 的 postgres 容器，通过
  ``docker exec <container> psql -U <user> -d <db> -t -A -c "SELECT ..."`` **只读**查询。
- 每条样本在 B 会话结束后、judge 调用前立刻取一次快照（``since`` = B 启动前 UTC），
  因此不把 judge 的 agent 行算进 B 成本；judge 成本按 token 单独估算（报告分列）。
- 无 DB / 被沙箱拒绝时支持 ``EVAL_COST_JSON`` 预查询（``{task_id: amount}``，缺项记 0，
  与 DB 未命中一致）；报告标 ``usage_record(precomputed)``。
- 不写 A 数据库、不改任何表；SQL 只含整数 task_id 与 ISO-8601 字面量。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_DB_CONTAINER = "mn-p6c3-postgres-1"
DEFAULT_DB_USER = "mn"
DEFAULT_DB_NAME = "meetingnotes"
_SINCE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


class CostQueryError(RuntimeError):
    """usage_record 只读查询失败（消息不含连接串/密码）。"""


def load_cost_json(path: str | Path) -> dict[int, float]:
    """读取 ``EVAL_COST_JSON``：``{task_id: amount_cny}``。"""
    target = Path(path)
    if not target.is_file():
        raise CostQueryError(f"EVAL_COST_JSON 文件不存在: {target}")
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise CostQueryError(f"EVAL_COST_JSON 读取/解析失败：{type(exc).__name__}") from None
    if not isinstance(raw, dict):
        raise CostQueryError("EVAL_COST_JSON 根必须是 {task_id: amount} 对象")
    per_task: dict[int, float] = {}
    for key, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CostQueryError(f"EVAL_COST_JSON 金额必须是数字（task_id={key!r}）")
        try:
            task_id = int(str(key).strip())
        except ValueError:
            raise CostQueryError(f"EVAL_COST_JSON 键必须是整数 task_id（得到 {key!r}）") from None
        if task_id <= 0:
            raise CostQueryError(f"EVAL_COST_JSON task_id 必须 > 0（得到 {task_id}）")
        per_task[task_id] = max(0.0, float(value))
    return per_task


def query_agent_usage(
    *,
    container: str,
    task_id: int,
    since: str | None = None,
    db_user: str = DEFAULT_DB_USER,
    db_name: str = DEFAULT_DB_NAME,
    timeout_s: float = 30.0,
) -> tuple[float, int]:
    """只读查询单个任务在 ``since`` 之后的 agent 金额；返回 ``(amount_cny, row_count)``。"""
    if not container.strip():
        raise CostQueryError("EVAL_DB_CONTAINER 未配置")
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
        raise CostQueryError(f"task_id 非法：{task_id!r}")
    sql = (
        "SELECT COALESCE(SUM(amount_cny), 0)::text, COUNT(*) FROM usage_record "
        f"WHERE source = 'agent' AND task_id = {task_id}"
    )
    if since:
        # 只接受 ISO-8601 形状，避免把任意字符串拼进 SQL。
        if not _SINCE_PATTERN.fullmatch(since):
            raise CostQueryError(f"since 必须是 UTC ISO-8601（得到 {since!r}）")
        sql += f" AND created_at >= '{since}'"
    sql += ";"
    cmd = [
        "docker",
        "exec",
        container.strip(),
        "psql",
        "-U",
        db_user,
        "-d",
        db_name,
        "-t",
        "-A",
        "-F",
        ",",
        "-c",
        sql,
    ]
    completed = _run_psql(cmd, timeout_s)
    line = next((item.strip() for item in completed.splitlines() if item.strip()), "")
    if not line:
        return 0.0, 0
    parts = line.split(",")
    try:
        amount = float(parts[0])
        count = int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        raise CostQueryError(f"psql 返回无法解析：{line[:120]}") from None
    return max(0.0, amount), max(0, count)


def _run_psql(cmd: list[str], timeout_s: float) -> str:
    import subprocess

    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise CostQueryError(f"docker exec psql 失败：{type(exc).__name__}") from None
    if completed.returncode != 0:
        tail = (completed.stderr or "").strip().splitlines()[-1:] or [""]
        raise CostQueryError(f"psql 退出码 {completed.returncode}：{tail[0][:200]}")
    return completed.stdout or ""


@dataclass
class CostSource:
    """逐样本取 B 成本；失败后熔断避免 50 次重复报错。"""

    precomputed: dict[int, float] | None = None
    container: str = DEFAULT_DB_CONTAINER
    db_user: str = DEFAULT_DB_USER
    db_name: str = DEFAULT_DB_NAME
    error: str = ""

    def __post_init__(self) -> None:
        self._disabled = False
        self._rows = 0
        self._precomputed_missing = 0

    @property
    def mode(self) -> str:
        return "usage_record(precomputed)" if self.precomputed is not None else "usage_record"

    def fetch(self, task_id: int, *, since: str | None) -> float | None:
        if self.precomputed is not None:
            if task_id in self.precomputed:
                return float(self.precomputed[task_id])
            self._precomputed_missing += 1
            return 0.0
        if self._disabled:
            return None
        try:
            amount, rows = query_agent_usage(
                container=self.container,
                task_id=task_id,
                since=since,
                db_user=self.db_user,
                db_name=self.db_name,
            )
        except CostQueryError as exc:
            self.error = str(exc)
            self._disabled = True
            return None
        self._rows += rows
        return amount

    @property
    def rows(self) -> int:
        return self._rows

    @property
    def precomputed_missing(self) -> int:
        return self._precomputed_missing

    def note(self) -> str:
        parts = [self.mode]
        if self.precomputed_missing:
            parts.append(f"预查询缺 {self.precomputed_missing} 个 task_id（按 0 元）")
        if self.error:
            parts.append(f"查询失败：{self.error}")
        return "；".join(parts)


def parse_cost_env(value: Any) -> dict[int, float] | None:
    """``EVAL_COST_JSON`` 为空返回 None（走 DB）。"""
    text = str(value or "").strip()
    return None if not text else load_cost_json(text)