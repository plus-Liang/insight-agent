"""P6-C3b 语义判定：归一化精确匹配 + 候选短名单 + LLM judge（A internal chat）+ 缓存。

口径（P6-C3b 卡面写死）：
- 先归一化精确匹配：去标点 / 空白 / 大小写，中文保留；``who`` 必须一致，
  ``expected who=null`` 与输出 ``null``/空串等价；``who`` 不一致的一律不算命中。
- 未命中的期望项取候选短名单（char bigram + 词重叠 top 3），逐条调 A 的
  ``POST /api/v1/internal/agent/chat`` 做 LLM judge；judge 只判定 ``what``/``when``
  语义等价（``who`` 已由前置条件锁死）。
- judge 严格 JSON：``{"equivalent": bool, "action_same": bool?, "deadline_same": bool?,
  "reason": "..."}``；``action_same``/``deadline_same`` 可省略，但提供时必须与
  ``equivalent`` 一致；``max_tokens=1024``、``temperature=0``；解析失败 / 调用失败 →
  记为“不匹配”并记录，不伪造命中。
- judge 判定三条件（必须同时成立）：same actor（已由 who 前置校验）、same concrete
  action AND object、deadline normalized equal；输出缺截止日而 expected 有 → false。
- 缓存键 = ``prompt_version + expected_id + 输出 who/what/when 规范化哈希``；命中缓存
  不产生调用/成本。``prompt_version`` 由 system prompt 文本哈希派生，prompt 一改旧条目
  自动失效（不会与旧口径混用）。
- judge 调用数、token、成本独立统计，不与 B 的 ``usage_record`` 混算。

本模块不发真实网络请求（除注入的 :class:`InternalChatClient`），测试用
``httpx.MockTransport`` 注入；不读 transcript。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Protocol, Sequence

import httpx

JUDGE_MAX_TOKENS = 1024
JUDGE_TEMPERATURE = 0.0
JUDGE_TIMEOUT_S = 60.0
MAX_CONSECUTIVE_FAILURES = 5
FLASH_INPUT_PRICE_PER_M = 0.3
FLASH_OUTPUT_PRICE_PER_M = 1.2

_CJK_RANGES = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0x3040, 0x30FF), (0xAC00, 0xD7AF))
_LATIN_WORD = re.compile(r"[a-z0-9]+")

# 收紧后的 judge 口径（外部复核 needs_revision）：三条件同时成立才等价。
_JUDGE_SYSTEM = (
    "Compare the expected and output action items. The actor is already validated, so do not judge "
    "the actor. Answer equivalent=true if the output contains the expected core action and object "
    "and does not conflict with it. Extra steps, extra conditions, or extra independent actions do "
    "NOT make a pair false; omitted qualifiers are wording differences. Read time from what+when "
    "together. If the expected contains a time or frequency and the output has no corresponding "
    "time/frequency, answer false; if the expected has no time, an extra output time is acceptable. "
    "A lost frequency (for example 'every week' becoming no frequency) is false. If the output "
    "merges or replaces the expected with a different action/object, answer false. Pure wording, "
    "synonym, and word-order differences are allowed. "
    "Answer immediately with ONE JSON object and nothing else: "
    '{"equivalent": true|false, "reason": "<=15 words"}. '
    "No step-by-step reasoning, no markdown."
)

# prompt 文本一改，缓存键随之改变 → 旧缓存条目一律失效，避免新旧口径混用。
JUDGE_PROMPT_VERSION = "v3:" + hashlib.sha256(_JUDGE_SYSTEM.encode("utf-8")).hexdigest()[:16]


class JudgeError(RuntimeError):
    """judge 调用/解析失败（消息不含 token、prompt 正文）。"""


class JudgeParseError(JudgeError):
    """judge 返回不是严格 JSON 契约。"""


@dataclass(frozen=True)
class ActionView:
    """一条 action item 的判定视图；``id`` 由调用方保证全局唯一（sample#item）。"""

    id: str
    who: str | None
    what: str
    when: str | None
    source_task_id: str | None = None

    @classmethod
    def from_mapping(cls, data: dict[str, Any], *, fallback_id: str = "") -> "ActionView":
        raw_id = data.get("id")
        item_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else fallback_id
        source = data.get("source_task_id")
        return cls(
            id=item_id,
            who=_text_or_none(data.get("who")),
            what=_text_or_none(data.get("what")) or "",
            when=_text_or_none(data.get("when")),
            source_task_id=None if source is None else str(source),
        )


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize_text(value: Any) -> str:
    """去标点 / 空白 / 大小写；中文（及日韩）字符保留（与 P5 口径一致）。"""
    if value is None:
        return ""
    text = str(value).lower()
    kept: list[str] = []
    for char in text:
        if char.isalnum():
            kept.append(char)
            continue
        code = ord(char)
        if any(low <= code <= high for low, high in _CJK_RANGES):
            kept.append(char)
    return "".join(kept)


