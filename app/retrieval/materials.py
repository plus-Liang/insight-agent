"""B -> A 材料检索客户端（P6-C1）。

接口契约（A 侧并行实现）::

    GET {A_BASE_URL}/api/v1/internal/agent/materials?scene=<scene>&limit=<n>
    GET {A_BASE_URL}/api/v1/internal/agent/materials/recent?limit=<n>&q=<keyword>   # P3b 知识库
    Headers: X-Agent-Token, X-User-Id

边界：
- 超时默认 10s（连接 5s）；无 token 立刻报 ``ConfigError``，不发请求；
- 401/403 -> ``AAuthError``，其他 4xx/5xx -> ``AClientError``，坏 JSON -> ``ABadResponseError``，
  超时 -> ``ATimeoutError``；错误消息不含 token、响应正文或请求正文（不打印材料）；
- 只返回白名单字段（materials: task_id/scene/summary/keypoints/snippets/todos/updated_at；
  recent: task_id/title/summary/keypoints/todos/snippets），**不返回 transcript**，
  上游多给的额外字段会被丢弃。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from app.a_client import AAuthError, AClientError, ABadResponseError, ATimeoutError
from app.config import ConfigError, require_a_base_url, require_internal_token

DEFAULT_TIMEOUT_S = 10.0
CONNECT_TIMEOUT_S = 5.0
MATERIALS_PATH = "/api/v1/internal/agent/materials"
RECENT_MATERIALS_PATH = "/api/v1/internal/agent/materials/recent"
MAX_LIMIT = 100
#: P3b 知识库：A 的 recent 端点只接受 1..50（「最近 50 条 DONE 材料」是卡面口径）。
RECENT_DEFAULT_LIMIT = 50
RECENT_MAX_LIMIT = 50
_MISSING_TOKEN = (
    "AGENT_INTERNAL_TOKEN is not configured: fetching A materials requires the "
    "service token. Set AGENT_INTERNAL_TOKEN in .env (same value as A's) and restart "
    "the container."
)


def _resolve_token(token: str | None) -> str:
    if token is None:
        return require_internal_token()
    text = token.strip() if isinstance(token, str) else ""
    if not text:
        raise ConfigError(_MISSING_TOKEN)
    return text


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _task_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _keypoints(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [
        {"title": _text(entry.get("title")), "detail": _text(entry.get("detail"))}
        for entry in value
        if isinstance(entry, Mapping)
    ]


def _snippets(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [
        {"text": _text(entry.get("text")), "start": _int(entry.get("start")), "end": _int(entry.get("end"))}
        for entry in value
        if isinstance(entry, Mapping)
    ]


def _todos(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [
        {
            "action": _text(entry.get("action")),
            "owner": _text(entry.get("owner")),
            "deadline": _text(entry.get("deadline")),
            "done": entry.get("done") is True,
        }
        for entry in value
        if isinstance(entry, Mapping)
    ]


def _normalize(item: Any) -> dict[str, Any] | None:
    """白名单裁剪一条材料；无合法 task_id 时返回 None。"""
    if not isinstance(item, Mapping):
        return None
    task_id = _task_id(item.get("task_id"))
    if task_id is None:
        return None
    return {
        "task_id": task_id,
        "scene": _text(item.get("scene")),
        "summary": _text(item.get("summary")),
        "keypoints": _keypoints(item.get("keypoints")),
        "snippets": _snippets(item.get("snippets")),
        "todos": _todos(item.get("todos")),
        "updated_at": _text(item.get("updated_at")),
    }


def _recent_snippets(value: Any) -> list[dict[str, str]]:
    """recent 端点的片段只保留 ``text``（知识库回答只需要可读证据，不消费时间/说话人）。"""
    if not isinstance(value, (list, tuple)):
        return []
    return [
        {"text": _text(entry.get("text"))}
        for entry in value
        if isinstance(entry, Mapping) and _text(entry.get("text"))
    ]


def _normalize_recent(item: Any) -> dict[str, Any] | None:
    """白名单裁剪一条 recent 材料；无合法 task_id 时返回 None（不返回 transcript）。"""
    if not isinstance(item, Mapping):
        return None
    task_id = _task_id(item.get("task_id"))
    if task_id is None:
        return None
    return {
        "task_id": task_id,
        "title": _text(item.get("title")),
        "summary": _text(item.get("summary")),
        "keypoints": _keypoints(item.get("keypoints")),
        "todos": _todos(item.get("todos")),
        "snippets": _recent_snippets(item.get("snippets")),
        # D-404：材料时间（B 侧"上个月那个会"按时间过滤用）；A 侧新增白名单字段
        "created_at": _text(item.get("created_at")),
        "updated_at": _text(item.get("updated_at")),
    }


class MaterialsClient:
    """同步材料客户端；``http_client`` 可注入（测试用 MockTransport）。"""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._token = _resolve_token(token)
        if http_client is not None:
            self._client = http_client
            self._owns_client = False
            return
        url = base_url if base_url is not None else require_a_base_url()
        url = url.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ConfigError(
                "A_BASE_URL is invalid: it must start with http:// or https:// and point to "
                "an internal address (never expose it publicly)."
            )
        self._client = httpx.Client(
            base_url=url,
            timeout=httpx.Timeout(timeout, connect=min(CONNECT_TIMEOUT_S, timeout)),
        )
        self._owns_client = True

    # ---------------- lifecycle ----------------

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "MaterialsClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ---------------- endpoints ----------------

    def get_materials(
        self,
        scene: str,
        *,
        user_id: str | int,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """拉取指定 scene 的材料（已裁剪、已去 transcript）；不写库。"""
        scene_text = _text(scene)
        if not scene_text:
            raise AClientError("scene is required to fetch materials")
        if user_id is None or not str(user_id).strip():
            raise AClientError("user_id is required to fetch materials")
        try:
            safe_limit = int(limit)
        except (TypeError, ValueError):
            raise AClientError("limit must be an integer") from None
        safe_limit = max(1, min(MAX_LIMIT, safe_limit))

        headers = {
            "X-Agent-Token": self._token,
            "X-User-Id": str(user_id).strip(),
            "Accept": "application/json",
        }
        try:
            response = self._client.request(
                "GET",
                MATERIALS_PATH,
                headers=headers,
                params={"scene": scene_text, "limit": safe_limit},
            )
        except httpx.TimeoutException:
            raise ATimeoutError("A materials API timed out") from None
        except httpx.HTTPError:
            raise AClientError("A materials API is unreachable") from None

        status = response.status_code
        if status in (401, 403):
            raise AAuthError(f"A materials API rejected the service credentials (status={status})")
        if status == 429:
            raise AClientError("A materials API quota exceeded (status=429)")
        if status >= 400:
            raise AClientError(f"A materials API returned an error (status={status})")
        try:
            payload = response.json()
        except ValueError:
            raise ABadResponseError("A materials API returned a non-JSON body") from None
        if not isinstance(payload, Mapping):
            raise ABadResponseError("A materials API payload must be a JSON object")
        items = payload.get("items")
        if not isinstance(items, list):
            raise ABadResponseError("A materials API payload must contain an items array")
        normalized = (_normalize(item) for item in items)
        return [item for item in normalized if item is not None]

    def get_recent(
        self,
        *,
        user_id: str | int,
        limit: int = RECENT_DEFAULT_LIMIT,
        q: str | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """P3b：拉当前用户最近 N 条 DONE 材料（可选关键词过滤；已裁剪、无 transcript）。

        A 侧固定 ``status='DONE' AND deleted_at IS NULL AND user_id=<X-User-Id>``，
        B 不再二次过滤用户（服务间身份由请求头唯一确定）。
        """
        if user_id is None or not str(user_id).strip():
            raise AClientError("user_id is required to fetch recent materials")
        try:
            safe_limit = int(limit)
        except (TypeError, ValueError):
            raise AClientError("limit must be an integer") from None
        safe_limit = max(1, min(RECENT_MAX_LIMIT, safe_limit))
        params: dict[str, Any] = {"limit": safe_limit}
        safe_offset = max(0, int(offset or 0))
        if safe_offset:
            params["offset"] = safe_offset
        keyword = _text(q)
        if keyword:
            params["q"] = keyword

        headers = {
            "X-Agent-Token": self._token,
            "X-User-Id": str(user_id).strip(),
            "Accept": "application/json",
        }
        try:
            response = self._client.request(
                "GET", RECENT_MATERIALS_PATH, headers=headers, params=params
            )
        except httpx.TimeoutException:
            raise ATimeoutError("A recent materials API timed out") from None
        except httpx.HTTPError:
            raise AClientError("A recent materials API is unreachable") from None

        status = response.status_code
        if status in (401, 403):
            raise AAuthError(f"A recent materials API rejected the service credentials (status={status})")
        if status == 429:
            raise AClientError("A recent materials API quota exceeded (status=429)")
        if status >= 400:
            raise AClientError(f"A recent materials API returned an error (status={status})")
        try:
            payload = response.json()
        except ValueError:
            raise ABadResponseError("A recent materials API returned a non-JSON body") from None
        if not isinstance(payload, Mapping):
            raise ABadResponseError("A recent materials API payload must be a JSON object")
        items = payload.get("items")
        if not isinstance(items, list):
            raise ABadResponseError("A recent materials API payload must contain an items array")
        normalized = (_normalize_recent(item) for item in items)
        return [item for item in normalized if item is not None]
