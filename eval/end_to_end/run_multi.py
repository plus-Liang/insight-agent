"""D-427 多材料/多轮/负例端到端冒烟（B 内部会话接口；管理员材料 927/928/930/1016）。

用法：
  .venv\\Scripts\\python.exe eval\\end_to_end\\run_multi.py

读取 insight-agent/.env 的 AGENT_INTERNAL_TOKEN；走 B 的 /api/v1/sessions（服务间鉴权），
不经过 A 公开登录，但实际仍走 B 编排 + A 材料/模型代理 + LLM。会消耗少量额度。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(__file__).resolve().parent / "golden_multi.jsonl"
BASE = os.environ.get("EVAL_B_INTERNAL_URL", "http://127.0.0.1:8090").rstrip("/")


def _env():
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if key not in os.environ:
                os.environ[key] = value.strip()


def _json(response: httpx.Response):
    try:
        return response.json()
    except Exception:
        return {"raw": response.text[:500]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "report-multi.json"))
    args = ap.parse_args()
    _env()
    token = os.environ.get("AGENT_INTERNAL_TOKEN", "").strip()
    if not token:
        raise SystemExit("缺少 AGENT_INTERNAL_TOKEN")
    client = httpx.Client(base_url=BASE, timeout=120.0)
    records = [json.loads(line) for line in DATA.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = []
    for rec in records:
        conversation = f"eval-multi-{rec['id']}-{time.time_ns()}"
        headers = {"X-Agent-Token": token, "X-User-Id": str(rec["user_id"])}
        for turn_no, turn in enumerate(rec["turns"], 1):
            body = {"user_id": rec["user_id"], "question": turn["question"], "conversation_id": conversation}
            if rec.get("material_ids"):
                body["material_ids"] = rec["material_ids"]
            started = time.perf_counter()
            created = client.post("/api/v1/sessions", headers=headers, json=body)
            cj = _json(created)
            if created.status_code not in (200, 202) or not cj.get("session_id"):
                rows.append({"id": rec["id"], "turn": turn_no, "question": turn["question"],
                             "error": cj, "status": created.status_code})
                continue
            sid = cj["session_id"]
            payload = cj
            deadline = time.time() + 180
            while payload.get("status") in ("queued", "running") and time.time() < deadline:
                time.sleep(0.7)
                payload = _json(client.get(f"/api/v1/sessions/{sid}", headers=headers))
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            artifact = payload.get("artifact") or {}
            summary = str(artifact.get("summary") or "")
            source_ids = []
            for value in (payload.get("source_task_ids") or []):
                if str(value).isdigit():
                    source_ids.append(int(value))
            for source in artifact.get("sources") or []:
                if isinstance(source, dict) and str(source.get("task_id") or "").isdigit():
                    source_ids.append(int(source["task_id"]))
            expected = set(turn.get("expected_ids") or [])
            source_hit = bool(expected & set(source_ids)) if expected else None
            keyword_hit = any(word in summary for word in (turn.get("keywords") or []))
            negative = bool(turn.get("negative"))
            quote_present = any(
                isinstance(source, dict) and bool(source.get("quote"))
                for source in (artifact.get("sources") or [])
            )
            rows.append({
                "id": rec["id"], "turn": turn_no, "question": turn["question"],
                "status": payload.get("status"), "error_code": payload.get("error_code"),
                "latency_ms": elapsed, "summary": summary,
                "expected_ids": sorted(expected), "source_task_ids": source_ids,
                "source_hit": source_hit, "keyword_hit": keyword_hit,
                "refusal_hit": keyword_hit if negative else None,
                "negative": negative, "quote_present": quote_present,
                "query_plan": payload.get("query_plan"), "stats": payload.get("stats"),
                "note": turn.get("note", ""),
            })
    ok = [r for r in rows if r.get("status") == "succeeded"]
    positive = [r for r in ok if not r.get("negative")]
    negative = [r for r in ok if r.get("negative")]
    with_source = [r for r in positive if r.get("source_hit") is not None]
    summary = {
        "conversations": len(records), "turns": len(rows), "succeeded": len(ok),
        "source_hit_rate": round(sum(1 for r in with_source if r["source_hit"]) / len(with_source), 4) if with_source else 0,
        "keyword_hit_rate": round(sum(1 for r in positive if r["keyword_hit"]) / len(positive), 4) if positive else 0,
        "refusal_success_rate": round(sum(1 for r in negative if r["refusal_hit"]) / len(negative), 4) if negative else 0,
        "quote_present_rate": round(sum(1 for r in ok if r["quote_present"]) / len(ok), 4) if ok else 0,
        "avg_latency_ms": round(sum(r["latency_ms"] for r in ok) / len(ok), 1) if ok else 0,
        "rows": rows,
    }
    Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in (
        "conversations", "turns", "succeeded", "source_hit_rate", "keyword_hit_rate",
        "refusal_success_rate", "quote_present_rate", "avg_latency_ms",
    )}, ensure_ascii=False, indent=1))
    for r in rows:
        print(r["id"], f"t{r.get('turn')}", r.get("status"), "src", r.get("source_hit"),
              "kw", r.get("keyword_hit"), "refuse", r.get("refusal_hit"),
              "quote", r.get("quote_present"), "|", str(r.get("summary", r.get("error", "")))[:150])


if __name__ == "__main__":
    main()
