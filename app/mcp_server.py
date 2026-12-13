"""最小 MCP stdio server：只暴露 3 个**只读**工具。

- ``get_material`` / ``list_siblings`` / ``get_actions`` 走 ``app.tools`` 同一层实现；
- 只实现 ``initialize`` / ``tools/list`` / ``tools/call``（外加 ``ping``）；
- **不监听端口、不写 SQLite、不暴露任何写工具**（写回 A 的 todos 属 C6）；
- stdout 只输出 JSON-RPC 单行，日志一律走 stderr。

``python -m app.mcp --list`` 只列工具，不构造 A 客户端、不要求 token。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, TextIO

from app import __version__
from app.a_client import DEFAULT_TIMEOUT_S, AInternalClient
from app.config import ConfigError, get_settings, require_a_base_url, require_internal_token
from app.log import configure_logging, get_logger
from app.tools.actions import ExtractActionsTool
from app.tools.material import GetMaterialTool
from app.tools.siblings import ListSiblingsTool

PROTOCOL_VERSION = "2024-11-05"
READ_ONLY_TOOL_NAMES = ("get_material", "list_siblings", "get_actions")

_STR = {"type": "string"}


class InvalidParamsError(ValueError):
    """JSON-RPC -32602：参数缺失/类型错。"""


def tool_specs() -> list[dict[str, Any]]:
    """MCP tools/list 的固定清单：只有 3 个只读工具。"""
    return [
        {
            "name": "get_material",
            "description": "Read one A task's structured material (task + result; no transcript).",
            "inputSchema": {
                "type": "object",
                "properties": {"task_id": _STR, "user_id": _STR},
                "required": ["task_id", "user_id"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "list_siblings",
            "description": "List up to 5 same-tag materials with summaries and unfinished todos only.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": _STR,
                    "user_id": _STR,
                    "limit": {"type": "integer", "minimum": 1, "maximum": 5, "default": 5},
                },
                "required": ["task_id", "user_id"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "get_actions",
            "description": "Extract schema-validated action items via A's internal LLM proxy (read-only).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": _STR,
                    "user_id": _STR,
                    "goal": {
                        "type": "string",
                        "enum": ["action_items", "weekly", "study_plan"],
                        "default": "action_items",
                    },
                },
                "required": ["task_id", "user_id"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True},
        },
    ]


def list_tools_text() -> str:
    specs = tool_specs()
    lines = ["insight-agent MCP (stdio, read-only)", f"tools: {len(specs)}"]
    lines.extend(f"- {spec['name']}" for spec in specs)
    return "\n".join(lines)


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _text_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": is_error,
    }


def _failure(exc: BaseException) -> dict[str, Any]:
    code = "TIMEOUT" if getattr(exc, "code", None) == "TIMEOUT" else "TOOL_FAILED"
    return _text_result({"status": "failed", "error_code": code}, is_error=True)


def _required(arguments: dict[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, (str, int)) or isinstance(value, bool) or not str(value).strip():
        raise InvalidParamsError(f"missing or invalid argument: {name}")
    return str(value).strip()


class McpServer:
    """协议处理与工具分发；``client`` 可注入（测试用 fake A）。"""

    def __init__(self, client: Any, *, server_name: str = "insight-agent") -> None:
        self.client = client
        self.server_name = server_name
        self.get_material = GetMaterialTool(client)
        self.list_siblings = ListSiblingsTool(client)
        self.extract_actions = ExtractActionsTool(client)
        self.log = get_logger("mcp")

    # ---------------- JSON-RPC ----------------

    def handle(self, request: Any) -> dict[str, Any] | None:
        if not isinstance(request, dict):
            return _error(None, -32600, "invalid request")
        request_id = request.get("id")
        is_notification = "id" not in request
        method = request.get("method")
        params = request.get("params") if isinstance(request.get("params"), dict) else {}

        if method == "initialize":
            result: Any = {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.server_name, "version": __version__},
            }
        elif method in ("notifications/initialized", "initialized"):
            return None
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tool_specs()}
        elif method == "tools/call":
            return self._tools_call(request_id, params)
        else:
            return None if is_notification else _error(request_id, -32601, "method not found")

        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _tools_call(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or name not in READ_ONLY_TOOL_NAMES:
            return _error(request_id, -32602, "unknown tool")
        if not isinstance(arguments, dict):
            return _error(request_id, -32602, "arguments must be an object")
        try:
            payload = self._dispatch(name, arguments)
        except InvalidParamsError:
            return _error(request_id, -32602, "invalid arguments")
        except Exception as exc:  # 工具超时/异常：返回 isError，不让进程退出、不吞错
            self.log.warning("mcp_tool_failed", extra={"tool": name, "error_type": type(exc).__name__})
            return {"jsonrpc": "2.0", "id": request_id, "result": _failure(exc)}
        return {"jsonrpc": "2.0", "id": request_id, "result": _text_result(payload)}

    def _dispatch(self, name: str, arguments: dict[str, Any]) -> Any:
        task_id = _required(arguments, "task_id")
        user_id = _required(arguments, "user_id")
        if name == "get_material":
            return self.get_material.run(task_id, user_id)
        if name == "list_siblings":
            limit = arguments.get("limit", 5)
            if not isinstance(limit, int) or isinstance(limit, bool):
                raise InvalidParamsError("limit must be an integer")
            return self.list_siblings.run(task_id, user_id, limit=limit)
        goal = arguments.get("goal", "action_items")
        if not isinstance(goal, str):
            raise InvalidParamsError("goal must be a string")
        material = self.get_material.run(task_id, user_id)
        siblings = self.list_siblings.run(task_id, user_id, limit=5)
        result = self.extract_actions.run(material, siblings, goal, user_id=user_id)
        return result.artifact

    # ---------------- stdio transport ----------------

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
        source = stdin or sys.stdin
        sink = stdout or sys.stdout
        for line in source:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except ValueError:
                response: dict[str, Any] | None = _error(None, -32700, "parse error")
            else:
                response = self.handle(request)
            if response is not None:
                sink.write(json.dumps(response, ensure_ascii=False) + "\n")
                sink.flush()
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.mcp", description="insight-agent MCP (stdio)")
    parser.add_argument("--list", action="store_true", help="list the read-only MCP tools and exit")
    args = parser.parse_args(argv)

    if args.list:
        print(list_tools_text())
        return 0

    configure_logging(os.environ.get("AGENT_LOG_LEVEL", "INFO"), stream=sys.stderr)
    try:
        settings = get_settings()
        client = AInternalClient(
            require_a_base_url(settings),
            require_internal_token(settings),
            timeout=DEFAULT_TIMEOUT_S,
        )
    except ConfigError as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 1
    try:
        return McpServer(client).serve()
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())