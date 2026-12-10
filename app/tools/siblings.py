"""``list_siblings`` 工具：同标签最近 N 条，只带未完成 todos。"""

from __future__ import annotations

from typing import Any

from app.tools.normalize import MAX_SIBLINGS, normalize_siblings


class ListSiblingsTool:
    """A internal siblings 的唯一读取入口；A 侧已按同标签排序，这里只做上限与裁剪。"""

    name = "list_siblings"
    read_only = True

    def __init__(self, client: Any) -> None:
        self._client = client

    def run(
        self,
        task_id: str | int,
        user_id: str | int,
        limit: int = MAX_SIBLINGS,
        *,
        scene: str | None = None,
    ) -> list[dict[str, Any]]:
        cap = max(1, min(MAX_SIBLINGS, int(limit)))
        raw = self._client.list_siblings(task_id, user_id, limit=cap)
        siblings = normalize_siblings(raw, cap)
        if scene is not None:
            # A 侧契约已是同标签；这里再挡一次跨 scene 的脏数据（scene 缺失时不误杀）
            siblings = [item for item in siblings if item["scene"] in (None, scene)]
        return siblings