"""``get_material`` 工具：读 A 的 task + result，只交结构化字段。"""

from __future__ import annotations

from typing import Any

from app.tools.normalize import normalize_material


class GetMaterialTool:
    """A internal tasks/result 的唯一读取入口（MCP 与编排共用）。"""

    name = "get_material"
    read_only = True

    def __init__(self, client: Any) -> None:
        self._client = client

    def run(
        self,
        task_id: str | int,
        user_id: str | int,
        *,
        snippet_limit: int | None = None,
    ) -> dict[str, Any]:
        """D-406：``snippet_limit`` 透传给 A（窗口模式一次取更多段）；缺省用客户端默认。"""
        if snippet_limit is None:
            material = self._client.get_material(task_id, user_id)
        else:
            material = self._client.get_material(
                task_id, user_id, snippet_limit=snippet_limit
            )
        return normalize_material(material)
