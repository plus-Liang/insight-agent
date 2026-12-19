# P6-C3b 语义评测报告 — p6-50

> 本报告是写码方自测输出，不是验收报告；评测结论由 Lead 验收 + 外部异构复核决定。

## 1. 运行元数据

| 项 | 值 |
|---|---|
| 生成时间 | 2026-12-12T15:38:39+08:00 |
| 运行模式 | FULL（冻结阈值判定） |
| 评测集 | `D:\new\artifacts\P6-C3\p6-50-eval.json` |
| 评测集 SHA-256 | `b86fe022b90a8ecb2ac48e3b904e0d85ef340bf4b3934b760c130714aaeb4766` |
| 样本数 | 50 / 全量 50 |
| 阈值文件 | `D:\new\projects\insight-agent\eval\p6\thresholds.json`（SHA-256 `d10847d067a71a6d07073456e1fecd0d7295bce5cae8a977dcac4e336960a9d6`，frozen=true） |
| B 仓库 | `feat/p6-quality` @ `9077326` |
| B 执行方式 | host |
| A 隔离栈 | http://127.0.0.1:18117 |
| judge | real（A internal chat）（model=deepseek-v4.1-flash） |
| 总耗时 | 1486.03 s |
| 报告文件 | `reports\p6-c3-full-owner.md` |

## 2. 结论

**FAIL：以下指标未达冻结阈值 → exit 1**

- action_f1=0.2045 未达 >= 0.80
- cross_material_accuracy=0.0000 未达 >= 0.80
- zero_fabrication=0.8062 未达 == 1.00
- field_completeness=0.3077 未达 >= 0.90
- cost_cny=n/a 未达 <= 0.20

## 3. 六项指标

| # | 指标 | 数值 | 阈值 | 分子/分母 | 判定 | 说明 |
|---|---|---|---|---|---|---|
| 1 | 语义 F1 | 0.2045 | >= 0.80 | 36/316 | FAIL | P=0.1586 R=0.2880；TP=36 FP=191 FN=89 |
| 2 | 跨材料准确率 | 0.0000 | >= 0.80 | 0/11 | FAIL | 分母 = source_task_id=M1 的 carry-over 期望项；命中需 what 语义匹配 + 输出来源=M1 |
| 3 | 零编造 | 0.8062 | == 1.00 | 183/227 | FAIL | 每条输出 source_task_id 必须可解析到当前任务或 M1 |
| 4 | 字段完整率 | 0.3077 | >= 0.90 | 20/65 | FAIL | 分母 = expected who 非空的行动项 |
| 5 | 单次成本（元/样本） | n/a | <= 0.20 | — | FAIL | usage_record；成本不可得：psql 退出码 1：permission denied while trying to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine |
| 6 | P95 耗时（秒） | 46.1 | <= 90 | 50/50 | PASS | B 会话墙钟（不含 A 建任务/转写） |

## 4. 逐条明细

