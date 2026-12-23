"""汇总 3 次端到端重复结果：每回合通过情况、quote 波动、自动检索额外来源，挑最可疑 5 条。

输入：eval/end_to_end/repeats/run{1,2,3}-{1022,multi}.json
输出：summary-3x.json / review-sheet-3x.csv / suspicious-5.csv / suspicious-5.md
"""
from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
REPEATS = HERE / "repeats"
GOLDEN = {
    "1022": [json.loads(l) for l in (HERE / "golden.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()],
    "multi": [json.loads(l) for l in (HERE / "golden_multi.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()],
}


def load_golden():
    meta = {}
    for rec in GOLDEN["1022"]:
        meta[(rec["id"], 1)] = {
            "question": rec["question"], "expected_ids": rec.get("expected_ids") or [],
            "negative": False, "material_ids": rec.get("material_ids") or [],
            "note": rec.get("note", ""), "group": "1022",
        }
    for rec in GOLDEN["multi"]:
        for turn_no, turn in enumerate(rec["turns"], 1):
            meta[(rec["id"], turn_no)] = {
                "question": turn["question"], "expected_ids": turn.get("expected_ids") or [],
                "negative": bool(turn.get("negative")), "material_ids": rec.get("material_ids") or [],
                "note": turn.get("note", ""), "group": "multi",
            }
    return meta


def main():
    meta = load_golden()
    runs = defaultdict(dict)  # key -> {run: row}
    run_metrics = []
    for run in (1, 2, 3):
        for kind in ("1022", "multi"):
            path = REPEATS / f"run{run}-{kind}.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            run_metrics.append({"run": run, "kind": kind, **{k: v for k, v in data.items() if k != "rows"}})
            for row in data.get("rows", []):
                key = (row["id"], int(row.get("turn", 1)))
                runs[key][run] = row
    rows = []
    for key, per_run in runs.items():
        m = meta.get(key)
        if not m:
            continue
        ordered = [per_run.get(r, {}) for r in (1, 2, 3)]
        statuses = [r.get("status") for r in ordered]
        sources = [r.get("source_hit") for r in ordered]
        keywords = [r.get("keyword_hit") for r in ordered]
        refusals = [r.get("refusal_hit") for r in ordered]
        quotes = [bool(r.get("quote_present")) for r in ordered]
        latencies = [r.get("latency_ms") for r in ordered]
        reasons = []
        if any(s != "succeeded" for s in statuses):
            reasons.append("有运行失败")
        if not m["negative"] and any(s is False for s in sources):
            reasons.append("来源未命中")
        if any(k is False for k in keywords):
            reasons.append("关键词未命中")
        if m["negative"] and any(r is False for r in refusals):
            reasons.append("负例未拒答")
        if len(set(quotes)) > 1:
            reasons.append("quote 三次不一致")
        if not m["negative"] and not any(quotes):
            reasons.append("正例三次都无 quote")
        source_union = set()
        for r in ordered:
            for value in (r.get("source_task_ids") or []) + (r.get("artifact_source_ids") or []):
                if str(value).isdigit():
                    source_union.add(int(value))
        expected = set(m["expected_ids"])
        extra = sorted(source_union - expected) if not m["material_ids"] and expected else []
        if extra:
            reasons.append("自动检索带出额外材料: " + ",".join(map(str, extra)))
        rows.append({
            "key": key, "id": m["group"] + ":" + key[0], "group": m["group"], "turn": key[1],
            "question": m["question"], "expected_ids": sorted(expected), "negative": m["negative"],
            "material_ids": m["material_ids"], "statuses": statuses, "source_hit": sources,
            "keyword_hit": keywords, "refusal_hit": refusals,
            "quote_present": quotes, "latencies": latencies,
            "source_union": sorted(source_union), "extra_sources": extra,
            "suspicion_reasons": reasons, "score": len(reasons),
            "summaries": [str(r.get("summary") or "") for r in ordered],
            "note": m["note"],
        })
    rows.sort(key=lambda r: (-r["score"], -len(set(r["quote_present"])), r["group"], r["key"][0]))
    top5 = rows[:5]
    summary = {
        "runs": 3,
        "turns": len(rows),
        "run_metrics": run_metrics,
        "top5": [{"id": r["id"], "turn": r["turn"], "question": r["question"],
                  "reasons": r["suspicion_reasons"]} for r in top5],
        "suspicious_count": sum(1 for r in rows if r["score"] > 0),
        "quote_flip_count": sum(1 for r in rows if "quote 三次不一致" in r["suspicion_reasons"]),
        "auto_extra_count": sum(1 for r in rows if "自动检索带出额外材料" in " ".join(r["suspicion_reasons"])),
    }
    (HERE / "summary-3x.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    fields = ["id", "group", "turn", "question", "expected_ids", "negative", "statuses", "source_hit",
              "keyword_hit", "refusal_hit", "quote_present", "latencies", "source_union",
              "suspicion_reasons", "summary_run1", "summary_run2", "summary_run3", "manual_verdict", "notes"]
    with (HERE / "review-sheet-3x.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for r in rows:
            writer.writerow({
                "id": r["id"], "group": r["group"], "turn": r["turn"], "question": r["question"],
                "expected_ids": r["expected_ids"], "negative": r["negative"],
                "statuses": "|".join(map(str, r["statuses"])),
                "source_hit": "|".join(map(str, r["source_hit"])),
                "keyword_hit": "|".join(map(str, r["keyword_hit"])),
                "refusal_hit": "|".join(map(str, r["refusal_hit"])),
                "quote_present": "|".join(map(str, r["quote_present"])),
                "latencies": "|".join(str(v) for v in r["latencies"]),
                "source_union": "|".join(map(str, r["source_union"])),
                "suspicion_reasons": "; ".join(r["suspicion_reasons"]),
                "summary_run1": r["summaries"][0], "summary_run2": r["summaries"][1],
                "summary_run3": r["summaries"][2], "manual_verdict": "", "notes": r["note"],
            })
    with (HERE / "suspicious-5.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for r in top5:
            writer.writerow({
                "id": r["id"], "group": r["group"], "turn": r["turn"], "question": r["question"],
                "expected_ids": r["expected_ids"], "negative": r["negative"],
                "statuses": "|".join(map(str, r["statuses"])),
                "source_hit": "|".join(map(str, r["source_hit"])),
                "keyword_hit": "|".join(map(str, r["keyword_hit"])),
                "refusal_hit": "|".join(map(str, r["refusal_hit"])),
                "quote_present": "|".join(map(str, r["quote_present"])),
                "latencies": "|".join(str(v) for v in r["latencies"]),
                "source_union": "|".join(map(str, r["source_union"])),
                "suspicion_reasons": "; ".join(r["suspicion_reasons"]),
                "summary_run1": r["summaries"][0], "summary_run2": r["summaries"][1],
                "summary_run3": r["summaries"][2], "manual_verdict": "", "notes": r["note"],
            })
    lines = ["# 3 次重复：最可疑 5 条", ""]
    for r in top5:
        lines += [f"## {r['id']}（{r['question']}）", "", f"- 可疑原因：{'; '.join(r['suspicion_reasons'])}",
                  f"- 三次来源：{r['source_hit']}；关键词：{r['keyword_hit']}；quote：{r['quote_present']}",
                  f"- 三次摘要：1) {r['summaries'][0][:300]} 2) {r['summaries'][1][:300]} 3) {r['summaries'][2][:300]}",
                  "- 人工结论：", ""]
    (HERE / "suspicious-5.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print("\nTOP5")
    for r in top5:
        print(r["id"], r["question"], "=>", r["suspicion_reasons"])


if __name__ == "__main__":
    main()
