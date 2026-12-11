"""P6-C3b judge 的 docker 桥：宿主机 harness 借 A 容器的网络命名空间调 internal chat。

A 隔离栈对 internal 接口做了来源网段校验（``AGENT_ALLOWED_CIDRS``），宿主机直连
18117 会被 403。这里复用一个短生命周期 helper 容器：
``docker run --network container:<A 容器> ... sleep infinity``，
judge 每次 ``docker exec -i <helper> python -c <script>`` 发一次 POST，
来源即 127.0.0.1（命中 A 的允许网段）。

- 不修改 A 的配置/容器；helper 只共享网络命名空间，退出即删（``--rm``）；
- token 只经子进程环境继承（``-e AGENT_INTERNAL_TOKEN``），不拼进 argv/日志；
- 失败抛 :class:`JudgeBridgeError`，消息不含 token 与 prompt 正文。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from typing import Any

from eval.p6.semantic import ChatReply, JUDGE_MAX_TOKENS, JUDGE_TEMPERATURE, JudgeError

DEFAULT_IMAGE = "insight-agent:0.1.0"
DEFAULT_A_CONTAINER = "mn-p6c3-app-1"
CHAT_PATH = "/api/v1/internal/agent/chat"

_EXEC_SCRIPT = r"""
import json, os, sys, urllib.error, urllib.request
payload = json.load(sys.stdin)
body = json.dumps({
    "user_id": int(payload["user_id"]),
    "task_id": int(payload["task_id"]),
    "messages": payload["messages"],
    "max_tokens": int(payload["max_tokens"]),
    "temperature": float(payload["temperature"]),
}).encode("utf-8")
request = urllib.request.Request(
    "http://127.0.0.1:8080" + payload["path"],
    data=body,
    method="POST",
    headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Agent-Token": os.environ["AGENT_INTERNAL_TOKEN"],
        "X-User-Id": str(payload["user_id"]),
    },
)
try:
    response = urllib.request.urlopen(request, timeout=float(payload["timeout"]))
    print(json.dumps({"status": response.status, "body": json.loads(response.read().decode("utf-8"))}, ensure_ascii=False))
except urllib.error.HTTPError as exc:
    detail = exc.read().decode("utf-8", "replace")[:300]
    print(json.dumps({"status": exc.code, "body": detail}, ensure_ascii=False))
"""


class JudgeBridgeError(RuntimeError):
    """helper 容器起不来（docker 不可用/镜像缺失/A 容器不存在）。"""


@dataclass(frozen=True)
class BridgeConfig:
    image: str = DEFAULT_IMAGE
    a_container: str = DEFAULT_A_CONTAINER
    user_id: int = 1
    timeout_s: float = 60.0
    start_timeout_s: float = 20.0


def _run(argv: list[str], *, env: dict[str, str] | None = None, input_text: str | None = None,
         timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=env,
        input=input_text,
    )


def start_bridge(config: BridgeConfig, token: str) -> str:
    """启动 helper 容器并等待可 exec；返回容器名（调用方负责 stop）。"""
    if not token.strip():
        raise JudgeBridgeError("judge bridge 需要 AGENT_INTERNAL_TOKEN")
    name = f"p6-eval-judge-{os.getpid()}"
    env = os.environ.copy()
    env["AGENT_INTERNAL_TOKEN"] = token.strip()
    _run(["docker", "rm", "-f", name], env=env, timeout=20)
    started = _run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "--network",
            f"container:{config.a_container}",
            "-e",
            "AGENT_INTERNAL_TOKEN",
            config.image,
            "sleep",
            "infinity",
        ],
        env=env,
        timeout=60,
    )
    if started.returncode != 0:
        tail = (started.stderr or "").strip().splitlines()[-1:] or [""]
        raise JudgeBridgeError(f"helper 容器启动失败：{tail[0][:200]}")
    deadline = time.monotonic() + config.start_timeout_s
    while time.monotonic() < deadline:
        probe = _run(
            ["docker", "exec", name, "python", "-c", "print('ok')"], env=env, timeout=15
        )
        if probe.returncode == 0 and "ok" in (probe.stdout or ""):
            return name
        time.sleep(0.5)
    stop_bridge(name)
    raise JudgeBridgeError("helper 容器在限定时间内不可 exec")


def stop_bridge(name: str) -> None:
    _run(["docker", "rm", "-f", name], timeout=30)


class DockerExecChatClient:
    """``chat`` 接口与 :class:`eval.p6.semantic.InternalChatClient` 一致，走 helper 容器。"""

    def __init__(self, container: str, *, user_id: int = 1, timeout_s: float = 60.0) -> None:
        self.container = container
        self.user_id = user_id
        self.timeout_s = timeout_s
        self._closed = False

    def close(self) -> None:
        self._closed = True

    def chat(
        self,
        *,
        task_id: int,
        messages: list[dict[str, str]],
        max_tokens: int = JUDGE_MAX_TOKENS,
        temperature: float = JUDGE_TEMPERATURE,
    ) -> ChatReply:
        payload = {
            "path": CHAT_PATH,
            "user_id": self.user_id,
            "task_id": task_id,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "timeout": self.timeout_s,
        }
        completed = _run(
            ["docker", "exec", "-i", self.container, "python", "-c", _EXEC_SCRIPT],
            input_text=json.dumps(payload, ensure_ascii=False),
            timeout=self.timeout_s + 20,
        )
        if completed.returncode != 0:
            tail = (completed.stderr or "").strip().splitlines()[-1:] or [""]
            raise JudgeError(f"judge bridge 执行失败：{tail[0][:160]}")
        line = (completed.stdout or "").strip().splitlines()[-1:] or [""]
        try:
            result = json.loads(line[0])
        except ValueError:
            raise JudgeError("judge bridge 返回非 JSON") from None
        status = result.get("status")
        if status != 200:
            body = result.get("body")
            code = body.get("code") if isinstance(body, dict) else ""
            raise JudgeError(f"judge 返回 HTTP {status} code={code}")
        body = result.get("body")
        if not isinstance(body, dict) or not isinstance(body.get("content"), str):
            raise JudgeError("judge 响应缺少 content")
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        return ChatReply(
            content=body["content"],
            model=str(body.get("model") or ""),
            prompt_tokens=_usage_int(usage.get("prompt_tokens")),
            completion_tokens=_usage_int(usage.get("completion_tokens")),
        )


def _usage_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value