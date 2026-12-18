"""P6：action_items 的确定性复用（不再让 LLM 改写/压缩 A 已清洗的 todos）。

背景：A 已经把 ``owner`` 回补、``action`` 清洗到 ``who/when/action``；B 再让 LLM
「摘要/合并」todos 只会引入改写、丢失与跨材料 carry-over 不可控。因此当**当前材料**
有可用未完成 todo 时，本模块直接按原顺序把它们转成 action_item：

- ``what`` 原样取 todo.action（不重写、不摘要）；
- ``who/when`` 原样取 todo.who/when（缺失即 null，绝不猜）；
- 当前材料的项默认 ``source_task_id = str(当前 task_id)``、``source_turn = null``、
  ``confidence = 1.0``（确定性复用的置信度不来自模型）；
- **来源归属**：当前 todo 若与 related（siblings）的某条未完成 todo 是同一件事
  （归一化 action 相同，或中文 2-gram Jaccard ≥ ``RELATED_ACTION_MIN_JACCARD``，
  且 who 一致），说明它是上一份材料遗留、当前材料又复述了一遍：``source_task_id``
  改指向那条 related todo 的 task_id，``source_turn`` 有就沿用，并标记
  ``carried_over=True``；what/who/when 一律保留当前材料的值，当前 todo 本身不删除。
  一条 related todo 最多归属一次；``who`` 一侧为空另一侧非空视为不一致（不猜）。
- 跨材料 ``siblings`` 最多追加 **1 条**未被归属过的未完成项：对所有 siblings 的
  未完成 todo 计算与「当前 summary + keypoints + 当前 todos 的 action」的相关性
  （中文 2-gram Jaccard + 共享实体词加权，summary/keypoints 的实体出现权重更高；
  再乘一个由 sibling 摘要与当前材料相关度归一化得到的先验 [1, 2]），取最高一条。
  与当前 todos 的 action 重复的候选、空 action、已归属/已选候选一律跳过；最高分
  为 0（没有任何共享词）时不追加，避免把无关 related 塞进产物。总数硬上限 5，
  追加前先预留 1 个槽位；
- 去重键 ``(action, who, source_task_id)``，同键只留一条；已被归属的 related todo
  不会再作为追加项重复出现。

``carried_over`` 是归属/追加项的跨材料标记（追加的那条 related 同样标记）：本模块
内的可观测字段，``app.schema`` 按白名单重建 action_item，落库前会忽略它（不改变
产物契约）。

当前材料没有可用未完成 todo 时返回 ``None``，由调用方保留 LLM 的 action_items
（兜底；LLM 仍负责 summary/notes）。已完成 todo（``done is True``）不产出行动项。
本模块不读 transcript、不新增外部依赖。
"""

from __future__ import annotations

import re
from typing import Any

from app.tools.action_fields import enrich_action_items
from app.tools.normalize import FIELD_CHARS, structured_result

MAX_ACTION_ITEMS = 5

# 来源归属阈值：归一化（去空白/标点、大小写）后 action 完全相同，或中文 2-gram
# Jaccard 达到该值，且 who 一致，才把当前 todo 归到 related 的 task_id。
RELATED_ACTION_MIN_JACCARD = 0.6

# 追加条选择：共享实体词最短 2 字（中文 2-gram 起）。summary/keypoints 是材料里
# 更稳定的结构化事实，实体出现按 2 计权；当前 todos 的原文噪声更大，按 1 计权。
ENTITY_MIN_CHARS = 2
# 实体词最长按 24 字扫描：中文实体/短语极少超过该长度，同时避免 500 字长 action
# 在多个参照片段上做 O(n²) 子串匹配拖慢确定性复用。
MAX_ENTITY_CHARS = 24
SUMMARY_ENTITY_WEIGHT = 2
TODO_ENTITY_WEIGHT = 1

_PUNCTUATION = re.compile(r"[\s\W_]+", re.UNICODE)


def _text(value: Any, limit: int = FIELD_CHARS) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:limit] if text else None


def _id_text(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value).strip()
    return None


def _material_result(material: dict[str, Any]) -> dict[str, Any]:
    """兼容嵌套材料 ``{task, result}`` 与扁平材料（顶层直接带 todos）。"""
    result = material.get("result")
    if isinstance(result, dict):
        return result
    return material


