"""D-427 端到端金标小样本：选中/自动检索 1022 → 回答 → 引用。

用法：
  set EVAL_USERNAME / EVAL_PASSWORD（或复用当前测试账号）
  .venv\\Scripts\\python.exe eval\\end_to_end\\run_eval.py

只做小样本冒烟，不是统计显著的检索/回答评测；指标为规则化检查，需人工复核摘要。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(__file__).resolve().parent / "golden.jsonl"
BASE = os.environ.get("EVAL_BASE_URL", "http://127.0.0.1:8080").rstrip("/")


def _json(response: httpx.Response):
    try:
        return response.json()
    except Exception:
        return {"raw": response.text[:500]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "report.json"))
    args = ap.parse_args()
    user = os.environ.get("EVAL_USERNAME", "")
    password = os.environ.get("EVAL_PASSWORD", "")
    if not user or not password:
        raise SystemExit("需要 EVAL_USERNAME / EVAL_PASSWORD")
    client = httpx.Client(base_url=BASE, timeout=120.0)
    login = client.post("/api/v1/auth/login", json={"username": user, "password": password})
    if login.status_code != 200:
        raise SystemExit(f"login failed: {login.status_code}")
    token = _json(login).get("token")
    if not token:
        raise SystemExit("login returned no token")
    headers = {"Authorization": "Bearer " + token}
    records = [json.loads(line) for line in DATA.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = []
    for rec in records:
        body = {"question": rec["question"], "conversation_id": f"e2e-{rec['id']}-{time.time_ns()}"}
        if rec.get("material_ids"):
            body["material_ids"] = rec["material_ids"]
        started = time.perf_counter()
        created = client.post("/api/v1/agent/sessions", headers=headers, json=body)
        created_json = _json(created)
        if created.status_code not in (200, 202) or not created_json.get("session_id"):
            rows.append({"id": rec["id"], "question": rec["question"], "error": created_json,
                         "status": created.status_code})
            continue
        sid = created_json["session_id"]
        payload = created_json
        deadline = time.time() + 180
        while payload.get("status") in ("queued", "running") and time.time() < deadline:
            time.sleep(0.7)
            fetched = client.get(f"/api/v1/agent/sessions/{sid}", headers=headers)
            payload = _json(fetched)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        artifact = payload.get("artifact") or {}
        summary = str(artifact.get("summary") or "")
        source_ids = [int(v) for v in (payload.get("source_task_ids") or []) if isinstance(v, (int, str)) and str(v).isdigit()]
        artifact_sources = []
        for source in artifact.get("sources") or []:
            if isinstance(source, dict) and source.get("task_id") is not None:
                try:
                    artifact_sources.append(int(source["task_id"]))
                except (TypeError, ValueError):
                    pass
        expected = set(rec.get("expected_ids") or [])
        source_hit = bool(expected & (set(source_ids) | set(artifact_sources)))
        keywords = rec.get("keywords") or []
        keyword_hit = any(word in summary for word in keywords) if keywords else None
        quote_present = any(isinstance(source, dict) and bool(source.get("quote")) for source in (artifact.get("sources") or []))
        rows.append({
            "id": rec["id"], "question": rec["question"], "status": payload.get("status"),
            "error_code": payload.get("error_code"), "latency_ms": latency_ms,
            "summary": summary, "source_task_ids": source_ids, "artifact_source_ids": artifact_sources,
            "expected_ids": sorted(expected), "source_hit": source_hit, "keyword_hit": keyword_hit,
            "keywords": keywords, "quote_present": quote_present,
            "query_plan": payload.get("query_plan"), "stats": payload.get("stats"),
            "note": rec.get("note", ""),
        })
    ok = [r for r in rows if r.get("status") == "succeeded"]
    summary = {
        "total": len(rows), "succeeded": len(ok),
        "source_hit_rate": round(sum(1 for r in ok if r.get("source_hit")) / len(ok), 4) if ok else 0,
        "keyword_hit_rate": round(sum(1 for r in ok if r.get("keyword_hit")) / len(ok), 4) if ok else 0,
        "quote_present_rate": round(sum(1 for r in ok if r.get("quote_present")) / len(ok), 4) if ok else 0,
        "avg_latency_ms": round(sum(r["latency_ms"] for r in ok) / len(ok), 1) if ok else 0,
        "rows": rows,
    }
    Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("total", "succeeded", "source_hit_rate", "keyword_hit_rate", "quote_present_rate", "avg_latency_ms")}, ensure_ascii=False, indent=1))
    for r in rows:
        print(r["id"], r.get("status"), "src", r.get("source_hit"), "kw", r.get("keyword_hit"),
              "quote", r.get("quote_present"), "|", str(r.get("summary", r.get("error", "")))[:160])


if __name__ == "__main__":
    main()
