"""P6-Agent 页的**响应契约层**：错误码/固定文案、响应白名单、派生口径。

与 ``session_service.py`` 分开的原因：契约（码/文案/字段）会被 A 代理、测试与页面共同引用，
放在一处便于评审逐条对照 ``方案-Agent页接真实数据.md`` §4/§5；服务层只关心状态与执行。

冻结要点：
- 错误体一律 ``{code,message}``（中文固定文案，不含上游正文/英文 reason）；
- 响应只回白名单字段（§4.1），``artifact`` 再按 ``summary/action_items/notes`` 重建，
  无 ``what``/无来源的 action_item 丢弃（零编造兜底）；
- ``source_task_ids`` 是**派生**字段（不新增存储）：``{task_id} ∪ action_items[].source_task_id``。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from app.orchestrator.result import meta_int
from app.orchestrator.store import Store

CODE_INVALID_PARAM = "INVALID_PARAM"
CODE_UNSUPPORTED_GOAL = "UNSUPPORTED_GOAL"

#: P0 多选笔记 → 自由提问：多材料会话的固定 goal（与 3 个单材料 goal 并列，单材料路径不变）。
GOAL_ASK = "ask"
#: 多选上限（A/B/页面三处同口径：超过即 400 INVALID_PARAM）。
MAX_MATERIALS = 5
#: 自由问题长度上限（字符；空白或超长 → 400）。
MAX_QUESTION_CHARS = 500
#: P1a 回答历史：一次最多列 20 条（A 的 limit 默认/上限同源）。
MAX_HISTORY_LIMIT = 20
#: 回答历史里的摘要上限（字符；超出截断，不截到半个字）。
HISTORY_SUMMARY_CHARS = 120
#: P1a 合并：一次恰好两条（少于/多于/同一条都 400）。
MERGE_SESSIONS = 2
#: 合并结果来源上限（两条回答的来源去重后仍可能多于单条会话的 12）。
MERGE_SOURCE_LIMIT = 24
#: 合并问题可选，长度口径与自由提问一致。
CODE_SESSION_NOT_SUCCEEDED = "SESSION_NOT_SUCCEEDED"
MESSAGE_SESSION_NOT_SUCCEEDED = "只能合并两条已完成的回答"
#: 会话行的 ``task_id`` 在多选模式下形如 ``"12,13|q<16hex>"``：
#: 前半是**规范化材料 id 列表**（升序、去重后校验），后半是问题指纹——幂等键必须包含问题，
#: 否则同一批材料问两个不同问题会错误复用同一个会话。
MATERIAL_KEY_SEPARATOR = "|q"
CODE_TOKEN_REQUIRED = "AGENT_TOKEN_REQUIRED"
CODE_FORBIDDEN = "AGENT_FORBIDDEN"
CODE_DISABLED = "AGENT_INTERNAL_DISABLED"
CODE_UNAVAILABLE = "AGENT_UNAVAILABLE"
CODE_BUSY = "AGENT_BUSY"
CODE_TASK_NOT_FOUND = "TASK_NOT_FOUND"
CODE_TASK_NOT_DONE = "TASK_NOT_DONE"
CODE_SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
CODE_SESSION_NOT_RETRYABLE = "SESSION_NOT_RETRYABLE"
CODE_QUOTA = "AGENT_QUOTA_EXCEEDED"
CODE_MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
CODE_BYOK_UNAVAILABLE = "BYOK_UNAVAILABLE"

MESSAGE_INVALID_PARAM = "请求参数不合法"
MESSAGE_UNSUPPORTED_GOAL = "暂时只支持三种：整理待办、本周回顾、复习计划"
MESSAGE_TOKEN_REQUIRED = "缺少 X-Agent-Token"
MESSAGE_FORBIDDEN = "X-Agent-Token 无效"
MESSAGE_DISABLED = "Agent 内网接口未启用（AGENT_INTERNAL_TOKEN 未配置）"
MESSAGE_UNAVAILABLE = "Agent 服务未就绪或暂时不可用"
MESSAGE_BUSY = "Agent 正在处理另一条请求，请约 5 秒后重试"
MESSAGE_TASK_NOT_FOUND = "材料不存在或无权访问"
MESSAGE_TASK_NOT_DONE = "这条材料还没处理完，完成后再让 Agent 分析"
MESSAGE_SESSION_NOT_FOUND = "会话不存在或无权访问"
MESSAGE_SESSION_NOT_RETRYABLE = "这次会话不需要重试"
MESSAGE_QUOTA = "本月 Agent 额度已用完（任务 + 对话合计 30 次），下月 1 日重置"
MESSAGE_MODEL_UNAVAILABLE = "当前部署没有可用的云端模型，暂时无法调用"
MESSAGE_BYOK_UNAVAILABLE = "你的模型 Key 不可用（未回退平台 Key），请检查 Key 后重试"

BUSY_RETRY_AFTER_SECONDS = 5
SESSION_ID_LENGTH = 32

#: 产物白名单（schema 之外再兜一层：多余键一律不透出）。
ARTIFACT_KEYS = ("summary", "action_items", "notes")
#: 多选会话 artifact 的**额外**键（只在 sources 非空时出现，旧 payload 形状不受影响）。
SOURCE_KEYS = ("task_id", "turn", "quote")
#: P1b：行动项可验证字段（与 app.schema/app.tools.action_fields 同口径）。
EVIDENCE_CHARS = 120
TIME_POSITION_CHARS = 40
DEPENDENCY_CHARS = 120
RISK_CHARS = 120
OWNER_STATUSES = ("explicit", "unconfirmed", "ai_suggested")
PRIORITIES = ("high", "medium", "low")
CONFIRMATION_PENDING = "pending"
ACTION_ITEM_KEYS = (
    "id",
    "who",
    "what",
    "when",
    "source_turn",
    "source_task_id",
    "confidence",
    "evidence",
    "time_position",
    "owner_status",
    "priority",
    "dependency",
    "risk",
    "confirmation",
)
PAYLOAD_KEYS = (
    "session_id",
    "status",
    "goal",
    "task_id",
    "attempt",
    "reused",
    "artifact",
    "source_task_ids",
    "stats",
    "error_code",
    "created_at",
    "started_at",
    "finished_at",
)
STATS_KEYS = ("llm_calls", "total_tokens", "steps", "latency_ms")


class SessionApiError(Exception):
    """B 侧固定错误：``{code,message}`` + HTTP 状态；消息不含上游正文。"""

    def __init__(self, status: int, code: str, message: str, *, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


# ---------------------------------------------------------------- 白名单/派生


def _iso_or_none(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _text_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _source_ref(value: Any) -> int | str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        return int(text) if text.isdigit() else text
    return None


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    if number != number:  # NaN
        return 0.0
    return min(1.0, max(0.0, number))


def _clipped(value: Any, limit: int) -> str | None:
    text = _text_or_none(value)
    return text[:limit] if text is not None else None


def _owner_status(value: Any) -> str | None:
    """只透出枚举内的值；缺失/非法 → null（不替 B 猜负责人状态）。"""
    return value if value in OWNER_STATUSES else None


def _priority(value: Any) -> str | None:
    return value if value in PRIORITIES else None


def _confirmation(_value: Any) -> str:
    """Agent 行动项在响应边界仍恒为 pending，绝不把 confirmed 透给页面。"""
    return CONFIRMATION_PENDING


def _sources(raw: Any) -> list[dict[str, Any]]:
    """多选会话的来源列表：只收 ``{task_id>0, turn>0|null, quote<=120}``，去重保序。

    白名单外的键（debug/score…）一律丢弃；``task_id`` 非正整数、``turn`` 非正整数的条目整条丢弃
    （不猜、不改写成别的段号）。来源为空时不写该键——3 个单材料 goal 的 payload 形状保持不变。
    """
    if not isinstance(raw, list):
        return []
    seen: set[tuple[int, int | None]] = set()
    sources: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        task_id = _source_ref(item.get("task_id"))
        if not isinstance(task_id, int) or task_id <= 0:
            continue
        turn = _source_ref(item.get("turn"))
        if not isinstance(turn, int) or turn <= 0:
            turn = None
        key = (task_id, turn)
        if key in seen:
            continue
        seen.add(key)
        quote = _text_or_none(item.get("quote"))
        sources.append(
            {
                "task_id": task_id,
                "turn": turn,
                "quote": quote[:120] if quote is not None else None,
            }
        )
        if len(sources) >= 12:
            break
    return sources


def whitelist_artifact(raw: Any) -> dict[str, Any] | None:
    """按契约重建 artifact：多余键丢弃；无 what/无来源的 action_item 丢弃（零编造兜底）。"""
    if not isinstance(raw, dict):
        return None
    summary = raw.get("summary")
    summary = summary.strip() if isinstance(summary, str) else ""
    notes_raw = raw.get("notes")
    notes = (
        [note.strip() for note in notes_raw if isinstance(note, str) and note.strip()]
        if isinstance(notes_raw, list)
        else []
    )
    items_raw = raw.get("action_items")
    items: list[dict[str, Any]] = []
    if isinstance(items_raw, list):
        for raw_item in items_raw:
            if not isinstance(raw_item, dict):
                continue
            what = _text_or_none(raw_item.get("what"))
            source_turn = _source_ref(raw_item.get("source_turn"))
            source_task_id = _source_ref(raw_item.get("source_task_id"))
            if what is None or (source_turn is None and source_task_id is None):
                continue
            items.append(
                {
                    "id": _text_or_none(raw_item.get("id")) or f"act-{len(items) + 1}",
                    "who": _text_or_none(raw_item.get("who")),
                    "what": what,
                    "when": _text_or_none(raw_item.get("when")),
                    "source_turn": source_turn,
                    "source_task_id": None if source_task_id is None else str(source_task_id),
                    "confidence": _confidence(raw_item.get("confidence")),
                    "evidence": _clipped(raw_item.get("evidence"), EVIDENCE_CHARS),
                    "time_position": _clipped(raw_item.get("time_position"), TIME_POSITION_CHARS),
                    "owner_status": _owner_status(raw_item.get("owner_status")),
                    "priority": _priority(raw_item.get("priority")),
                    "dependency": _clipped(raw_item.get("dependency"), DEPENDENCY_CHARS),
                    "risk": _clipped(raw_item.get("risk"), RISK_CHARS),
                    "confirmation": _confirmation(raw_item.get("confirmation")),
                }
            )
    return {"summary": summary, "action_items": items, "notes": notes}


def whitelist_artifact_with_sources(
    raw: Any, allowed_task_ids: set[int] | None = None
) -> dict[str, Any] | None:
    """多选会话的 artifact 白名单：在 3 键之外**只**多一个 ``sources``（模型引用）。

    单材料路径仍走 :func:`whitelist_artifact`，payload 形状不变；这里仅当 ``sources`` 非空时
    才追加该键（空来源不写，避免给旧页面凭空多出一个字段）。``allowed_task_ids`` 是本次选中的
    材料集合：不在集合里的 ``task_id`` 一律丢弃（产物层已校验一次，这是响应边界上的第二道闸）。
    """
    artifact = whitelist_artifact(raw)
    if artifact is None:
        return None
    sources = _sources(raw.get("sources")) if isinstance(raw, dict) else []
    if allowed_task_ids is not None:
        sources = [source for source in sources if source["task_id"] in allowed_task_ids]
    if sources:
        artifact["sources"] = sources
    return artifact


def _artifact_of(
    store: Store,
    session_id: str,
    *,
    allowed_task_ids: set[int] | None = None,
    with_sources: bool = False,
) -> dict[str, Any] | None:
    raw = store.get_meta(session_id, "artifact")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if with_sources or allowed_task_ids is not None:
        return whitelist_artifact_with_sources(parsed, allowed_task_ids)
    return whitelist_artifact(parsed)


def _source_task_ids(material_ids: list[int], artifact: dict[str, Any] | None) -> list[int]:
    """``material_ids ∪ action_items[].source_task_id``（纯数字才收，去重升序）。"""
    found = {int(value) for value in material_ids}
    if artifact is not None:
        for source in artifact.get("sources", []):
            ref = source.get("task_id") if isinstance(source, dict) else None
            if isinstance(ref, int) and ref > 0:
                found.add(int(ref))
        for item in artifact.get("action_items", []):
            ref = item.get("source_task_id")
            if isinstance(ref, str) and ref.isdigit():
                found.add(int(ref))
    return sorted(found)


# ---------------------------------------------------------------- 多选模式：键与解析


def parse_material_ids(raw: Any) -> list[int]:
    """把会话行的 ``task_id`` 列解析成材料 id 列表（非多选键 → 空列表）。

    多选键形如 ``"12,13|q<16hex>"``；单材料会话是纯数字，解析为空列表。
    """
    text = str(raw or "").strip()
    if MATERIAL_KEY_SEPARATOR not in text:  # 单材料键（纯数字）不是多选键
        return []
    head = text.split(MATERIAL_KEY_SEPARATOR, 1)[0]
    if not head or not all(part.isdigit() for part in head.split(",")):
        return []
    return [int(part) for part in head.split(",") if part]


def material_key(material_ids: list[int], question: str) -> str:
    """多选会话的幂等键：规范化 id 列表 + 问题指纹（同材料不同问题不共享会话）。"""
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()[:16]
    return ",".join(str(value) for value in material_ids) + MATERIAL_KEY_SEPARATOR + digest


def auto_key(question: str, material_ids: list[int] | None = None) -> str:
    """D-381/382 自动检索会话：只给问题，材料 id 可选（作为检索提示）。"""
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()[:16]
    prefix = ",".join(str(value) for value in (material_ids or []))
    return "auto" + (":" + prefix if prefix else "") + MATERIAL_KEY_SEPARATOR + digest


def build_payload(store: Store, session: dict[str, Any], *, reused: bool) -> dict[str, Any]:
    """B 的响应白名单（契约 §4.1）；不含 reason/model/debug/transcript。

    多选（goal=ask）会话的差异只有两处，且都是**同一批键**：``task_id=null``（锚点不对外，
    它是 1..5 条材料）、``source_task_ids`` 覆盖全部选中材料。单材料会话逐字节不变。
    """
    session_id = str(session["id"])
    status = str(session["status"])
    ask = str(session.get("goal")) == GOAL_ASK
    material_ids = parse_material_ids(session.get("task_id")) if ask else []
    # D-381：自动检索会话此时还不知道会命中哪些材料（task_id 是 auto|q…），
    # 所以 allowed_task_ids 置 None，等 artifact 落库后由来源字段决定。
    anchor = material_ids[0] if material_ids else (None if ask else int(session["task_id"]))
    artifact = (
        _artifact_of(
            store, session_id,
            allowed_task_ids=set(material_ids) if material_ids else None,
            with_sources=True,
        )
        if status == "succeeded" and ask
        else _artifact_of(store, session_id) if status == "succeeded" else None
    )
    steps = store.list_steps(session_id)
    started, finished = _iso_or_none(session.get("started_at")), _iso_or_none(session.get("finished_at"))
    latency_ms = (
        max(0, int((finished - started).total_seconds() * 1000))
        if started is not None and finished is not None
        else None
    )
    return {
        "session_id": session_id,
        "status": status,
        "goal": session["goal"],
        "task_id": None if ask else int(session["task_id"]),
        "attempt": int(session.get("attempt") or 1),
        "reused": bool(reused),
        "artifact": artifact,
        "source_task_ids": _source_task_ids(
            [value for value in (material_ids or [anchor]) if value is not None], artifact
        ),
        "stats": {
            "llm_calls": meta_int(store, session_id, "llm_calls"),
            "total_tokens": meta_int(store, session_id, "total_tokens"),
            "steps": len(steps),
            "latency_ms": latency_ms,
        },
        "error_code": session.get("error_code"),
        "created_at": session.get("created_at"),
        "started_at": session.get("started_at"),
        "finished_at": session.get("finished_at"),
    }


__all__ = [
    "ACTION_ITEM_KEYS",
    "ARTIFACT_KEYS",
    "GOAL_ASK",
    "MAX_MATERIALS",
    "MAX_QUESTION_CHARS",
    "PAYLOAD_KEYS",
    "SOURCE_KEYS",
    "STATS_KEYS",
    "SessionApiError",
    "build_payload",
    "material_key",
    "parse_material_ids",
    "whitelist_artifact",
    "whitelist_artifact_with_sources",
]