def _current_task_id(material: dict[str, Any]) -> str | None:
    task = material.get("task")
    if isinstance(task, dict):
        task_id = _id_text(task.get("task_id", task.get("id")))
        if task_id is not None:
            return task_id
    return _id_text(material.get("task_id", material.get("id")))


def _normalized_action(action: str) -> str:
    """去空白/标点的 action；只用于相似度比较，不改输出文本。"""
    return _PUNCTUATION.sub("", action).lower()


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[index : index + 2] for index in range(len(text) - 1)}


def _action_similarity(left: str, right: str) -> float:
    """归一化完全相同 → 1.0；否则中文 2-gram Jaccard（0..1）。"""
    left_norm = _normalized_action(left)
    right_norm = _normalized_action(right)
    if not left_norm or not right_norm:
        return 0.0
    if left_norm == right_norm:
        return 1.0
    left_grams, right_grams = _bigrams(left_norm), _bigrams(right_norm)
    union = left_grams | right_grams
    if not union:
        return 0.0
    return len(left_grams & right_grams) / len(union)


def _bigram_jaccard(left_norm: str, right_norm: str) -> float:
    """两段已归一化文本的中文 2-gram Jaccard（0..1）。"""
    if not left_norm or not right_norm:
        return 0.0
    left_grams, right_grams = _bigrams(left_norm), _bigrams(right_norm)
    union = left_grams | right_grams
    if not union:
        return 0.0
    return len(left_grams & right_grams) / len(union)


def _material_reference(
    material: dict[str, Any],
    current: list[dict[str, Any]],
) -> tuple[str, list[tuple[str, int]]]:
    """追加条的相关性参照：当前 summary + keypoints + 当前 todos 的 action。

    返回 ``(拼接后的归一化文本, [(归一化片段, 实体计权)])``；summary/keypoints 权重
    高于当前 todos，缺失 summary 时 keypoints/todos 仍可兜底。
    """
    normalized = structured_result(_material_result(material))
    parts: list[tuple[str, int]] = []
    summary = _text(normalized.get("summary"))
    if summary is not None:
        parts.append((_normalized_action(summary), SUMMARY_ENTITY_WEIGHT))
    keypoints = normalized.get("keypoints")
    if isinstance(keypoints, list):
        for keypoint in keypoints:
            if not isinstance(keypoint, dict):
                continue
            for value in (keypoint.get("title"), keypoint.get("detail")):
                text = _text(value)
                if text is not None:
                    parts.append((_normalized_action(text), SUMMARY_ENTITY_WEIGHT))
    for todo in current:
        parts.append((_normalized_action(todo["action"]), TODO_ENTITY_WEIGHT))
    parts = [(text, weight) for text, weight in parts if text]
    reference = "".join(text for text, _weight in parts)
    return reference, parts


