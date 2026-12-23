"""D-427 查询理解评测：规则-only vs 规则+LLM（仅规则未命中）。

用法（在 insight-agent 仓库根目录）：
  .venv\\Scripts\\python.exe eval\\query_plan\\run_eval.py --mode rules
  .venv\\Scripts\\python.exe eval\\query_plan\\run_eval.py --mode hybrid

hybrid 需要 A 内部 token（读取 .env 的 AGENT_INTERNAL_TOKEN；可用环境变量覆盖），
并使用 123 账号的 task 1022 作为查询理解锚点；不会改材料、不会调用回答模型。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.a_client import AInternalClient  # noqa: E402
from app.orchestrator.plan import RunContext  # noqa: E402
from app.orchestrator.steps import StepExecutionMixin  # noqa: E402

DATASET = Path(__file__).resolve().parent / "dataset.jsonl"


class _Log:
    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass


class _Store:
    def __init__(self):
        self.meta = {}

    def set_meta(self, session_id, key, value):
        self.meta[f"{session_id}:{key}"] = value


class _Materials:
    def __init__(self, task_id):
        self.task_id = str(task_id)

    def get_recent(self, *, user_id, limit=50, offset=0):
        return [{
            "task_id": self.task_id,
            "title": "锚点材料",
            "summary": "锚点",
            "created_at": "2026-12-21T01:37:00+08:00",
            "updated_at": "2026-12-21T01:37:00+08:00",
        }]


class _Stub(StepExecutionMixin):
    def __init__(self, client=None, anchor="1022"):
        self.client = client
        self.materials_client = _Materials(anchor)
        self.store = _Store()
        self.log = _Log()

    def _select_relevant(self, ctx, candidates):  # pragma: no cover
        raise AssertionError("评测只跑 QueryPlan，不应进入相关性闸")


def _load_env():
    p = ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key not in os.environ:
            os.environ[key] = value.strip()


def _client():
    _load_env()
    base = os.environ.get("A_BASE_URL", "http://127.0.0.1:8080").replace("http://app:8080", "http://127.0.0.1:8080")
    token = os.environ.get("AGENT_INTERNAL_TOKEN", "").strip()
    if not token:
        raise SystemExit("hybrid 需要 AGENT_INTERNAL_TOKEN（.env 或环境变量）")
    return AInternalClient(base_url=base, token=token, timeout=30.0)


def _rate(hit, total):
    return round(hit / total, 4) if total else 0.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("rules", "hybrid"), required=True)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    records = [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]
    os.environ["AGENT_QUERY_PLAN_MODE"] = args.mode
    client = _client() if args.mode == "hybrid" else None
    stub = _Stub(client=client)
    counters = {"intent": 0, "time": 0, "correction": 0, "scope": 0, "all": 0,
                "rule": 0, "llm": 0, "fallback": 0, "llm_calls": 0, "tokens": 0}
    failures = []
    rows = []
    eligible_count = 0
    context_needed = 0
    for rec in records:
        started = time.perf_counter()
        stub.materials_client = _Materials(rec.get("anchor") or "1022")
        ctx = RunContext(
            session_id="eval-" + rec["id"],
            user_id=str(rec.get("user_id") or 106),
            task_id="",
            goal="ask",
            question=rec["question"],
            material_ids=list(rec.get("selected_ids") or []),
        )
        ctx.history = list(rec.get("history") or [])
        plan = stub._ensure_query_plan(ctx)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        trace = plan.to_trace()
        exp = rec["expected"]
        got = {
            "intent": trace.get("intent"),
            "time_kind": trace.get("time_kind"),
            "is_correction": trace.get("is_correction"),
            "scope_mode": trace.get("scope_mode"),
        }
        allowed_intents = rec.get("acceptable_intents") or [exp.get("intent")]
        allowed_times = rec.get("acceptable_time_kinds")
        if allowed_times is None:
            allowed_times = [exp.get("time_kind")]
        hit = {
            "intent": got["intent"] in allowed_intents,
            "time": got["time_kind"] in allowed_times,
            "correction": got["is_correction"] == exp.get("is_correction"),
            "scope": got["scope_mode"] == exp.get("scope_mode"),
        }
        hit["all"] = all(hit.values())
        needs_context = bool(rec.get("context_needed"))
        if needs_context:
            context_needed += 1
        else:
            eligible_count += 1
            for key in ("intent", "time", "correction", "scope", "all"):
                counters[key] += int(bool(hit[key]))
            counters["rule"] += int(trace.get("source") == "rule")
            counters["llm"] += int(trace.get("source") == "llm")
            counters["fallback"] += int(trace.get("source") == "fallback")
            counters["llm_calls"] += int(getattr(ctx, "llm_calls", 0))
            counters["tokens"] += int(getattr(ctx, "total_tokens", 0))
        row = {"id": rec["id"], "question": rec["question"], "expected": exp, "got": got,
               "hit": hit, "source": trace.get("source"), "time_label": trace.get("time_label"),
               "reason": trace.get("reason"), "note": rec.get("note", ""),
               "context_needed": needs_context, "latency_ms": elapsed_ms,
               "llm_calls": int(getattr(ctx, "llm_calls", 0)),
               "tokens": int(getattr(ctx, "total_tokens", 0)),
               "dataset_source": rec["source"]}
        rows.append(row)
        if not needs_context and not hit["all"]:
            failures.append(row)
    eligible = [r for r in records if not r.get("context_needed")]
    total = len(eligible)
    def bucket(subset):
        n = len(subset)
        if not n:
            return {"total": 0}
        return {
            "total": n,
            "intent_accuracy": _rate(sum(1 for r in subset if r["hit"]["intent"]), n),
            "time_accuracy": _rate(sum(1 for r in subset if r["hit"]["time"]), n),
            "correction_accuracy": _rate(sum(1 for r in subset if r["hit"]["correction"]), n),
            "scope_accuracy": _rate(sum(1 for r in subset if r["hit"]["scope"]), n),
            "all_slot_accuracy": _rate(sum(1 for r in subset if r["hit"]["all"]), n),
            "llm_calls": sum(r["llm_calls"] for r in subset),
            "tokens": sum(r["tokens"] for r in subset),
        }

    eligible_rows = [r for r in rows if not r["context_needed"]]
    latencies = sorted(r["latency_ms"] for r in rows if not r["context_needed"])
    summary = {
        "mode": args.mode,
        "total_records": len(records),
        "total": total,
        "context_needed_excluded": context_needed,
        "real": sum(1 for r in eligible if r["source"] == "real_session"),
        "constructed": sum(1 for r in eligible if r["source"] == "constructed"),
        "metrics": {
            "intent_accuracy": _rate(counters["intent"], total),
            "time_accuracy": _rate(counters["time"], total),
            "correction_accuracy": _rate(counters["correction"], total),
            "scope_accuracy": _rate(counters["scope"], total),
            "all_slot_accuracy": _rate(counters["all"], total),
            "rule_plan_rate": _rate(counters["rule"], total),
            "llm_plan_rate": _rate(counters["llm"], total),
            "fallback_rate": _rate(counters["fallback"], total),
            "llm_calls": counters["llm_calls"],
            "tokens": counters["tokens"],
            "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else 0,
            "p95_latency_ms": latencies[int(0.95 * (len(latencies) - 1))] if latencies else 0,
        },
        "real_metrics": bucket([r for r in eligible_rows if r["dataset_source"] == "real_session"]),
        "constructed_metrics": bucket([r for r in eligible_rows if r["dataset_source"] == "constructed"]),
        "failures": failures,
        "rows": rows,
    }
    out = Path(args.out) if args.out else Path(__file__).resolve().parent / f"report-{args.mode}.json"
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in (
        "mode", "total", "real", "constructed", "context_needed_excluded", "metrics",
        "real_metrics", "constructed_metrics",
    )}, ensure_ascii=False, indent=1))
    print("failures:", len(failures), "->", out)


if __name__ == "__main__":
    main()
