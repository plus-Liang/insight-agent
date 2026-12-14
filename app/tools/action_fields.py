"""P1b：Agent 行动项的**可验证字段**（evidence/time_position/owner_status/priority/
dependency/risk/confirmation）。

设计口径（与任务卡一致，宁缺毋滥）：

- ``evidence``：只能从**选中材料**的 ``summary`` / ``keypoints`` / ``snippets`` 里
  取一段原文短句；匹配不到就 ``null``，绝不拼接、改写或让模型自己编证据。
- ``time_position``：只从来源片段取位置——有 ``start`` 用 ``mm:ss``，否则有
  ``line`` 用「第 N 行」；两者都没有就是 ``null``（不把行号当时刻）。
- ``owner_status``：``who`` 为空 → ``unconfirmed``；``who`` 在材料里点过名 →
  ``explicit``；有 ``who`` 但材料里找不到 → ``ai_suggested``（模型建议，需人工确认）。
- ``priority``：只有来源原文明确出现「紧急/加急」「重要/优先」「低优先/不着急」
  才给；映射 紧急→high、重要/优先→medium、低优先→low，否则 ``null``。
- ``dependency`` / ``risk``：只从**已匹配到的来源**里摘原文片段；没有关键词就
  ``null``，不做因果/风险推测。否定语境（「未说明依赖」）不算依赖。
- ``confirmation``：Agent 行动项**恒为 pending**；本模块不产生 confirmed，
  也不改任何 ``status`` 或写回。

本模块不读全文、不联网、不写库；输入是 B 已经白名单化后的材料/待办。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

MAX_EVIDENCE_CHARS = 120
MAX_TIME_POSITION_CHARS = 40
MAX_DEPENDENCY_CHARS = 120
MAX_RISK_CHARS = 120

OWNER_STATUSES = ("explicit", "unconfirmed", "ai_suggested")
PRIORITIES = ("high", "medium", "low")
CONFIRMATION_PENDING = "pending"

_NON_PERSON_OWNERS = {
    "周会", "会议", "团队", "项目", "大家", "所有人", "我们", "客户",
    "产品组", "研发", "运营", "设计", "测试", "部门", "公司",
}


def _likely_person(who: str) -> bool:
    """负责人必须像人名/明确角色，不能把「周会/团队/项目」当人。"""
    text = (who or "").strip()
    if not text or text in _NON_PERSON_OWNERS:
        return False
    if any(token in text for token in ("组", "部", "团队", "项目", "会议")):
        return False
    return True

_CLAUSE_SPLIT = re.compile(r"[；;。！!？?\n，,]+")
_TRIM = " \t\r\n，,、；;。.!！?？"
_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)

# 证据匹配阈值：action 归一后与候选短句的 LCS 占比 + 2-gram Jaccard 加权。
# 0.50 能命中「把方案发到群里」↔「张三明天下午三点前发方案到群」，又不会把
# 仅共享「预算」两字的无关长句当成同一件事。
_MATCH_THRESHOLD = 0.50

_PRIORITY_RULES = (
    (("低优先", "不着急", "不紧急", "最低优先"), "low"),
    (("紧急", "加急", "十万火急"), "high"),
    (("重要", "优先"), "medium"),
)

_DEPENDENCY_KEYWORDS = ("依赖", "前提是", "前提条件", "需要先", "需先", "先完成", "先确认")
_RISK_KEYWORDS = (
    "风险", "隐患", "阻塞", "未点名", "未定", "未给出", "待确认",
    "可能来不及", "来不及", "注意",
)
_NEGATIONS = ("未", "没有", "无", "不")
_RISK_NEGATIONS = ("没有风险", "无风险", "不存在风险", "未发现风险", "没有风险描述", "未提及风险")


def _text(value: Any, limit: int | None = None) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    return text[:limit] if limit else text


def _normalized(value: str) -> str:
    return _PUNCT.sub("", unicodedata.normalize("NFKC", value)).lower()


def _clauses(value: str) -> list[str]:
    return [part.strip(_TRIM) for part in _CLAUSE_SPLIT.split(value) if part.strip(_TRIM)]


def _lcs_length(left: str, right: str) -> int:
    """最长公共子串长度（action 很短，动态规划足够）。"""
    if not left or not right:
        return 0
    previous = [0] * (len(right) + 1)
    best = 0
    for char in left:
        current = [0] * (len(right) + 1)
        for index, other in enumerate(right, start=1):
            if char == other:
                current[index] = previous[index - 1] + 1
                if current[index] > best:
                    best = current[index]
        previous = current
    return best


def _bigrams(value: str) -> set[str]:
    if len(value) < 2:
        return {value} if value else set()
    return {value[index : index + 2] for index in range(len(value) - 1)}


def _score(action_norm: str, clause_norm: str) -> float:
    if not action_norm or not clause_norm:
        return 0.0
    if action_norm in clause_norm:
        return 1.0 + min(0.5, len(action_norm) / max(len(clause_norm), 1))
    if len(action_norm) < 3:
        return 0.0
    lcs_ratio = _lcs_length(action_norm, clause_norm) / len(action_norm)
    left, right = _bigrams(action_norm), _bigrams(clause_norm)
    union = left | right
    jaccard = len(left & right) / len(union) if union else 0.0
    return 0.65 * lcs_ratio + 0.35 * jaccard


def _clip_evidence(clause: str, action: str) -> str:
    """短句过长时截到上限；尽量保留 action 所在位置。"""
    if len(clause) <= MAX_EVIDENCE_CHARS:
        return clause
    index = clause.find(action)
    if index < 0:
        return clause[:MAX_EVIDENCE_CHARS]
    start = max(0, index - (MAX_EVIDENCE_CHARS - len(action)) // 2)
    start = min(start, max(0, len(clause) - MAX_EVIDENCE_CHARS))
    return clause[start : start + MAX_EVIDENCE_CHARS]


def _seconds_text(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    total = int(round(float(value)))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _time_position(candidate: dict[str, Any]) -> str | None:
    position = _seconds_text(candidate.get("start"))
    if position is not None:
        return position[:MAX_TIME_POSITION_CHARS]
    line = candidate.get("line")
    if isinstance(line, bool):
        return None
    if isinstance(line, str) and line.strip().isdigit():
        line = int(line.strip())
    if isinstance(line, int) and line > 0:
        return f"第 {line} 行"[:MAX_TIME_POSITION_CHARS]
    return None


def _priority(value: str | None) -> str | None:
    if not value:
        return None
    for keywords, label in _PRIORITY_RULES:
        if any(keyword in value for keyword in keywords):
            return label
    return None


def _keyword_clause(value: str | None, keywords: tuple[str, ...], *, negatable: bool) -> str | None:
    if not value:
        return None
    for clause in _clauses(value):
        if not any(keyword in clause for keyword in keywords):
            continue
        if negatable and any(negation in clause for negation in _NEGATIONS):
            continue
        return clause
    return None


def _risk_clause(value: str | None) -> str | None:
    """风险只认肯定句；「没有风险/未发现风险」这类否定不算风险。"""
    if not value:
        return None
    for clause in _clauses(value):
        if not any(keyword in clause for keyword in _RISK_KEYWORDS):
            continue
        if any(negation in clause for negation in _RISK_NEGATIONS):
            continue
        return clause
    return None


def _material_result(material: dict[str, Any]) -> dict[str, Any]:
    result = material.get("result")
    return result if isinstance(result, dict) else material


def _material_task_id(material: dict[str, Any]) -> str | None:
    task = material.get("task")
    task = task if isinstance(task, dict) else {}
    for value in (task.get("task_id", task.get("id")), material.get("task_id", material.get("id"))):
        if isinstance(value, bool):
            continue
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return None


def _owner_values(todo: Any) -> list[str]:
    if not isinstance(todo, dict):
        return []
    values: list[str] = []
    for key in ("who", "owner"):
        text = _text(todo.get(key))
        if text is not None:
            values.append(text)
    action = _text(todo.get("action"))
    if action is not None:
        values.append(action)
    return values


class ActionFieldContext:
    """一次产物内复用的来源索引：候选短句 + 用于 owner_status 的原文词面。"""

    def __init__(
        self,
        materials: list[dict[str, Any]] | None,
        siblings: list[dict[str, Any]] | None = None,
    ) -> None:
        self._by_task: dict[str, list[dict[str, Any]]] = {}
        self._all: list[dict[str, Any]] = []
        self._owner_texts: list[str] = []
        for material in materials or []:
            if isinstance(material, dict):
                self._add_material(material)
        for sibling in siblings or []:
            if isinstance(sibling, dict):
                self._add_sibling(sibling)
        self._owner_norm = _normalized(" ".join(self._owner_texts))

    # ---------------- 来源索引 ----------------

    def _add_candidate(
        self,
        task_id: str | None,
        kind: str,
        text: str | None,
        *,
        line: Any = None,
        start: Any = None,
        title: str | None = None,
    ) -> None:
        value = _text(text)
        if value is None:
            return
        candidate = {
            "task_id": task_id,
            "kind": kind,
            "text": value,
            "line": line,
            "start": start,
            "title": _text(title),
        }
        self._all.append(candidate)
        if task_id is not None:
            self._by_task.setdefault(task_id, []).append(candidate)
        self._owner_texts.append(value)

    def _add_material(self, material: dict[str, Any]) -> None:
        task_id = _material_task_id(material)
        result = _material_result(material)
        summary = _text(result.get("summary"))
        self._add_candidate(task_id, "summary", summary)
        keypoints = result.get("keypoints")
        if isinstance(keypoints, list):
            for keypoint in keypoints:
                if not isinstance(keypoint, dict):
                    continue
                self._add_candidate(
                    task_id,
                    "keypoint",
                    _text(keypoint.get("detail")) or _text(keypoint.get("title")),
                    title=_text(keypoint.get("title")),
                )
        snippets = result.get("snippets")
        if isinstance(snippets, list):
            for snippet in snippets:
                if isinstance(snippet, dict):
                    self._add_candidate(
                        task_id,
                        "snippet",
                        _text(snippet.get("text")),
                        line=snippet.get("line"),
                        start=snippet.get("start"),
                    )
                elif isinstance(snippet, str):
                    self._add_candidate(task_id, "snippet", snippet)
        todos = result.get("todos")
        if isinstance(todos, list):
            for todo in todos:
                self._owner_texts.extend(_owner_values(todo))

    def _add_sibling(self, sibling: dict[str, Any]) -> None:
        task_id = _text(sibling.get("task_id", sibling.get("id")))
        if task_id is None:
            return
        self._add_candidate(task_id, "summary", _text(sibling.get("summary")))
        todos = sibling.get("todos")
        if isinstance(todos, list):
            for todo in todos:
                self._owner_texts.extend(_owner_values(todo))

    # ---------------- 字段计算 ----------------

    def _candidates_for(self, source_task_id: str | None) -> list[dict[str, Any]]:
        if source_task_id is not None and source_task_id in self._by_task:
            return self._by_task[source_task_id]
        return self._all

    def _match(
        self, action: str | None, candidates: list[dict[str, Any]]
    ) -> tuple[str | None, str | None, str | None, dict[str, Any] | None]:
        """返回 (evidence, time_position, 字段扫描文本, 命中的候选)。"""
        action_text = _text(action)
        if action_text is None:
            return None, None, None, None
        action_norm = _normalized(action_text)
        if not action_norm:
            return None, None, None, None

        best_score = 0.0
        best_clause: str | None = None
        best_candidate: dict[str, Any] | None = None
        for candidate in candidates:
            text = candidate.get("text")
            if not isinstance(text, str):
                continue
            for clause in _clauses(text):
                score = _score(action_norm, _normalized(clause))
                if score > best_score:
                    best_score, best_clause, best_candidate = score, clause, candidate
        if best_candidate is None or best_score < _MATCH_THRESHOLD:
            return None, None, None, None

        evidence = _clip_evidence(best_clause or "", action_text)
        position = _time_position(best_candidate)
        # priority/dependency/risk 只在“已命中的来源”里找：summary 只看命中短句，
        # keypoint/snippet 可以看整段（同一要点内的风险/依赖仍属原文，不跨材料）。
        scan_text = best_clause if best_candidate.get("kind") == "summary" else best_candidate.get("text")
        return evidence, position, scan_text, best_candidate

    def fields_for(self, item: dict[str, Any]) -> dict[str, Any]:
        what = _text(item.get("what"))
        who = _text(item.get("who"))
        source = _text(item.get("source_task_id"))
        if source is None:
            source = next((key for key in self._by_task if key), None)
        evidence, position, scan_text, _candidate = self._match(what, self._candidates_for(source))
        if evidence is None:
            # 来源归属可能指向 related（旧逻辑会把复述项归到上一份材料），而当前材料
            # 的 keypoint 仍是同一件事的原文证据：优先保来源，其次退回全部选中材料，
            # 只取阈值内的原文短句，不跨到未选中的材料。
            evidence, position, scan_text, _candidate = self._match(what, self._all)

        if who is None:
            owner_status = "unconfirmed"
        elif _likely_person(who) and _normalized(who) and _normalized(who) in self._owner_norm:
            owner_status = "explicit"
        else:
            owner_status = "ai_suggested"

        return {
            "evidence": evidence[:MAX_EVIDENCE_CHARS] if evidence else None,
            "time_position": position[:MAX_TIME_POSITION_CHARS] if position else None,
            "owner_status": owner_status,
            "priority": _priority(scan_text),
            "dependency": (_keyword_clause(scan_text, _DEPENDENCY_KEYWORDS, negatable=True) or "")[
                :MAX_DEPENDENCY_CHARS
            ]
            or None,
            "risk": (_risk_clause(scan_text) or "")[:MAX_RISK_CHARS] or None,
            "confirmation": CONFIRMATION_PENDING,
        }


def enrich_action_items(
    items: Any,
    materials: list[dict[str, Any]] | None,
    siblings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """就地补齐每条 action_item 的字段并返回同一列表（输入非列表时返回空列表）。"""
    if not isinstance(items, list):
        return []
    context = ActionFieldContext(materials, siblings)
    result: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item.update(context.fields_for(item))
        result.append(item)
    return result


__all__ = [
    "ActionFieldContext",
    "CONFIRMATION_PENDING",
    "MAX_DEPENDENCY_CHARS",
    "MAX_EVIDENCE_CHARS",
    "MAX_RISK_CHARS",
    "MAX_TIME_POSITION_CHARS",
    "OWNER_STATUSES",
    "PRIORITIES",
    "enrich_action_items",
]