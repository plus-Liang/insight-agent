"""P6-C2 ``search_related``：同场景材料 BM25 检索 → top N related。

数据流：``get_material`` 的规范化材料（summary/keypoints/todos/snippets）拼成查询；
``MaterialsClient.get_materials(scene, user_id)`` 拉同场景材料；``MaterialIndex`` 排序后
排除当前 task，复用 ``normalize_sibling`` 输出与 ``list_siblings`` 相同的形状
（task_id/scene/summary + 只含未完成 todo 的 who/when/source_task_id）。

边界：
- 查询只读白名单字段，**不读 transcript**；日志只记条数，不写正文；
- 只保留同 scene（A 侧已过滤，这里再挡一次脏数据）；同 task 去重；
- 返回空列表表示“没有可用 related”，由编排回退 ``list_siblings``。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.log import get_logger
from app.retrieval.index import MaterialIndex
from app.tools.normalize import MAX_SIBLINGS, normalize_sibling

# A 材料接口单次最多返回 100 条；P6-C2 固定取 30 条候选再本地 BM25 重排。
MATERIALS_FETCH_LIMIT = 30


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _id_text(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, (str, int)):
        return str(value).strip()
    return ""


def _query_text(material: Mapping[str, Any]) -> str:
    """当前材料的可检索文本；字段白名单与索引侧一致，永不读 transcript。"""
    result = _mapping(material.get("result"))
    parts: list[str] = [_text(result.get("summary"))]

    keypoints = result.get("keypoints")
    if isinstance(keypoints, (list, tuple)):
        for item in keypoints:
            if isinstance(item, Mapping):
                parts.append(_text(item.get("title")))
                parts.append(_text(item.get("detail")))
            else:
                parts.append(_text(item))

    todos = result.get("todos")
    if isinstance(todos, (list, tuple)):
        for item in todos:
            if not isinstance(item, Mapping):
                continue
            parts.append(_text(item.get("action")))
            # get_material 已把 A 的 owner/deadline 映射为 who/when；这里两者都兼容
            parts.append(_text(item.get("who")) or _text(item.get("owner")))
            parts.append(_text(item.get("when")) or _text(item.get("deadline")))

    snippets = result.get("snippets")
    if isinstance(snippets, (list, tuple)):
        for item in snippets:
            if isinstance(item, Mapping):
                parts.append(_text(item.get("text")))
            else:
                parts.append(_text(item))

    return " ".join(part for part in parts if part)


class SearchRelatedTool:
    """同场景材料检索入口；A 材料客户端通过构造注入（测试可用 fake）。"""

    name = "search_related"
    read_only = True

    def __init__(self, client: Any) -> None:
        self._client = client
        self.log = get_logger("tools.retrieval")

    def run(
        self,
        material: Mapping[str, Any],
        user_id: str | int,
        scene: str | None,
        *,
        limit: int = MAX_SIBLINGS,
    ) -> list[dict[str, Any]]:
        """返回按 BM25 分数降序的 related（最多 ``limit`` 条，排除当前 task）。"""
        try:
            cap = max(1, min(MAX_SIBLINGS, int(limit)))
        except (TypeError, ValueError):
            cap = MAX_SIBLINGS
        scene_text = _text(scene)
        if not scene_text:
            return []

        material = material if isinstance(material, Mapping) else {}
        query = _query_text(material)
        if not query:
            return []

        task = _mapping(material.get("task"))
        task_id = task.get("task_id")
        if task_id is None:
            task_id = task.get("id")
        current_id = _id_text(task_id)

        raw = self._client.get_materials(scene_text, user_id=user_id, limit=MATERIALS_FETCH_LIMIT)
        if isinstance(raw, (list, tuple)):
            items = [item for item in raw if isinstance(item, Mapping)]
        else:
            items = []
        if not items:
            self.log.info(
                "related_search_done",
                extra={"candidates": 0, "hits": 0, "returned": 0},
            )
            return []

        by_task: dict[str, dict[str, Any]] = {}
        for item in items:
            normalized = normalize_sibling(item)
            if normalized is not None:
                by_task[str(normalized["task_id"])] = normalized

        hits = MaterialIndex().build(items).search(
            query, scene=scene_text, limit=MATERIALS_FETCH_LIMIT
        )
        related: list[dict[str, Any]] = []
        seen: set[str] = set()
        for hit in hits:
            key = str(hit.task_id)
            if key == current_id or key in seen:
                continue
            normalized = by_task.get(key)
            if normalized is None:
                continue
            # 防御跨 scene 脏数据；scene 缺失时不误杀（与 list_siblings 同口径）
            if normalized.get("scene") not in (None, scene_text):
                continue
            related.append(normalized)
            seen.add(key)
            if len(related) >= cap:
                break

        self.log.info(
            "related_search_done",
            extra={"candidates": len(items), "hits": len(hits), "returned": len(related)},
        )
        return related