| sample_id | scene | goal | B 成功 | task_ids | 输出条数 | TP/FP/FN | F1 | 来源 OK/总 | 完整 | 跨材料命中/期望 | judge 调用 | latency_s | B 成本(元) | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| p5-001 | meeting | action_items | yes | M1=944, M2=945 | 5 | 1/4/3 | 0.2222 | 5/5 | 1/4 | 0/2 | 0 | 29.08 | n/a |  |
| p5-002 | meeting | weekly | yes | M1=946, M2=947 | 5 | 2/3/2 | 0.4444 | 5/5 | 2/4 | 0/1 | 0 | 34.67 | n/a |  |
| p5-003 | meeting | study_plan | yes | M1=955, M2=956 | 5 | 0/5/4 | 0.0000 | 5/5 | 0/4 | 0/1 | 5 | 51.86 | n/a |  |
| p5-004 | meeting | action_items | yes | M1=957 | 2 | 0/2/0 | 0.0000 | 1/2 | 0/0 | 0/0 | 0 | 13.62 | n/a |  |
| p5-005 | meeting | weekly | yes | M1=958 | 3 | 0/3/0 | 0.0000 | 2/3 | 0/0 | 0/0 | 0 | 47.85 | n/a |  |
| p5-006 | meeting | action_items | yes | M1=959 | 5 | 1/4/1 | 0.2857 | 4/5 | 1/2 | 0/0 | 3 | 30.33 | n/a |  |
| p5-007 | meeting | action_items | yes | M1=960 | 5 | 0/5/2 | 0.0000 | 4/5 | 0/2 | 0/0 | 3 | 19.52 | n/a |  |
| p5-008 | meeting | action_items | yes | M1=961 | 5 | 1/4/2 | 0.2500 | 4/5 | 1/3 | 0/0 | 5 | 26.14 | n/a |  |
| p5-009 | meeting | action_items | yes | M1=962 | 5 | 3/2/1 | 0.6667 | 4/5 | 3/4 | 0/0 | 8 | 16.78 | n/a |  |
| p5-010 | meeting | action_items | yes | M1=963 | 5 | 0/5/2 | 0.0000 | 4/5 | 0/2 | 0/0 | 4 | 23.23 | n/a |  |
| p5-011 | meeting | action_items | yes | M1=964 | 5 | 1/4/3 | 0.2222 | 4/5 | 1/4 | 0/0 | 10 | 26.38 | n/a |  |
| p5-012 | meeting | weekly | yes | M1=965 | 5 | 1/4/2 | 0.2500 | 4/5 | 1/3 | 0/0 | 3 | 27.02 | n/a |  |
| p5-013 | meeting | weekly | yes | M1=966 | 5 | 1/4/3 | 0.2222 | 4/5 | 1/4 | 0/0 | 8 | 21.20 | n/a |  |
| p5-014 | meeting | weekly | yes | M1=967 | 5 | 3/2/1 | 0.6667 | 4/5 | 3/4 | 0/0 | 7 | 18.42 | n/a |  |
| p5-015 | meeting | study_plan | yes | M1=968 | 5 | 1/4/2 | 0.2500 | 4/5 | 1/3 | 0/0 | 4 | 22.60 | n/a |  |
| p5-016 | course | action_items | yes | M1=969, M2=970 | 4 | 0/4/3 | 0.0000 | 4/4 | 0/1 | 0/1 | 3 | 17.22 | n/a |  |
| p5-017 | course | weekly | yes | M1=971, M2=972 | 4 | 0/4/3 | 0.0000 | 4/4 | 0/0 | 0/1 | 3 | 19.40 | n/a |  |
| p5-018 | course | study_plan | yes | M1=973, M2=974 | 3 | 0/3/3 | 0.0000 | 3/3 | 0/0 | 0/1 | 6 | 13.53 | n/a |  |
| p5-019 | course | weekly | yes | M1=948 | 3 | 0/3/0 | 0.0000 | 2/3 | 0/0 | 0/0 | 0 | 30.98 | n/a |  |
| p5-020 | course | study_plan | yes | M1=976 | 5 | 0/5/0 | 0.0000 | 4/5 | 0/0 | 0/0 | 0 | 15.81 | n/a |  |
| p5-021 | course | action_items | yes | M1=977 | 4 | 0/4/2 | 0.0000 | 3/4 | 0/0 | 0/0 | 4 | 30.60 | n/a |  |
| p5-022 | course | action_items | yes | M1=978 | 5 | 0/5/3 | 0.0000 | 4/5 | 0/3 | 0/0 | 9 | 18.98 | n/a |  |
| p5-023 | course | action_items | yes | M1=979 | 4 | 0/4/2 | 0.0000 | 3/4 | 0/0 | 0/0 | 4 | 12.03 | n/a |  |
| p5-024 | course | action_items | yes | M1=980 | 4 | 0/4/2 | 0.0000 | 3/4 | 0/0 | 0/0 | 2 | 8.45 | n/a |  |
| p5-025 | course | action_items | yes | M1=981 | 3 | 1/2/1 | 0.4000 | 2/3 | 0/0 | 0/0 | 4 | 26.81 | n/a |  |
| p5-026 | course | action_items | yes | M1=982 | 2 | 0/2/2 | 0.0000 | 1/2 | 0/1 | 0/0 | 0 | 44.00 | n/a |  |
| p5-027 | course | weekly | yes | M1=983 | 5 | 1/4/1 | 0.2857 | 4/5 | 0/0 | 0/0 | 4 | 12.61 | n/a |  |
| p5-028 | course | weekly | yes | M1=984 | 5 | 0/5/2 | 0.0000 | 4/5 | 0/0 | 0/0 | 6 | 30.90 | n/a |  |
| p5-029 | course | study_plan | yes | M1=985 | 5 | 0/5/3 | 0.0000 | 4/5 | 0/0 | 0/0 | 6 | 24.34 | n/a |  |
| p5-030 | course | study_plan | yes | M1=986 | 5 | 0/5/3 | 0.0000 | 4/5 | 0/0 | 0/0 | 6 | 27.80 | n/a |  |
| p5-031 | shortvideo | action_items | yes | M1=987, M2=988 | 4 | 1/3/1 | 0.3333 | 4/4 | 0/0 | 0/1 | 1 | 26.42 | n/a |  |
| p5-032 | shortvideo | study_plan | yes | M1=989, M2=990 | 5 | 2/3/1 | 0.5000 | 5/5 | 0/0 | 0/1 | 9 | 21.11 | n/a |  |
| p5-033 | shortvideo | study_plan | yes | M1=991, M2=992 | 5 | 1/4/1 | 0.2857 | 5/5 | 0/0 | 0/1 | 3 | 15.40 | n/a |  |
| p5-034 | shortvideo | action_items | yes | M1=949 | 5 | 0/5/0 | 0.0000 | 0/5 | 0/0 | 0/0 | 0 | 7.51 | n/a |  |
| p5-035 | shortvideo | action_items | yes | M1=994 | 5 | 1/4/2 | 0.2500 | 4/5 | 0/0 | 0/0 | 9 | 24.80 | n/a |  |
| p5-036 | shortvideo | action_items | yes | M1=995 | 5 | 2/3/1 | 0.5000 | 4/5 | 0/0 | 0/0 | 9 | 10.55 | n/a |  |
| p5-037 | shortvideo | action_items | yes | M1=996 | 5 | 1/4/1 | 0.2857 | 4/5 | 0/0 | 0/0 | 6 | 12.15 | n/a |  |
| p5-038 | shortvideo | action_items | yes | M1=997 | 4 | 0/4/2 | 0.0000 | 3/4 | 0/0 | 0/0 | 6 | 10.95 | n/a |  |
| p5-039 | shortvideo | action_items | yes | M1=998 | 5 | 0/5/2 | 0.0000 | 4/5 | 0/0 | 0/0 | 6 | 17.34 | n/a |  |
| p5-040 | shortvideo | action_items | yes | M1=999 | 5 | 1/4/1 | 0.2857 | 4/5 | 0/0 | 0/0 | 6 | 24.35 | n/a |  |
| p5-041 | shortvideo | action_items | yes | M1=1000 | 5 | 0/5/2 | 0.0000 | 4/5 | 0/0 | 0/0 | 6 | 31.90 | n/a |  |
| p5-042 | shortvideo | action_items | yes | M1=1001 | 5 | 1/4/1 | 0.2857 | 4/5 | 0/0 | 0/0 | 6 | 16.14 | n/a |  |
| p5-043 | shortvideo | action_items | yes | M1=1002 | 5 | 0/5/2 | 0.0000 | 4/5 | 0/0 | 0/0 | 6 | 50.01 | n/a |  |
| p5-044 | shortvideo | weekly | yes | M1=1003 | 5 | 2/3/1 | 0.5000 | 4/5 | 0/0 | 0/0 | 9 | 21.71 | n/a |  |
| p5-045 | shortvideo | study_plan | yes | M1=1004 | 5 | 2/3/1 | 0.5000 | 4/5 | 0/0 | 0/0 | 9 | 21.42 | n/a |  |
| p5-046 | generic | study_plan | yes | M1=1005, M2=1006 | 4 | 3/1/1 | 0.7500 | 4/4 | 3/4 | 0/1 | 9 | 27.24 | n/a |  |
| p5-047 | generic | action_items | yes | M1=950 | 5 | 1/4/2 | 0.2500 | 4/5 | 1/3 | 0/0 | 7 | 10.03 | n/a |  |
| p5-048 | generic | action_items | yes | M1=1008 | 4 | 0/4/2 | 0.0000 | 3/4 | 0/2 | 0/0 | 6 | 22.53 | n/a |  |
| p5-049 | generic | action_items | yes | M1=1009 | 5 | 1/4/3 | 0.2222 | 4/5 | 1/4 | 0/0 | 5 | 33.88 | n/a |  |
| p5-050 | generic | action_items | yes | M1=1010 | 5 | 0/5/4 | 0.0000 | 4/5 | 0/4 | 0/0 | 5 | 12.18 | n/a |  |

