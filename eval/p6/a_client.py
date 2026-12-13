"""A 公开 API 的最小客户端（P6-C3 重建脚本专用，非 B 业务代码）。

只用公开面：``POST /api/v1/tasks``（PASTE）、``GET /api/v1/tasks/{id}``、
``POST /api/v1/tasks/{id}/scene``（P3-C1 场景改判）。
鉴权 ``Authorization: Bearer <API_TOKEN>``；不读 A 数据库、不碰 internal 写接口。

安全闸（P6-C3 卡面）：
- 只接受显式 ``http://127.0.0.1:18117`` 形态的隔离栈地址；
- 拒绝 ``localhost:8080`` / ``127.0.0.1:8080``（生产）；
- base-url 带路径、带账号密码、非本机地址一律拒绝。
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit

import httpx

USER_AGENT = "p6-c3-rebuild/1.0"
DEFAULT_TIMEOUT_S = 60.0
ALLOWED_PORT = 18117
PRODUCTION_PORT = 8080
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class AEvalError(RuntimeError):
    """A 公开 API 调用失败（消息不含 token / 材料正文）。"""


class AConflictError(AEvalError):
    """A 返回 409（任务行锁未释放 TASK_BUSY），调用方可退避重试。"""


class TaskDeadError(AEvalError):
    """任务进入 DEAD，无法评测。"""


class TaskTimeoutError(AEvalError):
    """等待任务 DONE 超时。"""


def _error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return f"status={response.status_code}"
    if isinstance(payload, dict):
        code = payload.get("code") or payload.get("errorCode") or ""
        message = payload.get("message") or payload.get("detail") or ""
        return f"status={response.status_code} code={code} message={message}".strip()
    return f"status={response.status_code}"


def validate_base_url(base_url: str) -> str:
    """校验并规范化 A 地址；只允许本机隔离栈显式端口 18117。"""
    text = (base_url or "").strip().rstrip("/")
    if not text:
        raise ValueError("--base-url 必填（只允许 http://127.0.0.1:18117）")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise ValueError("--base-url 只允许 http/https")
    if parts.username or parts.password:
        raise ValueError("--base-url 不允许带账号密码")
    if parts.path not in ("", "/"):
        raise ValueError("--base-url 不能带路径")
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError as exc:  # 非法端口
        raise ValueError(f"--base-url 端口非法：{exc}") from None
    if port is None:
        raise ValueError("--base-url 必须显式带端口（隔离栈只允许 18117）")
    if host not in LOOPBACK_HOSTS:
        raise ValueError("--base-url 只允许本机地址（127.0.0.1/localhost）")
    if port == PRODUCTION_PORT:
        raise ValueError("拒绝生产端口 8080（localhost:8080 / 127.0.0.1:8080）")
    if port != ALLOWED_PORT:
        raise ValueError(f"只允许隔离栈端口 {ALLOWED_PORT}，收到 {port}")
    return f"{parts.scheme}://{host}:{port}"


class APublicClient:
    """A 公开 API 客户端；``http_client``/``sleep`` 可注入（单测用 MockTransport）。"""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
        http_client: httpx.Client | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        if not token:
            raise AEvalError("--token 或 API_TOKEN 未配置（需要 A 的 API_TOKEN）")
        self.base_url = validate_base_url(base_url)
        self._token = token
        self._sleep = sleep
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "APublicClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        expected: tuple[int, ...] = (200, 201, 202),
        max_attempts: int = 5,
    ) -> Any:
        headers = {"Authorization": f"Bearer {self._token}"}
        last_error = ""
        for attempt in range(1, max_attempts + 1):
            try:
                response = self._client.request(
                    method, path, headers=headers, json=json_body
                )
            except httpx.HTTPError as exc:
                last_error = f"A 不可达：{type(exc).__name__}"
                if attempt < max_attempts:
                    self._sleep(min(2.0 * attempt, 10.0))
                    continue
                raise AEvalError(last_error) from None
            if response.status_code == 429:
                try:
                    delay = float(response.headers.get("Retry-After", ""))
                except ValueError:
                    delay = 5.0
                last_error = "A 限流 (429 RATE_LIMITED)"
                if attempt < max_attempts:
                    self._sleep(min(max(delay, 1.0), 60.0))
                    continue
                raise AEvalError(last_error) from None
            if response.status_code == 409:
                raise AConflictError(f"A 返回冲突：{_error_detail(response)}")
            if response.status_code not in expected:
                raise AEvalError(f"A 返回异常：{_error_detail(response)}")
            if response.status_code == 204 or not response.content:
                return None
            try:
                return response.json()
            except ValueError:
                raise AEvalError("A 返回非 JSON") from None
        raise AEvalError(last_error or "A 调用失败")

    def create_paste_task(self, text: str, *, language: str = "zh") -> dict[str, Any]:
        payload = self._request(
            "POST",
            "/api/v1/tasks",
            json_body={"text": text, "language": language},
            expected=(200, 201),
        )
        if not isinstance(payload, dict):
            raise AEvalError("PASTE 响应不是对象")
        task_id = payload.get("task_id", payload.get("taskId"))
        if not isinstance(task_id, int) or task_id <= 0:
            raise AEvalError(f"PASTE 响应缺少 task_id：{sorted(payload)[:8]}")
        return payload

    def get_task(self, task_id: int) -> dict[str, Any]:
        payload = self._request("GET", f"/api/v1/tasks/{task_id}")
        if not isinstance(payload, dict):
            raise AEvalError(f"任务 {task_id} 详情不是对象")
        return payload

    def wait_done(
        self, task_id: int, *, timeout_s: float = 240.0, interval_s: float = 1.5
    ) -> dict[str, Any]:
        start = time.monotonic()
        while True:
            payload = self.get_task(task_id)
            status = payload.get("status")
            if status == "DONE":
                return payload
            if status == "DEAD":
                raise TaskDeadError(
                    f"任务 {task_id} DEAD（error_code={payload.get('error_code') or 'UNKNOWN'}）"
                )
            if status not in ("PENDING", "RUNNING", "RETRYING"):
                raise AEvalError(f"任务 {task_id} 出现未知状态: {status!r}")
            if time.monotonic() - start > timeout_s:
                raise TaskTimeoutError(f"等待任务 {task_id} DONE 超时（{timeout_s:.0f}s）")
            self._sleep(interval_s)

    def force_scene(self, task_id: int, scene: str, *, max_attempts: int = 6) -> dict[str, Any]:
        """强制场景并回读确认；DONE 后偶发 409 TASK_BUSY 时做有界退避。"""
        payload: Any = None
        for attempt in range(1, max_attempts + 1):
            try:
                payload = self._request(
                    "POST",
                    f"/api/v1/tasks/{task_id}/scene",
                    json_body={"scene": scene},
                    expected=(200, 202),
                )
                break
            except AConflictError as exc:
                if attempt >= max_attempts:
                    raise AEvalError(f"改判持续冲突（已重试 {max_attempts} 次）：{exc}") from None
                self._sleep(min(3.0 * attempt, 15.0))
        detail = self.wait_done(task_id, timeout_s=240.0)
        actual = detail.get("scene")
        if actual != scene:
            raise AEvalError(
                f"场景改判未生效：task={task_id} 期望={scene} 实际={actual!r}"
            )
        return payload if isinstance(payload, dict) else {"task_id": task_id, "scene": actual}