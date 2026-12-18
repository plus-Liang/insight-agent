"""B 服务 CLI：``python -m app.cli run --question <问题> [--materials 951,952]``。

只服务「问材料（ask）」：

- ``--question``：必填，自由问题（≤500 字）；
- ``--materials``：可选的 1..5 个 task id（逗号分隔）；不给则按问题自动检索候选材料；
- ``--conversation-id``：同一 id 下的多次提问共享短记忆，追问可沿用上一轮材料。

行为（P5-C4 写死）：
- 成功：stdout 打印 ``succeeded`` + ``session_id`` + 产物 JSON，exit 0；
- 同一幂等键第二次：打印同一 ``session_id``、``reused: true``、``llm_calls`` 不变；
- 失败：打印 ``failed`` + ``error_code`` + 固定原因，exit 1；
- 日志全部走 stderr 的单行 JSON，不打印 token / 正文 / 完整提示词。

``--fake-a`` 只用于本地自测（A 主栈未部署时验证全链路），生产不要使用。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from typing import Sequence

from app.a_client import DEFAULT_TIMEOUT_S, AInternalClient
from app.config import ConfigError, get_settings, require_a_base_url, require_internal_token
from app.log import configure_logging, get_logger
from app.orchestrator.fake_a import FakeAClient
from app.orchestrator.prompts import GOALS
from app.orchestrator.runner import Orchestrator
from app.orchestrator.session_contract import (
    GOAL_ASK,
    auto_key,
    material_key,
    parse_material_ids,
)
from app.orchestrator.store import Store
from app.retrieval import MaterialsClient

FAKE_SCENARIOS = (
    "ok",
    "schema_invalid",
    "tool_failed",
    "material_failed",
    "material_timeout",
    "task_not_done",
    "chat_timeout",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="insight-agent CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run one ask session")
    run.add_argument("--goal", required=True, choices=GOALS)
    run.add_argument("--question", required=True, help="自由问题（≤500 字）")
    run.add_argument(
        "--materials",
        default=None,
        help="选中的材料（逗号分隔 1-5 个 task id）；不给则按问题自动检索",
    )
    run.add_argument(
        "--conversation-id",
        default=None,
        help="D-376 会话 id：同一 id 下的多次提问共享短记忆（最近 8 轮，材料默认沿用上一轮）",
    )
    run.add_argument("--user", default=os.environ.get("AGENT_USER_ID", "1"))
    run.add_argument(
        "--fake-a",
        nargs="?",
        const="ok",
        choices=FAKE_SCENARIOS,
        default=None,
        help="dev/test only: use the deterministic fake A client",
    )
    return parser


def _make_client(args: argparse.Namespace) -> AInternalClient | FakeAClient:
    if args.fake_a:
        return FakeAClient(scenario=args.fake_a)
    settings = get_settings()
    return AInternalClient(
        require_a_base_url(settings),
        require_internal_token(settings),
        timeout=DEFAULT_TIMEOUT_S,
    )


def _make_materials_client(args: argparse.Namespace, settings) -> MaterialsClient | None:
    """自动检索才需要材料客户端；fake-a / 关闭检索时返回 None。"""
    if args.fake_a or not settings.agent_retrieval_enabled:
        return None
    return MaterialsClient(
        require_a_base_url(settings),
        require_internal_token(settings),
    )


def _print_result(result) -> int:
    print(result.status)
    print(f"session_id: {result.session_id}")
    print(f"reused: {'true' if result.reused else 'false'}")
    print(f"llm_calls: {result.llm_calls}")
    if result.status == "succeeded":
        print("artifact:")
        print(json.dumps(result.artifact, ensure_ascii=False, indent=2))
        return 0
    print(f"error_code: {result.error_code}")
    print(f"reason: {result.reason}")
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(os.environ.get("AGENT_LOG_LEVEL", "INFO"), stream=sys.stderr)
    log = get_logger("cli")
    settings = get_settings()
    client = None
    materials_client = None
    try:
        client = _make_client(args)
        materials_client = _make_materials_client(args, settings)
    except ConfigError as exc:
        if client is not None:
            client.close()
        print("failed")
        print(f"reason: {exc}")
        return 1
    orchestrator = Orchestrator(
        Store(settings.agent_db_path),
        client,
        materials_client=materials_client,
    )
    try:
        result = _run_ask(orchestrator, args)
    except Exception as exc:  # 防御：CLI 不把 traceback/内容打到 stdout
        log.error("cli_run_failed", extra={"error_type": type(exc).__name__})
        print("failed")
        print(f"reason: {type(exc).__name__}")
        return 1
    finally:
        client.close()
        if materials_client is not None:
            materials_client.close()
    return _print_result(result)


def _parse_material_ids(raw: str | None) -> list[int]:
    if not raw:
        return []
    ids = [int(part) for part in re.split(r"[,\s]+", str(raw).strip()) if part]
    return ids


def _latest_materials(orchestrator: Orchestrator, conversation_id: str) -> list[int]:
    """取同一会话最近一次用到的材料 id；没有则空列表。"""
    store = orchestrator.store
    for session in store.recent_conversation_sessions(conversation_id, limit=8):
        ids = parse_material_ids(session.get("task_id"))
        if ids:
            return ids
    return []


def _run_ask(orchestrator: Orchestrator, args: argparse.Namespace):
    """「问材料」唯一链路：问题 + 可选材料 → 建会话 → 执行。"""
    question = (args.question or "").strip()
    if not question:
        raise ConfigError("--question 必填")
    ids = _parse_material_ids(args.materials)
    if not ids and args.conversation_id:
        # D-376：同一会话里追问没重选材料 → 沿用上一轮选中的材料
        ids = _latest_materials(orchestrator, str(args.conversation_id))
        if ids:
            print(f"reuse materials: {','.join(str(value) for value in ids)}", flush=True)
    if len(ids) > 5:
        raise ConfigError("--materials 最多 5 个 task id")

    store = orchestrator.store
    store.init()
    key = material_key(ids, question) if ids else auto_key(question)
    session_id = uuid.uuid4().hex
    _, created = store.create_session(session_id, str(args.user), key, GOAL_ASK)
    if not created:
        # 同一材料 + 同一问题重复问：复用已有会话（幂等），不再新建
        existing = store.find_by_key(str(args.user), key, GOAL_ASK)
        if existing is None:  # pragma: no cover - 插入被忽略但查不到，属存储异常
            raise ConfigError("会话创建失败")
        if args.conversation_id:
            store.set_meta(existing["id"], "conversation_id", str(args.conversation_id))
        return orchestrator.execute_session(existing["id"])
    if args.conversation_id:
        store.set_meta(session_id, "conversation_id", str(args.conversation_id))
    store.set_meta(session_id, "question", question)
    if ids:
        store.set_meta(session_id, "material_ids", json.dumps([str(value) for value in ids]))
    return orchestrator.execute_session(session_id)


if __name__ == "__main__":
    raise SystemExit(main())