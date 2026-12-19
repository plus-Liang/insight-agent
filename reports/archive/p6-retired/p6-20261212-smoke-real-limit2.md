# P6-C3b 语义评测报告 — p6-50

> 本报告是写码方自测输出，不是验收报告；评测结论由 Lead 验收 + 外部异构复核决定。

## 1. 运行元数据

| 项 | 值 |
|---|---|
| 生成时间 | 2026-12-12T01:14:41+08:00 |
| 运行模式 | SMOKE（--limit 抽样；不判定） |
| 评测集 | `D:\new\artifacts\P6-C3\p6-50-eval.json` |
| 评测集 SHA-256 | `b86fe022b90a8ecb2ac48e3b904e0d85ef340bf4b3934b760c130714aaeb4766` |
| 样本数 | 2 / 全量 50 |
| 阈值文件 | `D:\new\projects\insight-agent\eval\p6\thresholds.json`（SHA-256 `d10847d067a71a6d07073456e1fecd0d7295bce5cae8a977dcac4e336960a9d6`，frozen=true） |
| B 仓库 | `feat/p6-quality` @ `53adedb` |
| B 执行方式 | host |
| A 隔离栈 | http://127.0.0.1:18117 |
| judge | real（A internal chat）（model=deepseek-flash） |
| 总耗时 | 38.35 s |
| 报告文件 | `reports\p6-20261212-smoke-real-limit2.md` |

## 2. 结论

**SMOKE（--limit 抽样；不判定通过/失败）**

## 3. 六项指标

| # | 指标 | 数值 | 阈值 | 分子/分母 | 判定 | 说明 |
|---|---|---|---|---|---|---|
| 1 | 语义 F1 | 0.0000 | >= 0.80 | 0/16 | 不判定 | P=0.0000 R=0.0000；TP=0 FP=8 FN=8 |
| 2 | 跨材料准确率 | 0.0000 | >= 0.80 | 0/3 | 不判定 | 分母 = source_task_id=M1 的 carry-over 期望项；命中需 what 语义匹配 + 输出来源=M1 |
| 3 | 零编造 | 1.0000 | == 1.00 | 8/8 | 不判定 | 每条输出 source_task_id 必须可解析到当前任务或 M1 |
| 4 | 字段完整率 | 0.0000 | >= 0.90 | 0/8 | 不判定 | 分母 = expected who 非空的行动项 |
| 5 | 单次成本（元/样本） | n/a | <= 0.20 | — | 不判定 | usage_record；成本不可得：psql 退出码 1：permission denied while trying to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine |
| 6 | P95 耗时（秒） | 24.0 | <= 90 | 2/2 | 不判定 | B 会话墙钟（不含 A 建任务/转写） |

## 4. 逐条明细

| sample_id | scene | goal | B 成功 | task_ids | 输出条数 | TP/FP/FN | F1 | 来源 OK/总 | 完整 | 跨材料命中/期望 | judge 调用 | latency_s | B 成本(元) | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| p5-001 | meeting | action_items | yes | M1=944, M2=945 | 3 | 0/3/4 | 0.0000 | 3/3 | 0/4 | 0/2 | 6 | 4.54 | n/a |  |
| p5-002 | meeting | weekly | yes | M1=946, M2=947 | 5 | 0/5/4 | 0.0000 | 5/5 | 0/4 | 0/1 | 3 | 25.01 | n/a |  |

## 5. 跨材料明细

| sample_id | 期望 M1 carry-over | 命中 | 准确率 | 逐项 |
|---|---|---|---|---|
| p5-001 | 2 | 0 | 0.0000 | a3=miss; a4=miss |
| p5-002 | 1 | 0 | 0.0000 | a3=miss |

## 6. 零编造：来源违规清单

本次没有来源非法的输出行动项。

## 7. judge 调用与成本（独立于 B 阈值成本）

| 项 | 值 |
|---|---|
| judge 调用数 | 9 |
| 缓存命中 | 0 |
| 调用失败 | 2 |
| 熔断跳过 | 0 |
| prompt tokens | 1461 |
| completion tokens | 1192 |
| judge 成本（元） | 0.001869 |

### judge 失败明细

| expected_id | task_id | 原因 |
|---|---|---|
| p5-001#a1 | 945 | judge 输出不是合法 JSON |
| p5-001#a2 | 945 | judge 输出不是合法 JSON |

## 8. 口径与已知限制

1. 样本来自 `p6-50-eval.json`（C3a 重建，50 samples / 60 tasks，无 transcript）；B 只拿到 task_id，本 harness 不把 transcript 送 B。
2. 语义 F1：先做 who+what 归一化精确匹配；未命中项用 char bigram/词重叠 top 3 候选调 A `/internal/agent/chat` 做 LLM judge（`max_tokens=256`、`temperature=0`、严格 JSON）。judge 失败/解析失败一律回退“不匹配”并记录，不伪造命中。
3. 跨材料准确率分母 = 多材料样本中 `source_task_id=M1`（carry-over）的期望项；命中要求 what 语义匹配且输出 source_task_id 指向 M1。
4. 零编造：每条输出 action_item 的 `source_task_id` 必须能解析到当前任务或 M1，任一条非法则全局为 0。只带 `source_turn`、无 `source_task_id` 的输出无法在本口径内验证（B 不拿 transcript），按非法来源计。字段完整率分母 = expected `who` 非空的行动项。
5. B 成本来自 A `usage_record(source='agent')`，在 B 会话结束后、judge 调用前取快照；judge 成本按 token×catalog 单价单独估算，**不计入** B 阈值成本。宿主进程若无法访问 Docker API，可用 `EVAL_COST_JSON={task_id: amount}` 预查询（口径需同为 B 会话窗口）。
6. judge 缓存的键是 `expected_id + 输出 who/what/when 哈希`；命中缓存不产生新的模型调用。
7. 已知风险：judge 被冻结为 `max_tokens=256`；推理模型（deepseek-flash）的思考 token 可能占满额度导致 JSON 截断，截断按“不匹配”回退并计入失败，会拉低 F1。
8. 未验证项：全量 50 样本、真实 judge 在 `max_tokens=256` 下的稳定性、冻结阈值在真实 B 输出上的通过情况，均由 Lead 跑全量后确认。
