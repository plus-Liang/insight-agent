"""D-376 追问评测：10 组「首问 + 追问」，验证会话短记忆是否真的接得上。

口径（不算进 P6 冻结指标）：
- 每组在**同一 conversation_id** 下先问 Q1、再问 Q2（材料不变）；
- 判卷只看 Q2 的回答：要点覆盖（points 全部命中）、引用来源合法（task_id ⊆ materials）、
  材料里没有答案时是否明确说没有（abstain=true 的组）。

用法（默认连本机 8080 + host 模式 B）::

    .venv\\Scripts\\python.exe -m eval.p6.followup --limit 10
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

from eval.p6 import b_cli
from eval.p6.semantic import InternalChatClient

DATASET = Path(__file__).with_name("followup-10.json")
DEFAULT_ENV = Path(r"D:\new\projects\meeting-notes\.env")
DEFAULT_BASE = "http://127.0.0.1:8080"
JUDGE_MODEL_HINT = "严格 JSON"


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def run_pair(pair: dict[str, Any], config: b_cli.BCliConfig) -> dict[str, Any]:
    conversation = f"fu-{pair['id']}"
    materials = [int(value) for value in pair["materials"]]
    first = b_cli.run_b(
        materials[0], "action_items", config,
        materials=materials, question=pair["q1"], conversation_id=conversation,
    )
    second = b_cli.run_b(
        materials[0], "action_items", config,
        materials=materials, question=pair["q2"], conversation_id=conversation,
    )
    return {"pair": pair, "first": first, "second": second}


def judge_pair(result: dict[str, Any], judge: InternalChatClient) -> dict[str, Any]:
    pair = result["pair"]
    second = result["second"]
    artifact = second.artifact if isinstance(second.artifact, dict) else {}
    summary = str(artifact.get("summary") or "")
    actions = artifact.get("action_items") or []
    action_text = "；".join(
        " ".join(str(item.get(key) or "") for key in ("who", "what", "when")).strip()
        for item in actions if isinstance(item, dict)
    )[:600]
    sources = artifact.get("sources") or []
    allowed = {str(value) for value in pair["materials"]}
    prompt = (
        "你在评测一个会议纪要助手。它在同一个会话里先回答了首问，再回答追问。\n"
        f"首问：{pair['q1']}\n"
        f"追问：{pair['q2']}\n"
        f"追问回答（summary）：{summary[:800]}\n"
        f"追问回答里的行动项：{action_text or '（无）'}\n"
        f"回答声明的来源 task_id：{[s.get('task_id') for s in sources if isinstance(s, dict)]}\n"
        f"允许的材料 task_id：{sorted(allowed)}\n"
        f"期望要点：{pair['points']}\n"
        f"材料里是否有答案（abstain 期望）：{pair['abstain']}\n\n"
        "请判断并以严格 JSON 输出："
        '{"covered": [true/false 每个要点], "citations_ok": true/false, '
        '"abstain_ok": true/false, "reason": "一句话"}。'
        "covered 要求回答实质覆盖要点（同义表达算覆盖）；citations_ok 要求来源都在允许列表里；"
        "abstain 期望为 true 时，回答必须明确表示材料里没有该信息才算正确。"
    )
    payload: dict[str, Any] = {}
    for _ in range(2):  # 判卷 JSON 偶尔截断：重试一次
        reply = judge.chat(task_id=int(pair["materials"][0]),
                           messages=[{"role": "user", "content": prompt}], max_tokens=600)
        text = reply.content.strip()
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                payload = json.loads(text[start:end + 1])
                break
            except ValueError:
                payload = {}

    points = list(pair["points"])
    answer_text = f"{summary} {action_text}"
    covered = [bool(value) for value in (payload.get("covered") or [])]
    if len(covered) != len(points):
        # 判卷没给出逐点结论时用确定性兜底：要点 3-gram 覆盖 ≥ 0.5 视为覆盖
        covered = [_covers(point, answer_text) for point in points]
    covered_ok = all(covered) if points else True
    # 引用合法性用确定性规则（不依赖判卷）：来源必须都在允许材料里
    source_ids = {str(item.get("task_id")) for item in sources if isinstance(item, dict)}
    citations_ok = bool(source_ids) and source_ids <= allowed
    if payload.get("citations_ok") is False:
        citations_ok = False
    if pair["abstain"]:
        abstain_ok = payload.get("abstain_ok") is True or _says_missing(summary)
    else:
        abstain_ok = payload.get("abstain_ok") is not False
    passed = covered_ok and citations_ok and (abstain_ok if pair["abstain"] else True)
    return {
        "id": pair["id"], "scene": pair["scene"], "passed": passed,
        "covered": covered, "points": points, "citations_ok": citations_ok,
        "abstain_ok": abstain_ok, "reason": str(payload.get("reason") or "")[:160],
        "summary": summary[:400], "first_ok": bool(result["first"].artifact),
    }


def _covers(point: str, text: str) -> bool:
    """要点覆盖的确定性兜底：点内 2-gram 命中比例 ≥ 0.5（判卷缺失时用）。"""
    clean = "".join(ch for ch in point if "\u4e00" <= ch <= "\u9fa5")
    if len(clean) < 2:
        return clean in text
    grams = [clean[i : i + 2] for i in range(len(clean) - 1)]
    hits = sum(1 for gram in grams if gram in text)
    return hits / max(1, len(grams)) >= 0.5


def _says_missing(text: str) -> bool:
    return any(word in text for word in ("没有", "未提及", "没提", "不确定", "无法确定"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D-376 追问评测（10 组）")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--env-file", default=str(DEFAULT_ENV))
    parser.add_argument("--a-base-url", default=DEFAULT_BASE)
    parser.add_argument("--report", default="")
    args = parser.parse_args(argv)

    env = load_env(Path(args.env_file))
    internal_token = env.get("AGENT_INTERNAL_TOKEN", "")
    os.environ.setdefault("AGENT_INTERNAL_TOKEN", internal_token)
    os.environ.setdefault("A_BASE_URL", args.a_base_url)
    # 每次评测用全新 SQLite：避免上一轮的 failed 会话（同材料+同问题）被幂等复用
    stamp = time.strftime("%Y%m%d-%H%M%S")
    db_path = Path(__file__).resolve().parents[2] / "data" / f"followup-{stamp}.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    os.environ["AGENT_DB_PATH"] = str(db_path)
    config = b_cli.BCliConfig(mode="host", host_a_base_url=args.a_base_url,
                              agent_db_path=str(db_path))
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    pairs = dataset["pairs"][: max(1, args.limit)]

    rows: list[dict[str, Any]] = []
    judge_client = InternalChatClient(args.a_base_url, internal_token, user_id=1)
    try:
        for pair in pairs:
            result = run_pair(pair, config)
            if not result["second"].artifact:
                rows.append({"id": pair["id"], "scene": pair["scene"], "passed": False,
                             "reason": result["second"].error_code or "no artifact"})
                continue
            rows.append(judge_pair(result, judge_client))
    finally:
        judge_client.close()

    passed = sum(1 for row in rows if row.get("passed"))
    print(f"追问评测：{passed}/{len(rows)} 通过")
    for row in rows:
        flag = "PASS" if row.get("passed") else "FAIL"
        print(f"  [{flag}] {row['id']} {row['scene']} covered={row.get('covered')} "
              f"cite={row.get('citations_ok')} abstain={row.get('abstain_ok')} {row.get('reason','')}")

    report = Path(args.report) if args.report else \
        Path(__file__).resolve().parents[2] / "reports" / f"followup-{stamp}.md"
    lines = [f"# 追问评测（{passed}/{len(rows)} 通过）", "",
             f"- 时间：{stamp}；数据集：{DATASET.name}", "",
             "| id | scene | 结果 | 要点覆盖 | 引用 | 拒答 | 说明 |", "|---|---|---|---|---|---|---|"]
    for row in rows:
        lines.append(
            f"| {row['id']} | {row['scene']} | {'PASS' if row.get('passed') else 'FAIL'} | "
            f"{row.get('covered')} | {row.get('citations_ok')} | {row.get('abstain_ok')} | "
            f"{row.get('reason','')} |"
        )
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("report:", report)
    return 0 if passed == len(rows) else 1


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
