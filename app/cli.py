"""B 服务 CLI：``python -m app.cli run --task <id> --goal <goal>``。

行为（P5-C4 写死）：
- 成功：stdout 打印 ``succeeded`` + ``session_id`` + 产物 JSON，exit 0；
- 同一 ``(user,task,goal)`` 第二次：打印同一 ``session_id``、``reused: true``、
  ``llm_calls`` 不变（不新增 A chat 调用）；
- 失败：打印 ``failed`` + ``error_code`` + 固定原因，exit 1；
- 日志全部走 stderr 的单行 JSON，不打印 token / 正文 / 完整提示词。

``--fake-a`` 只用于本地自测（A 主栈未部署 C1/C2 时验证全链路），生产不要使用。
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
from app.orchestrator.session_contract import GOAL_ASK, material_key, parse_material_ids
from app.orchestrator.store import Store
from app.retrieval import MaterialsClient

FAKE_SCENARIOS = (
    "ok",
    "schema_invalid",
    "tool_failed",
    "no_source",
    "cross_material",
    "siblings_failed",
    "material_timeout",
    "siblings_timeout",
    "chat_timeout",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="insight-agent CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run one orchestration session")
    run.add_argument("--task", required=True, help="A task id (numeric for the real A API)")
    run.add_argument("--goal", required=True, choices=GOALS)
    run.add_argument("--user", default=os.environ.get("AGENT_USER_ID", "1"))
    run.add_argument(
        "--materials",
        default=None,
        help="多选材料（逗号分隔 2-5 个 task id）；给了就走 P0 多选链路（goal=ask）",
    )
    run.add_argument(
        "--question", default=None, help="多选链路的问题（≤500 字），与 --materials 一起用"
    )
    run.add_argument(
        "--conversation-id",
        default=None,
        help="D-376 会话 id：同一 id 下的多次提问共享短记忆（最近 8 轮，材料默认沿用上一轮）",
    )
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
    """P6-C2：真 A 模式才创建材料检索客户端；fake-a / 关闭检索时返回 None。"""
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
    retrieval_enabled = settings.agent_retrieval_enabled and args.fake_a is None
    orchestrator = Orchestrator(
        Store(settings.agent_db_path),
        client,
        materials_client=materials_client,
        retrieval_enabled=retrieval_enabled,
    )
    try:
        if args.materials or (args.conversation_id and args.question):
            result = _run_multi(orchestrator, args)
        else:
            result = orchestrator.run(
                user_id=str(args.user),
                task_id=str(args.task),
                goal=args.goal,
                conversation_id=args.conversation_id,
            )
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


def _run_multi(orchestrator: Orchestrator, args: argparse.Namespace):
    """P0 多选链路（goal=ask）：材料列表 + 问题落会话再执行——与 Agent 页"多选材料后提问"同一条路。

    评测的「跨材料」样本必须走这里：单任务 + related 检索带不出题目里的另一份材料。
    """
    raw_materials = args.materials
    if not raw_materials and args.conversation_id:
        # D-376：同一会话里追问没重选材料 → 沿用上一轮选中的材料
        raw_materials = _latest_materials(orchestrator, str(args.conversation_id))
        if raw_materials:
            print(f"reuse materials: {raw_materials}", flush=True)
    if not raw_materials:
        raise ConfigError("--materials 至少 2 个 task id（或同一会话里先选过一次）")
    ids = [int(part) for part in re.split(r"[,\s]+", str(raw_materials).strip()) if part]
    if len(ids) < 2:
        raise ConfigError("--materials 至少 2 个 task id")
    question = (args.question or "").strip()
    if not question:
        raise ConfigError("--materials 需要配合 --question")
    store = orchestrator.store
    store.init()
    session_id = uuid.uuid4().hex
    key = material_key(ids, question)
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
    return orchestrator.execute_session(session_id)


def _latest_materials(orchestrator: Orchestrator, conversation_id: str) -> str:
    """取同一会话最近一次用到的材料 id（逗号串）；没有则空串。"""
    store = orchestrator.store
    for session in store.recent_conversation_sessions(conversation_id, limit=8):
        ids = parse_material_ids(session.get("task_id"))
        if ids:
            return ",".join(str(value) for value in ids)
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