## 5. 跨材料明细

| sample_id | 期望 M1 carry-over | 命中 | 准确率 | 逐项 |
|---|---|---|---|---|
| p5-001 | 2 | 0 | 0.0000 | a3=miss; a4=miss |
| p5-002 | 1 | 0 | 0.0000 | a3=miss |
| p5-003 | 1 | 0 | 0.0000 | a4=miss |
| p5-016 | 1 | 0 | 0.0000 | a3=miss |
| p5-017 | 1 | 0 | 0.0000 | a3=miss |
| p5-018 | 1 | 0 | 0.0000 | a3=miss |
| p5-031 | 1 | 0 | 0.0000 | a2=miss |
| p5-032 | 1 | 0 | 0.0000 | a3=miss |
| p5-033 | 1 | 0 | 0.0000 | a2=miss |
| p5-046 | 1 | 0 | 0.0000 | a4=miss |

## 6. 零编造：来源违规清单

| sample_id | item_id | source_task_id | 原因 |
|---|---|---|---|
| p5-004 | act-2 | 958 | source_task_id=958 不属于当前/M1 任务 |
| p5-005 | act-3 | 957 | source_task_id=957 不属于当前/M1 任务 |
| p5-006 | act-5 | 944 | source_task_id=944 不属于当前/M1 任务 |
| p5-007 | act-5 | 959 | source_task_id=959 不属于当前/M1 任务 |
| p5-008 | act-5 | 947 | source_task_id=947 不属于当前/M1 任务 |
| p5-009 | act-5 | 964 | source_task_id=964 不属于当前/M1 任务 |
| p5-010 | act-5 | 944 | source_task_id=944 不属于当前/M1 任务 |
| p5-011 | act-5 | 966 | source_task_id=966 不属于当前/M1 任务 |
| p5-012 | act-5 | 947 | source_task_id=947 不属于当前/M1 任务 |
| p5-013 | act-5 | 964 | source_task_id=964 不属于当前/M1 任务 |
| p5-014 | act-5 | 964 | source_task_id=964 不属于当前/M1 任务 |
| p5-015 | act-5 | 956 | source_task_id=956 不属于当前/M1 任务 |
| p5-019 | act-3 | 980 | source_task_id=980 不属于当前/M1 任务 |
| p5-020 | 979-pr | 979 | source_task_id=979 不属于当前/M1 任务 |
| p5-021 | act-4 | 971 | source_task_id=971 不属于当前/M1 任务 |
| p5-022 | act-5 | 984 | source_task_id=984 不属于当前/M1 任务 |
| p5-023 | act-4 | 971 | source_task_id=971 不属于当前/M1 任务 |
| p5-024 | act-4 | 986 | source_task_id=986 不属于当前/M1 任务 |
| p5-025 | act-3 | 969 | source_task_id=969 不属于当前/M1 任务 |
| p5-026 | act-2 | 972 | source_task_id=972 不属于当前/M1 任务 |
| p5-027 | act-5 | 984 | source_task_id=984 不属于当前/M1 任务 |
| p5-028 | act-5 | 983 | source_task_id=983 不属于当前/M1 任务 |
| p5-029 | act-5 | 973 | source_task_id=973 不属于当前/M1 任务 |
| p5-030 | act-5 | 984 | source_task_id=984 不属于当前/M1 任务 |
| p5-034 | r1003-1 | 1003 | source_task_id=1003 不属于当前/M1 任务 |
| p5-034 | r1003-3 | 1003 | source_task_id=1003 不属于当前/M1 任务 |
| p5-034 | r1003-4 | 1003 | source_task_id=1003 不属于当前/M1 任务 |
| p5-034 | r996-4 | 996 | source_task_id=996 不属于当前/M1 任务 |
| p5-034 | r999-7 | 999 | source_task_id=999 不属于当前/M1 任务 |
| p5-035 | act-5 | 999 | source_task_id=999 不属于当前/M1 任务 |
| p5-036 | act-5 | 1003 | source_task_id=1003 不属于当前/M1 任务 |
| p5-037 | act-5 | 991 | source_task_id=991 不属于当前/M1 任务 |
| p5-038 | act-4 | 996 | source_task_id=996 不属于当前/M1 任务 |
| p5-039 | act-5 | 991 | source_task_id=991 不属于当前/M1 任务 |
| p5-040 | act-5 | 994 | source_task_id=994 不属于当前/M1 任务 |
| p5-041 | act-5 | 992 | source_task_id=992 不属于当前/M1 任务 |
| p5-042 | act-5 | 990 | source_task_id=990 不属于当前/M1 任务 |
| p5-043 | act-5 | 996 | source_task_id=996 不属于当前/M1 任务 |
| p5-044 | act-5 | 992 | source_task_id=992 不属于当前/M1 任务 |
| p5-045 | act-5 | 990 | source_task_id=990 不属于当前/M1 任务 |
| p5-047 | act-5 | 1009 | source_task_id=1009 不属于当前/M1 任务 |
| p5-048 | 1006-3 | 1006 | source_task_id=1006 不属于当前/M1 任务 |
| p5-049 | act-5 | 1010 | source_task_id=1010 不属于当前/M1 任务 |
| p5-050 | act-5 | 1009 | source_task_id=1009 不属于当前/M1 任务 |

