"""MCP：--list 只列 3 个只读工具；tools/call 走同一工具层且不写库。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

from fakes import TwoTaskFakeA

from app.a_client import ATimeoutError
from app.mcp_server import McpServer, tool_specs

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_list(tmp_path: Path, module: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_DB_PATH"] = str(tmp_path / "agent.db")
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("AGENT_INTERNAL_TOKEN", None)
    return subprocess.run(
        [sys.executable, "-m", module, "--list"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def _tool_names(stdout: str) -> list[str]:
    return [line[2:] for line in stdout.splitlines() if line.startswith("- ")]


def test_mcp_list_shows_three_read_only_tools_and_no_write_tool(tmp_path: Path) -> None:
    for module in ("app.mcp", "agent.mcp"):
        result = _run_list(tmp_path, module)
        assert result.returncode == 0, result.stderr
        assert "tools: 3" in result.stdout
        assert _tool_names(result.stdout) == ["get_material", "list_siblings", "get_actions"]
        assert "report_usage" not in result.stdout
        assert "extract_actions" not in result.stdout
        assert "write" not in result.stdout.lower()
        assert not (tmp_path / "agent.db").exists()  # --list 不碰 SQLite


def _call(server: McpServer, name: str, arguments: dict, request_id: int = 1) -> dict:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None
    return response


def _payload(response: dict) -> object:
    result = response["result"]
    assert result["isError"] is False
    return json.loads(result["content"][0]["text"])


def test_mcp_initialize_and_tools_list_are_read_only(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    server = McpServer(TwoTaskFakeA())

    init = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "test"}},
        }
    )
    assert init["result"]["protocolVersion"] == "2024-11-05"
    assert init["result"]["capabilities"] == {"tools": {"listChanged": False}}

    listing = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    specs = listing["result"]["tools"]
    assert [spec["name"] for spec in specs] == ["get_material", "list_siblings", "get_actions"]
    assert all(spec["annotations"]["readOnlyHint"] is True for spec in specs)
    assert not (tmp_path / "agent.db").exists()


def test_mcp_tools_call_reads_material_siblings_and_actions_via_same_tools(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    fake = TwoTaskFakeA()
    server = McpServer(fake)

    material = _payload(_call(server, "get_material", {"task_id": "1", "user_id": "2"}))
    assert material["task"]["status"] == "DONE"
    assert material["result"]["summary"].startswith("第一次周会")
    assert "CROSS_TRANSCRIPT_MARKER" not in json.dumps(material, ensure_ascii=False)

    siblings = _payload(_call(server, "list_siblings", {"task_id": "2", "user_id": "2", "limit": 5}))
    assert isinstance(siblings, list) and len(siblings) == 1
    assert siblings[0]["task_id"] == "1"
    assert [todo["action"] for todo in siblings[0]["todos"]] == ["补发上周纪要", "确认预算"]
    assert all(todo["source_task_id"] == "1" for todo in siblings[0]["todos"])
    assert "已完成的历史事项" not in json.dumps(siblings, ensure_ascii=False)

    actions = _payload(
        _call(server, "get_actions", {"task_id": "2", "user_id": "2", "goal": "action_items"})
    )
    carried = [item for item in actions["action_items"] if item["source_task_id"] == "1"]
    carried_todo = next(item for item in carried if item["what"] == "补发上周纪要")
    assert carried_todo["who"] == "李四"
    assert all(item["what"] != "已完成的历史事项" for item in actions["action_items"])
    # get_actions 走的是同一工具层：get_material ×2 + list_siblings ×2
    assert fake.material_calls == 2
    assert fake.sibling_calls == 2
    assert not (tmp_path / "agent.db").exists()  # MCP 不写 SQLite


def test_mcp_rejects_write_tools_and_unknown_tools() -> None:
    server = McpServer(TwoTaskFakeA())
    for name in ("write_todos", "create_todo", "report_usage"):
        response = _call(server, name, {"task_id": "1", "user_id": "2"})
        assert response["error"]["code"] == -32602
        assert "result" not in response


def test_mcp_maps_tool_exception_to_is_error_without_crashing() -> None:
    class TimeoutClient:
        def get_material(self, task_id, user_id):
            raise ATimeoutError("timed out")

    server = McpServer(TimeoutClient())
    response = _call(server, "get_material", {"task_id": "1", "user_id": "2"})
    result = response["result"]
    assert result["isError"] is True
    payload = json.loads(result["content"][0]["text"])
    assert (payload["status"], payload["error_code"]) == ("failed", "TIMEOUT")


def test_mcp_stdio_serves_one_json_object_per_line() -> None:
    server = McpServer(TwoTaskFakeA())
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "get_material", "arguments": {"task_id": "1", "user_id": "2"}}},
    ]
    stdin = io.StringIO("\n".join(json.dumps(item) for item in requests) + "\n")
    stdout = io.StringIO()

    assert server.serve(stdin, stdout) == 0
    lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(lines) == 3  # notification 不产生响应
    responses = [json.loads(line) for line in lines]
    assert [item["id"] for item in responses] == [1, 2, 3]
    assert responses[0]["result"]["serverInfo"]["name"] == "insight-agent"
    assert len(responses[1]["result"]["tools"]) == 3


def test_mcp_tool_specs_are_all_read_only() -> None:
    specs = tool_specs()
    assert len(specs) == 3
    assert {spec["name"] for spec in specs} == {"get_material", "list_siblings", "get_actions"}
    assert all(spec["annotations"]["readOnlyHint"] is True for spec in specs)