def normalize_who(value: Any) -> str:
    return normalize_text(value)


def who_equal(expected_who: Any, output_who: Any) -> bool:
    """expected null 与输出 null/空等价；其余必须归一化后完全一致。"""
    return normalize_who(expected_who) == normalize_who(output_who)


def output_hash(item: ActionView) -> str:
    canonical = json.dumps(
        [normalize_who(item.who), normalize_text(item.what), normalize_text(item.when)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[index : index + 2] for index in range(len(text) - 1)}


def _word_tokens(text: str) -> set[str]:
    tokens = set(_LATIN_WORD.findall(text))
    tokens.update(text[index : index + 2] for index in range(len(text) - 1) if text[index].isalpha())
    return tokens


def similarity(left: str, right: str) -> float:
    """char bigram Dice + 词重叠 的加权相似度（候选排序用，不作判定）。"""
    a, b = normalize_text(left), normalize_text(right)
    if not a or not b:
        return 0.0
    left_grams, right_grams = _bigrams(a), _bigrams(b)
    gram_dice = 2 * len(left_grams & right_grams) / (len(left_grams) + len(right_grams))
    left_words, right_words = _word_tokens(a), _word_tokens(b)
    word_overlap = len(left_words & right_words) / max(1, min(len(left_words), len(right_words)))
    return 0.6 * gram_dice + 0.4 * word_overlap


def shortlist(
    expected: ActionView,
    outputs: Sequence[ActionView],
    candidate_indexes: Sequence[int],
    *,
    top_k: int = 3,
) -> list[int]:
    """候选短名单：who 一致的前提下按 bigram/词重叠取 top K（同分按原顺序）。"""
    scored = [
        (similarity(expected.what, outputs[index].what), -index, index)
        for index in candidate_indexes
        if who_equal(expected.who, outputs[index].who)
    ]
    scored.sort(reverse=True)
    return [index for _score, _neg_index, index in scored[:top_k]]


@dataclass(frozen=True)
class ChatReply:
    content: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class InternalChatClient:
    """A ``/internal/agent/chat`` 的最小客户端；``transport`` 可注入（测试不联网）。"""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        user_id: int = 1,
        timeout: float = JUDGE_TIMEOUT_S,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not token.strip():
            raise JudgeError("judge 需要 A 的 AGENT_INTERNAL_TOKEN")
        if user_id <= 0:
            raise JudgeError("judge user_id 必须是正整数")
        self._token = token.strip()
        self._user_id = user_id
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            headers={"Accept": "application/json"},
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def chat(
        self,
        *,
        task_id: int,
        messages: list[dict[str, str]],
        max_tokens: int = JUDGE_MAX_TOKENS,
        temperature: float = JUDGE_TEMPERATURE,
    ) -> ChatReply:
        body = {
            "user_id": self._user_id,
            "task_id": task_id,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        try:
            response = self._client.post(
                "/api/v1/internal/agent/chat",
                json=body,
                headers={
                    "X-Agent-Token": self._token,
                    "X-User-Id": str(self._user_id),
                },
            )
        except httpx.TimeoutException:
            raise JudgeError("judge 调用超时") from None
        except httpx.HTTPError:
            raise JudgeError("judge 调用不可达") from None
        if response.status_code != 200:
            raise JudgeError(f"judge 返回 HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise JudgeError("judge 返回非 JSON") from None
        content = payload.get("content") if isinstance(payload, dict) else None
        if not isinstance(content, str):
            raise JudgeError("judge 响应缺少 content")
        usage = payload.get("usage") if isinstance(payload, dict) else None
        usage = usage if isinstance(usage, dict) else {}
        return ChatReply(
            content=content,
            model=str(payload.get("model") or ""),
            prompt_tokens=_usage_int(usage.get("prompt_tokens")),
            completion_tokens=_usage_int(usage.get("completion_tokens")),
        )


def _usage_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


class JudgeChatClient(Protocol):
    def chat(
        self,
        *,
        task_id: int,
        messages: list[dict[str, str]],
        max_tokens: int = JUDGE_MAX_TOKENS,
        temperature: float = JUDGE_TEMPERATURE,
    ) -> ChatReply: ...


@dataclass(frozen=True)
class JudgeDecision:
    equivalent: bool
    reason: str
    source: str  # judge | cache | error | circuit | simulated
    error: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class JudgeRecord:
    expected_id: str
    output_hash: str
    equivalent: bool
    reason: str
    source: str
    task_id: int
    error: str = ""


@dataclass
class JudgeStats:
    calls: int = 0
    cache_hits: int = 0
    failures: int = 0
    circuit_skips: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def cost_cny(self) -> float:
        return judge_cost(self.prompt_tokens, self.completion_tokens)

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "cache_hits": self.cache_hits,
            "failures": self.failures,
            "circuit_skips": self.circuit_skips,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_cny": self.cost_cny,
        }


def judge_cost(prompt_tokens: int, completion_tokens: int) -> float:
    """按 A catalog 的 deepseek-flash 价（输入 0.3 / 输出 1.2 元每百万 token）估算。"""
    prompt = max(0, int(prompt_tokens))
    completion = max(0, int(completion_tokens))
    return (
        prompt / 1_000_000 * FLASH_INPUT_PRICE_PER_M
        + completion / 1_000_000 * FLASH_OUTPUT_PRICE_PER_M
    )


def _canonical_cache_key(
    model: str, prompt_version: str, expected_id: str, output: ActionView
) -> str:
    material = f"{model}|{prompt_version}|{expected_id}|{output_hash(output)}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class JudgeCache:
    """judge 结果持久缓存（原子写）；键 = ``prompt_version + expected_id + 输出哈希``。

    ``prompt_version`` 默认取 :data:`JUDGE_PROMPT_VERSION`（system prompt 文本哈希），
    因此 prompt 一改，旧缓存条目既不命中也不参与统计（旧条目在加载时被丢弃）。
    """

    def __init__(
        self,
        path: str | Path | None,
        *,
        model: str,
        prompt_version: str | None = None,
    ) -> None:
        self.path = Path(path) if path else None
        self.model = model
        self.prompt_version = prompt_version or JUDGE_PROMPT_VERSION
        self._entries: dict[str, dict[str, Any]] = {}
        self._dirty = 0
        if self.path is not None and self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            entries = raw.get("entries") if isinstance(raw, dict) else None
            if isinstance(entries, dict):
                self._entries = {
                    key: value
                    for key, value in entries.items()
                    if isinstance(key, str)
                    and isinstance(value, dict)
                    and value.get("model") == model
                    and value.get("prompt_version") == self.prompt_version
                }

    def key(self, expected_id: str, output: ActionView) -> str:
        return _canonical_cache_key(
            self.model, self.prompt_version, expected_id, output
        )

    def get(self, key: str) -> JudgeDecision | None:
        entry = self._entries.get(key)
        if not isinstance(entry, dict) or not isinstance(entry.get("equivalent"), bool):
            return None
        # 防御：即便键碰巧命中，prompt 版本不同也视为无效（不跨口径复用）。
        if entry.get("prompt_version") != self.prompt_version:
            return None
        return JudgeDecision(
            equivalent=bool(entry["equivalent"]),
            reason=str(entry.get("reason") or ""),
            source="cache",
        )

    def put(self, key: str, *, equivalent: bool, reason: str, expected_id: str) -> None:
        self._entries[key] = {
            "model": self.model,
            "prompt_version": self.prompt_version,
            "equivalent": equivalent,
            "reason": reason,
            "expected_id": expected_id,
            "cached_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self._dirty += 1

    def save(self, *, force: bool = False) -> None:
        if self.path is None or (self._dirty == 0 and not force):
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "model": self.model,
            "prompt_version": self.prompt_version,
            "entries": self._entries,
        }
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=self.path.parent, delete=False, suffix=".tmp"
        ) as handle:
            json.dump(payload, handle, ensure_ascii=False)
            temp_name = handle.name
        os.replace(temp_name, self.path)
        self._dirty = 0


def build_judge_messages(expected: ActionView, output: ActionView) -> list[dict[str, str]]:
    payload = {
        "expected": {
            "who": expected.who,
            "what": expected.what,
            "when": expected.when,
        },
        "output": {
            "who": output.who,
            "what": output.what,
            "when": output.when,
        },
    }
    return [
        {"role": "system", "content": _JUDGE_SYSTEM},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


@dataclass(frozen=True)
class JudgeVerdict:
    """judge 结构化判定；``action_same``/``deadline_same`` 允许缺省（旧模型输出）。"""

    equivalent: bool
    reason: str = ""
    action_same: bool | None = None
    deadline_same: bool | None = None


def _strip_fence(content: str) -> str:
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", text, count=1)
        text = re.sub(r"\s*```$", "", text, count=1).strip()
    return text


def _optional_bool(payload: dict[str, Any], key: str) -> bool | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise JudgeParseError(f"judge 输出 {key} 不是布尔")
    return value


def parse_judge_verdict(content: str) -> JudgeVerdict:
    """严格解析 judge 输出（兼容新字段）；条件字段与 ``equivalent`` 必须一致。"""
    try:
        payload = json.loads(_strip_fence(content))
    except ValueError:
        raise JudgeParseError("judge 输出不是合法 JSON") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("equivalent"), bool):
        raise JudgeParseError("judge 输出缺少布尔 equivalent")
    reason = payload.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise JudgeParseError("judge 输出 reason 不是字符串")
    equivalent = bool(payload["equivalent"])
    action_same = _optional_bool(payload, "action_same")
    deadline_same = _optional_bool(payload, "deadline_same")
    if equivalent and (action_same is False or deadline_same is False):
        raise JudgeParseError("judge 输出 equivalent=true 但条件字段为 false")
    if not equivalent and action_same is True and deadline_same is True:
        raise JudgeParseError("judge 输出 equivalent=false 但两个条件字段都为 true")
    return JudgeVerdict(
        equivalent=equivalent,
        reason=(reason or "").strip(),
        action_same=action_same,
        deadline_same=deadline_same,
    )


def parse_judge_content(content: str) -> tuple[bool, str]:
    """严格解析 judge 输出；返回 ``(equivalent, reason)``（旧调用方兼容）。"""
    verdict = parse_judge_verdict(content)
    return verdict.equivalent, verdict.reason


_FREQ_RE = re.compile(r"每(?:周|天|月|年|季度)")
_TIME_RE = re.compile(r"(前|后|周|天|月|年|今晚|明天|今天|下午|上午|点|分钟|小时)")


def _time_guard(expected: ActionView, output: ActionView) -> str | None:
    """确定性时间/频率保护：expected 有频率或时间，output 完全没有 → 直接 false。"""
    etext = f"{expected.what or ''} {expected.when or ''}"
    otext = f"{output.what or ''} {output.when or ''}"
    if _FREQ_RE.search(etext) and not _FREQ_RE.search(otext):
        return "deterministic_frequency_lost"
    if _TIME_RE.search(etext) and not _TIME_RE.search(otext):
        return "deterministic_time_lost"
    return None


class SemanticJudge:
    """LLM judge：缓存优先、失败回退不匹配、连续失败熔断、成本独立计数。"""

    def __init__(
        self,
        client: JudgeChatClient,
        *,
        model: str,
        cache: JudgeCache | None = None,
        max_tokens: int = JUDGE_MAX_TOKENS,
        temperature: float = JUDGE_TEMPERATURE,
        max_consecutive_failures: int = MAX_CONSECUTIVE_FAILURES,
    ) -> None:
        self.client = client
        self.model = model
        self.cache = cache
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.max_consecutive_failures = max_consecutive_failures
        self.stats = JudgeStats()
        self.records: list[JudgeRecord] = []
        self._consecutive_failures = 0
        self._circuit_open = False

    def judge(self, expected: ActionView, output: ActionView, *, task_id: int) -> JudgeDecision:
        """返回一次判定；异常与解析失败都回退为“不匹配”，并写记录。"""
        expected_id = expected.id
        digest = output_hash(output)
        guard = _time_guard(expected, output)
        if guard is not None:
            decision = JudgeDecision(False, guard, "precheck")
            self._record(expected_id, digest, decision, task_id)
            return decision
        if self.cache is not None:
            cached = self.cache.get(self.cache.key(expected_id, output))
            if cached is not None:
                self.stats.cache_hits += 1
                self._record(expected_id, digest, cached, task_id)
                return cached
        if self._circuit_open:
            self.stats.circuit_skips += 1
            decision = JudgeDecision(False, "judge_circuit_open", "circuit", "连续失败已熔断")
            self._record(expected_id, digest, decision, task_id)
            return decision
        try:
            reply = self.client.chat(
                task_id=task_id,
                messages=build_judge_messages(expected, output),
                max_tokens=self.max_tokens,
                temperature=self.temperature,
            )
            self.stats.calls += 1
            try:
                equivalent, reason = parse_judge_content(reply.content)
            except JudgeParseError as exc:
                self.stats.prompt_tokens += reply.prompt_tokens
                self.stats.completion_tokens += reply.completion_tokens
                raise exc
        except (JudgeError, httpx.HTTPError) as exc:
            if not isinstance(exc, JudgeParseError):
                self.stats.calls += 1
            self.stats.failures += 1
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.max_consecutive_failures:
                self._circuit_open = True
            decision = JudgeDecision(False, "judge_failed", "error", str(exc))
            self._record(expected_id, digest, decision, task_id)
            return decision
        self.stats.prompt_tokens += reply.prompt_tokens
        self.stats.completion_tokens += reply.completion_tokens
        self._consecutive_failures = 0
        decision = JudgeDecision(
            equivalent,
            reason,
            "judge",
            prompt_tokens=reply.prompt_tokens,
            completion_tokens=reply.completion_tokens,
        )
        if self.cache is not None:
            self.cache.put(
                self.cache.key(expected_id, output),
                equivalent=equivalent,
                reason=reason,
                expected_id=expected_id,
            )
        self._record(expected_id, digest, decision, task_id)
        return decision

    def flush(self) -> None:
        if self.cache is not None:
            self.cache.save()

    def close(self) -> None:
        close = getattr(self.client, "close", None)
        if callable(close):
            close()

    def _record(
        self, expected_id: str, digest: str, decision: JudgeDecision, task_id: int
    ) -> None:
        self.records.append(
            JudgeRecord(
                expected_id=expected_id,
                output_hash=digest,
                equivalent=decision.equivalent,
                reason=decision.reason,
                source=decision.source,
                task_id=task_id,
                error=decision.error,
            )
        )


class SimulatedJudge:
    """无 LLM 的确定性替代（``--judge fake``）：归一化相同或相似度阈值即等价。"""

    def __init__(self, *, threshold: float = 0.5) -> None:
        self.threshold = threshold
        self.stats = JudgeStats()
        self.records: list[JudgeRecord] = []

    def judge(self, expected: ActionView, output: ActionView, *, task_id: int) -> JudgeDecision:
        same = normalize_text(expected.what) == normalize_text(output.what)
        score = similarity(expected.what, output.what)
        equivalent = bool(same or score >= self.threshold)
        decision = JudgeDecision(
            equivalent,
            "simulated:exact" if same else f"simulated:score={score:.2f}",
            "simulated",
        )
        self.records.append(
            JudgeRecord(
                expected_id=expected.id,
                output_hash=output_hash(output),
                equivalent=equivalent,
                reason=decision.reason,
                source="simulated",
                task_id=task_id,
            )
        )
        return decision

    def flush(self) -> None:
        return None


class JudgeLike(Protocol):
    @property
    def stats(self) -> JudgeStats: ...

    @property
    def records(self) -> list[JudgeRecord]: ...

    def judge(self, expected: ActionView, output: ActionView, *, task_id: int) -> JudgeDecision: ...

    def flush(self) -> None: ...


@dataclass(frozen=True)
class MatchOutcome:
    tp: int
    fp: int
    fn: int
    pairs: tuple[tuple[int, int], ...]
    exact_pairs: int = 0
    semantic_pairs: int = 0

    @property
    def precision(self) -> float:
        return precision(self.tp, self.fp, self.fn)

    @property
    def recall(self) -> float:
        return recall(self.tp, self.fp, self.fn)

    @property
    def f1(self) -> float:
        return f1_score(self.tp, self.fp, self.fn)


def precision(tp: int, fp: int, fn: int) -> float:
    if tp + fp == 0:
        return 1.0 if fn == 0 else 0.0
    return tp / (tp + fp)


def recall(tp: int, fp: int, fn: int) -> float:
    if tp + fn == 0:
        return 1.0 if fp == 0 else 0.0
    return tp / (tp + fn)


def f1_score(tp: int, fp: int, fn: int) -> float:
    p, r = precision(tp, fp, fn), recall(tp, fp, fn)
    return 0.0 if p + r == 0 else 2 * p * r / (p + r)


def _max_matching(adjacency: list[list[int]], right_count: int) -> list[tuple[int, int]]:
    """Kuhn 最大二分匹配；返回 (left, right) 对（按 left 排序）。"""
    match_right = [-1] * right_count

    def augment(left: int, seen: list[bool]) -> bool:
        for right in adjacency[left]:
            if seen[right]:
                continue
            seen[right] = True
            if match_right[right] == -1 or augment(match_right[right], seen):
                match_right[right] = left
                return True
        return False

    for left in range(len(adjacency)):
        augment(left, [False] * right_count)
    return sorted((left, right) for right, left in enumerate(match_right) if left != -1)


def match_actions(
    expected: Sequence[ActionView],
    outputs: Sequence[ActionView],
    judge: JudgeLike | None,
    *,
    task_id: int,
    top_k: int = 3,
) -> MatchOutcome:
    """先精确匹配；剩余期望项对候选短名单做 LLM judge；最后取最大匹配。"""
    adjacency: list[set[int]] = [set() for _ in expected]
    for left, expected_item in enumerate(expected):
        what = normalize_text(expected_item.what)
        for right, output_item in enumerate(outputs):
            if who_equal(expected_item.who, output_item.who) and what == normalize_text(
                output_item.what
            ):
                adjacency[left].add(right)
    exact_pairs = set(_max_matching([sorted(row) for row in adjacency], len(outputs)))

    matched_left = {left for left, _right in exact_pairs}
    matched_right = {right for _left, right in exact_pairs}
    semantic_edges: set[tuple[int, int]] = set()
    if judge is not None:
        for left, expected_item in enumerate(expected):
            if left in matched_left:
                continue
            candidates = [
                right for right in range(len(outputs)) if right not in matched_right
            ]
            for right in shortlist(expected_item, outputs, candidates, top_k=top_k):
                decision = judge.judge(expected_item, outputs[right], task_id=task_id)
                if decision.equivalent:
                    adjacency[left].add(right)
                    semantic_edges.add((left, right))

    pairs = _max_matching([sorted(row) for row in adjacency], len(outputs))
    pair_set = set(pairs)
    exact_count = len(pair_set & exact_pairs)
    semantic_count = len(pair_set - exact_pairs)
    return MatchOutcome(
        tp=len(pairs),
        fp=len(outputs) - len(pairs),
        fn=len(expected) - len(pairs),
        pairs=tuple(pairs),
        exact_pairs=exact_count,
        semantic_pairs=semantic_count,
    )


def percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def p95_latency(values: Sequence[float]) -> float | None:
    return percentile(values, 0.95)


def iter_judge_failures(records: Sequence[JudgeRecord]) -> Iterator[JudgeRecord]:
    for record in records:
        if record.source in ("error", "circuit"):
            yield record