## 7. judge 调用与成本（独立于 B 阈值成本）

| 项 | 值 |
|---|---|
| judge 调用数 | 240 |
| 缓存命中 | 17 |
| 调用失败 | 2 |
| 熔断跳过 | 0 |
| prompt tokens | 38627 |
| completion tokens | 29447 |
| judge 成本（元） | 0.046924 |

### judge 失败明细

| expected_id | task_id | 原因 |
|---|---|---|
| p5-045#a1 | 1004 | judge 输出不是合法 JSON |
| p5-047#a2 | 950 | judge 输出不是合法 JSON |

## 8. 口径与已知限制

1. 样本来自 `p6-50-eval.json`（C3a 重建，50 samples / 60 tasks，无 transcript）；B 只拿到 task_id，本 harness 不把 transcript 送 B。
2. 语义 F1：先做 who+what 归一化精确匹配；未命中项用 char bigram/词重叠 top 3 候选调 A `/internal/agent/chat` 做 LLM judge（`max_tokens=256`、`temperature=0`、严格 JSON）。judge 失败/解析失败一律回退“不匹配”并记录，不伪造命中。
3. 跨材料准确率分母 = 多材料样本中 `source_task_id=M1`（carry-over）的期望项；命中要求 what 语义匹配且输出 source_task_id 指向 M1。
4. 零编造：每条输出 action_item 的 `source_task_id` 必须能解析到当前任务或 M1，任一条非法则全局为 0。只带 `source_turn`、无 `source_task_id` 的输出无法在本口径内验证（B 不拿 transcript），按非法来源计。字段完整率分母 = expected `who` 非空的行动项。
5. B 成本来自 A `usage_record(source='agent')`，在 B 会话结束后、judge 调用前取快照；judge 成本按 token×catalog 单价单独估算，**不计入** B 阈值成本。宿主进程若无法访问 Docker API，可用 `EVAL_COST_JSON={task_id: amount}` 预查询（口径需同为 B 会话窗口）。
6. judge 缓存的键是 `expected_id + 输出 who/what/when 哈希`；命中缓存不产生新的模型调用。
7. 已知风险：judge 被冻结为 `max_tokens=256`；推理模型（deepseek-flash）的思考 token 可能占满额度导致 JSON 截断，截断按“不匹配”回退并计入失败，会拉低 F1。
8. 未验证项：全量 50 样本、真实 judge 在 `max_tokens=256` 下的稳定性、冻结阈值在真实 B 输出上的通过情况，均由 Lead 跑全量后确认。