def _shared_entity_terms(candidate: str, parts: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """candidate 与参照片段的最长公共实体词（≥2 字，互不覆盖）及其加权出现次数。

    按长度从长到短贪心：长词优先，避免「模板审核」被拆成「模板」「审核」两个
    泛词；已覆盖的字符不再复用。只统计真正出现在某个片段里的词，不跨字段拼接。
    """
    covered = [False] * len(candidate)
    terms: list[tuple[str, int]] = []
    upper = min(len(candidate), MAX_ENTITY_CHARS)
    for length in range(upper, ENTITY_MIN_CHARS - 1, -1):
        for start in range(0, len(candidate) - length + 1):
            if any(covered[start : start + length]):
                continue
            piece = candidate[start : start + length]
            occurrences = sum(text.count(piece) * weight for text, weight in parts)
            if not occurrences:
                continue
            terms.append((piece, occurrences))
            for offset in range(start, start + length):
                covered[offset] = True
    return terms


def _related_relevance(action: str, reference: str, parts: list[tuple[str, int]]) -> float:
    """related todo 与当前材料的相关性 = 2-gram Jaccard + 共享实体词加权。"""
    candidate = _normalized_action(action)
    if not candidate:
        return 0.0
    jaccard = _bigram_jaccard(candidate, reference)
    entity_score = (
        sum(len(term) ** 2 * weight for term, weight in _shared_entity_terms(candidate, parts))
        / len(candidate)
    )
    return jaccard + entity_score


def _sibling_relevance(summary: str | None, reference: str) -> float:
    """sibling 摘要与当前材料的相关度（只用于归一化先验，不改变追加文本）。"""
    normalized = _normalized_action(summary) if summary is not None else ""
    return _bigram_jaccard(normalized, reference)


def _who_compatible(current_who: str | None, related_who: str | None) -> bool:
    """who 一致才算同一件事；一侧为空另一侧非空时不猜、不归属。"""
    if current_who is None or related_who is None:
        return current_who is None and related_who is None
    return current_who == related_who


def _current_todos(material: dict[str, Any], task_id: str) -> list[dict[str, Any]]:
    """当前材料的未完成 todo（按原顺序）；归一化按 B 的 who/when 口径。"""
    normalized = structured_result(_material_result(material))
    todos = normalized.get("todos")
    if not isinstance(todos, list):
        return []
    picked: list[dict[str, Any]] = []
    for todo in todos:
        if not isinstance(todo, dict) or todo.get("done") is True:
            continue
        action = _text(todo.get("action"))
        if action is None:
            continue
        picked.append(
            {
                "action": action,
                "who": _text(todo.get("who")),
                "when": _text(todo.get("when")),
                "source_task_id": task_id,
                "source_turn": None,
            }
        )
    return picked


def _related_candidates(
    siblings: list[dict[str, Any]] | None,
    task_id: str,
) -> list[dict[str, Any]]:
    """siblings 里所有可归属/可追加的未完成 todo（按 sibling、todo 原顺序）。"""
    candidates: list[dict[str, Any]] = []
    for sibling in siblings or []:
        if not isinstance(sibling, dict):
            continue
        sibling_id = _id_text(sibling.get("task_id", sibling.get("id")))
        if sibling_id is None or sibling_id == task_id:
            continue
        todos = sibling.get("todos")
        if not isinstance(todos, list):
            continue
        for todo in todos:
            if not isinstance(todo, dict) or todo.get("done") is True:
                continue
            action = _text(todo.get("action"))
            if action is None:
                continue
            source_id = _id_text(todo.get("source_task_id")) or sibling_id
            if source_id == task_id:
                continue
            source_turn = todo.get("source_turn")
            if isinstance(source_turn, bool) or not isinstance(source_turn, (int, str)):
                source_turn = None
            candidates.append(
                {
                    "action": action,
                    "who": _text(todo.get("who")),
                    "when": _text(todo.get("when")),
                    "source_task_id": source_id,
                    "source_turn": source_turn,
                    "sibling_summary": _text(sibling.get("summary")),
                    "used": False,
                }
            )
    return candidates


def _attribute_related(
    current: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> None:
    """把「当前材料复述的旧行动」归到 related 的 task_id（就地改 source，不删项）。"""
    for todo in current:
        best_index: int | None = None
        best_score = 0.0
        for index, candidate in enumerate(candidates):
            if candidate["used"]:
                continue
            if not _who_compatible(todo.get("who"), candidate.get("who")):
                continue
            score = _action_similarity(todo["action"], candidate["action"])
            if score < RELATED_ACTION_MIN_JACCARD:
                continue
            if score > best_score:  # 归一化相同（1.0）优先，其次相似度最高
                best_index, best_score = index, score
        if best_index is None:
            continue
        candidate = candidates[best_index]
        candidate["used"] = True
        todo["source_task_id"] = candidate["source_task_id"]
        todo["source_turn"] = candidate.get("source_turn")
        todo["carried_over"] = True


def _dedupe_key(todo: dict[str, Any]) -> tuple[str, str | None, str | None]:
    return (todo["action"], todo.get("who"), todo.get("source_task_id"))


def _related_todo(
    candidates: list[dict[str, Any]],
    selected: list[dict[str, Any]],
    current: list[dict[str, Any]],
    reference: str,
    parts: list[tuple[str, int]],
) -> dict[str, Any] | None:
    """跨材料最多追加 1 条：对全部 sibling 未完成 todo 按相关性取最高。

    - 跳过已归属/已选/空 action/与**当前全部 todos** action 重复的候选；
    - 相关性 = 中文 2-gram Jaccard + 共享实体词加权；再乘 sibling 先验
      ``1 + sibling 摘要相关度 / 最高相关度``（范围 [1, 2]），让同主题 sibling
      的 todo 优先，避免其它材料里偶然重词的长句抢占；
    - 最高分为 0（没有任何共享词）时不追加（无关 related 不选）；
    - 同分保留先出现者（sibling、todo 原顺序），保证确定性。
    """
    current_actions = {_normalized_action(todo["action"]) for todo in current}
    known = {_dedupe_key(todo) for todo in selected}
    known_normalized = {
        (_normalized_action(todo["action"]), todo.get("who"), todo.get("source_task_id"))
        for todo in selected
    }
    sibling_relevance = [
        _sibling_relevance(candidate.get("sibling_summary"), reference)
        for candidate in candidates
    ]
    max_relevance = max(sibling_relevance, default=0.0)

    best: dict[str, Any] | None = None
    best_score = 0.0
    for index, candidate in enumerate(candidates):
        if candidate["used"]:
            continue
        normalized = _normalized_action(candidate["action"])
        if not normalized or normalized in current_actions:
            continue
        if _dedupe_key(candidate) in known:
            continue
        normalized_key = (normalized, candidate.get("who"), candidate.get("source_task_id"))
        if normalized_key in known_normalized:
            continue
        score = _related_relevance(candidate["action"], reference, parts)
        if score <= 0:
            continue
        if max_relevance > 0:
            score *= 1.0 + sibling_relevance[index] / max_relevance
        if score > best_score:  # 严格大于 = 同分保留先出现者（确定性）
            best, best_score = candidate, score
    return best


def _to_action_item(todo: dict[str, Any], index: int) -> dict[str, Any]:
    item = {
        "id": f"act-{index}",
        "who": todo.get("who"),
        "what": todo["action"],
        "when": todo.get("when"),
        "source_turn": todo.get("source_turn"),
        "source_task_id": todo.get("source_task_id"),
        "confidence": 1.0,
    }
    if todo.get("carried_over") is True:
        item["carried_over"] = True
    return item


def build_deterministic_action_items(
    material: dict[str, Any],
    siblings: list[dict[str, Any]] | None = None,
    *,
    goal: str | None = None,
) -> list[dict[str, Any]] | None:
    """返回确定性 action_items；当前材料无可用未完成 todo 时返回 ``None``。

    上限 5 条：先给当前 todos 留 4 个槽（按原顺序截断）做来源归属，再按相关性
    追加 1 条 related；没有可追加项时当前 todos 最多取 5 条。

    ``goal``（D-393）：``weekly`` 才做跨材料承接（归属 + 追加 1 条）；
    ``action_items``（单材料整理待办）**只出本材料的 todos**——真实会议实测里
    carry-over 会把别的会的待办混进来（5 场混入 6 条）。``goal=None`` 时保留旧行为
    以兼容既有调用方与单测。
    """
    if not isinstance(material, dict):
        return None
    task_id = _current_task_id(material)
    if task_id is None:
        return None

    current = _current_todos(material, task_id)
    if not current:
        return None

    related_enabled = goal is None or goal == "weekly"
    candidates = _related_candidates(siblings, task_id) if related_enabled else []
    reference, parts = _material_reference(material, current)
    # 先按「可能追加 1 条 related」预留槽位，再实际判断是否有可追加项：
    # 这样 9 条当前 todos 时不会先塞满 5 条、把 related 挤掉。
    selected = current[: MAX_ACTION_ITEMS - 1]
    _attribute_related(selected, candidates)
    related = _related_todo(candidates, selected, current, reference, parts)
    if related is None:
        selected = current[:MAX_ACTION_ITEMS]
        _attribute_related(selected, candidates)
    else:
        related["carried_over"] = True
        selected = selected + [related]

    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None, str | None]] = set()
    for todo in selected:
        key = _dedupe_key(todo)
        if key in seen:
            continue
        seen.add(key)
        items.append(_to_action_item(todo, len(items) + 1))
    # P1b：从当前材料/related 摘要里补 evidence/time_position/owner_status 等可验证字段；
    # 匹配不到就是 null，不编造，也不改变 what/who/when/来源。
    return enrich_action_items(items, [material], siblings if related_enabled else None)
