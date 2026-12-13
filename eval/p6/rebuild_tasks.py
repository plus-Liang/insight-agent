"""P6-C3：把 P5 的 50 条材料重建成 P6 评测任务（task_id 重映射）。

默认 dry-run，只打印计划；加 ``--allow-create`` 才会真的在 A 隔离栈建任务。
流程：逐材料 PASTE（transcript 原文）→ 等 DONE → 强制 scene → 回读 → 旧 visible
task_id 映射到新 task_id → 改写 expected.source_task_id → 写 p6 数据集。

输出只含新 task_id 与材料；``expected`` 除 ``source_task_id`` 外逐字段不变。
``transcript`` 默认保留供重建/审计，可用 ``--strip-transcripts`` 去掉；
无论是否保留，评测方都只能用 ``task_id``，不得把 transcript 送进 B 上下文。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from eval.p6.a_client import (
    AEvalError,
    APublicClient,
    TaskDeadError,
    TaskTimeoutError,
    validate_base_url,
)
from eval.p6.dataset import (
    DATASET_NAME,
    RebuildError,
    atomic_write_json,
    build_sample_plans,
    load_visible,
    mapping_payload,
    read_json,
    rewrite_expected,
    sha256_file,
)

DEFAULT_SET = Path(r"D:\new\artifacts\P5-C7\p5-50.json")
DEFAULT_VISIBLE = Path(r"D:\new\artifacts\P5-C7\p5-50-visible.json")
DEFAULT_OUT = Path(r"D:\new\artifacts\P6-C3\p6-50.json")


def run_rebuild(
    plans: list[dict[str, Any]],
    *,
    client: APublicClient,
    out: Path,
    mapping_out: Path,
    source_sha256: str,
    allow_reused: bool = False,
    strip_transcripts: bool = False,
    wait_timeout: float = 240.0,
    log: Any = print,
) -> dict[str, Any]:
    """逐样本建任务、强制 scene、映射并写输出；任何异常都不写半截输出。"""
    old_to_new: dict[int, int] = {}
    seen_new: set[int] = set()
    samples_out: list[dict[str, Any]] = []
    for plan in plans:
        sample = plan["sample"]
        sid = sample["id"]
        new_ids: dict[str, int] = {}
        for material in sample["materials"]:
            key = material["task_key"]
            text = material["transcript"]
            created = client.create_paste_task(text)
            task_id = created["task_id"]
            reused = bool(created.get("reused"))
            if reused and not allow_reused:
                raise RebuildError(
                    f"{sid}/{key} 建任务命中幂等复用（task_id={task_id}）；"
                    "如确认是同一重建流程的续跑，请加 --allow-reused"
                )
            if task_id in seen_new:
                raise RebuildError(f"{sid}/{key} 返回重复 task_id={task_id}")
            detail = client.wait_done(task_id, timeout_s=wait_timeout)
            got = detail.get("transcript")
            if not isinstance(got, str) or got.strip() != text.strip():
                raise RebuildError(
                    f"{sid}/{key} 回读 transcript 与材料不一致（task_id={task_id}）"
                )
            scene = material.get("scene") or sample["scene"]
            client.force_scene(task_id, scene)
            old_id = plan["old_ids"][key]
            old_to_new[old_id] = task_id
            new_ids[key] = task_id
            seen_new.add(task_id)
            log(
                f"[{sid}/{key}] old={old_id} -> new={task_id} "
                f"scene={scene} reused={reused}"
            )
        expected_out = rewrite_expected(
            sample["expected"],
            new_ids=new_ids,
            old_to_new=old_to_new,
            current_key=plan["current_key"],
        )
        materials_out = []
        for material in sample["materials"]:
            key = material["task_key"]
            item = {
                "task_key": key,
                "task_id": new_ids[key],
                "title": material.get("title", ""),
            }
            if not strip_transcripts:
                item["transcript"] = material["transcript"]
            materials_out.append(item)
        samples_out.append(
            {
                "id": sid,
                "scene": sample["scene"],
                "goal": sample.get("goal"),
                "materials": materials_out,
                "expected": expected_out,
            }
        )
    payload = {
        "dataset": DATASET_NAME,
        "version": 1,
        "frozen": True,
        "reviewed": True,
        "source_sha256": source_sha256,
        "samples": samples_out,
    }
    atomic_write_json(out, payload)
    atomic_write_json(
        mapping_out,
        mapping_payload(
            old_to_new, source_sha256=source_sha256, base_url=str(client.base_url)
        ),
    )
    return payload


def dry_run(plans: list[dict[str, Any]], *, base_url: str, out: Path) -> None:
    total = sum(len(p["sample"]["materials"]) for p in plans)
    print(f"[dry-run] base_url={base_url} out={out}")
    print(f"[dry-run] samples={len(plans)} tasks={total}")
    for plan in plans:
        sample = plan["sample"]
        for material in sample["materials"]:
            key = material["task_key"]
            print(
                f"[dry-run] {sample['id']}/{key} old={plan['old_ids'][key]} "
                f"scene={material.get('scene') or sample['scene']} "
                f"title={material.get('title', '')[:30]}"
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="P6-C3：P5 材料重建为 P6 评测任务（默认 dry-run）"
    )
    parser.add_argument("--base-url", required=True, help="只允许 http://127.0.0.1:18117")
    parser.add_argument("--token", default=os.environ.get("API_TOKEN", ""), help="A API_TOKEN")
    parser.add_argument("--set", dest="set_path", type=Path, default=DEFAULT_SET)
    parser.add_argument("--visible", dest="visible_path", type=Path, default=DEFAULT_VISIBLE)
    parser.add_argument("--out", dest="out_path", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--mapping-out", type=Path, default=None)
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 条样本（冒烟）")
    parser.add_argument("--offset", type=int, default=0, help="跳过前 N 条样本（冒烟）")
    parser.add_argument("--allow-create", action="store_true", help="真正创建任务（默认 dry-run）")
    parser.add_argument(
        "--allow-reused", action="store_true", help="允许幂等复用（仅用于同一流程续跑）"
    )
    parser.add_argument("--strip-transcripts", action="store_true", help="输出不保留 transcript")
    parser.add_argument("--force", action="store_true", help="允许覆盖已存在的输出文件")
    parser.add_argument("--wait-timeout", type=float, default=240.0, help="单任务 DONE 超时秒")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        base_url = validate_base_url(args.base_url)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.limit is not None and args.limit < 1:
        print("ERROR: --limit 必须 >= 1", file=sys.stderr)
        return 2
    try:
        dataset = read_json(args.set_path)
        visible = load_visible(read_json(args.visible_path))
        plans = build_sample_plans(
            dataset, visible, limit=args.limit, offset=args.offset
        )
    except RebuildError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if not args.allow_create:
        dry_run(plans, base_url=base_url, out=args.out_path)
        return 0
    if not args.token:
        print("ERROR: --allow-create 需要 --token 或环境变量 API_TOKEN", file=sys.stderr)
        return 2
    if args.out_path.exists() and not args.force:
        print(f"ERROR: 输出已存在：{args.out_path}（加 --force 覆盖）", file=sys.stderr)
        return 2
    mapping_out = args.mapping_out or args.out_path.with_name(
        f"{args.out_path.stem}-mapping.json"
    )
    source_sha256 = sha256_file(args.set_path)
    client = APublicClient(base_url, args.token)
    try:
        payload = run_rebuild(
            plans,
            client=client,
            out=args.out_path,
            mapping_out=mapping_out,
            source_sha256=source_sha256,
            allow_reused=args.allow_reused,
            strip_transcripts=args.strip_transcripts,
            wait_timeout=args.wait_timeout,
        )
    except (RebuildError, AEvalError, TaskDeadError, TaskTimeoutError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    print(
        f"OK samples={len(payload['samples'])} tasks="
        f"{sum(len(s['materials']) for s in payload['samples'])} out={args.out_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())