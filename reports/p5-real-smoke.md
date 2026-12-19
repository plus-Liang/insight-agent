# P5-C7 评测报告 — p5-50

> 本报告是写码方自测输出，不是验收报告；评测结论由 Lead 验收 + 外部异构复核决定。

## 1. 运行元数据

| 项 | 值 |
|---|---|
| 生成时间 | 2026-12-11T10:33:51+08:00 |
| 运行模式 | SMOKE（--limit 抽样；不判定通过） |
| 评测集 | `D:\new\projects\insight-agent\evaluation\sets\p5-50.json`（dataset=p5-50 v1） |
| 评测集 SHA-256 | `6e66387af8d460bb1efcdd1370c44a7f92c4a41f1b2f92bb76ac0f3201578025` |
| 冻结 / 人工确认 | frozen=true / review_status=human-confirmed / reviewed_at=2026-12-11T09:56:13+08:00 |
| 阈值文件 SHA-256 | `4d65a9a874edc56964dee8f7dcceba98f2cb09069a263fa2692fe9b7d7524ac7`（frozen=true，run.py 只读，无覆盖入口） |
| 样本数 | 本次 2 / 全量 50 |
| --negative 注入 | 是（构造 1 条不达标样本） |
| B 仓库 HEAD | `a4e9981` |
| 总耗时 | 393.8 s |
| 报告文件 | `D:\new\projects\insight-agent\reports\p5-real-smoke.md` |

## 2. 结论

**NEGATIVE：--negative 注入不达标样本 → exit 1（证明 gate 会红）**

| # | 指标 | 数值 | 阈值 | 分子/分母 | 判定 | 说明 |
|---|---|---|---|---|---|---|
| 1 | 字段完整率 | 0.8000（4/5） | >= 0.8 | 4/5 | PASS | 分母 = 全部输出 action_items 数 |
| 2 | 行动项 F1 | F1=0.0000（P=0.0000 R=0.0000） | >= 0.7 | TP=0 FP=5 FN=8 | FAIL | 全样本累计；P=0.0000 R=0.0000 |
| 3 | 零编造率 | 0.0000（4/5） | == 1 | 4/5 | FAIL | valid/total；任一条来源无效 → 0 |
| 4 | 跨材料准确率 | 0.0000（0/3） | >= 0.8 | 0/3 | FAIL | 分母 = 10 条 cross 样本期望 source_task_id=M1 的 carry-over 总数 |
| 5 | 单次成本（元/样本） | 0.0004（合计 0.0008 / 2 条） | <= 0.2 | 0.0008 / 2 | FAIL | usage_record 不可用，未参与阈值判定；usage_record 查询失败：psql 退出码 1：permission denied while trying to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine；报告值为估算（B token × flash 输入价），不参与阈值判定 |
| 6 | P95 耗时（秒） | 7.2（n=2 次 B 会话） | <= 90 | n=2 | PASS | 分母 = 计入的 B 会话数（不含 --negative 注入样本） |

> 成本说明：usage_record 查询失败：psql 退出码 1：permission denied while trying to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine；报告值为估算（B token × flash 输入价），不参与阈值判定

## 3. 逐条明细

| sample_id | scene | goal | success | task_ids | actions | 字段完整 | TP/FP/FN | F1 | 来源 OK/总 | latency_s | cost_cny | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| p5-001 | meeting | action_items | yes | M1=927, M2=928 | 4 | 4/4 | 0/4/4 | 0.0000 | 4/4 | 7.57 | 0.0008 |  |
| p5-002 | meeting | weekly | no | — | 0 | 0/0 | 0/0/4 | 0.0000 | 0/0 | 0.00 | 0.0000 | AEvalError: A 返回异常：status=409 code=TASK_BUSY message=该任务正被其他操作锁定（可能在重新生成中），请稍后再试 |
| negative-injected | meeting | action_items | yes | M1=-1 | 1 | 0/1 | 0/1/0 | 0.0000 | 0/1 | 0.00 | — | negative 注入（非真实样本） |

## 4. 零编造：来源抽查清单（30 条抽样）

> 抽样规则：10 条 cross 样本全选 + 按评测集顺序补足到 30 条；逐条列出来源轮次/任务与解析结果，供人工核对。

### p5-001（meeting / action_items，来源 4/4）

| item_id | source_turn | source_task_id | 解析 | 来源行 / 任务 | 判定 | 原因 |
|---|---|---|---|---|---|---|
| 928-1 |  | 928 | task | task_id=928（任务存在） | OK | source_task_id=928 对应任务存在 |
| 928-2 |  | 928 | task | task_id=928（任务存在） | OK | source_task_id=928 对应任务存在 |
| 928-3 |  | 928 | task | task_id=928（任务存在） | OK | source_task_id=928 对应任务存在 |
| 928-4 |  | 928 | task | task_id=928（任务存在） | OK | source_task_id=928 对应任务存在 |

### p5-002（meeting / weekly，来源 0/0）

| item_id | source_turn | source_task_id | 解析 | 来源行 / 任务 | 判定 | 原因 |
|---|---|---|---|---|---|---|

### 违规明细（任一条即零编造 = 0）

| sample_id | item_id | 原因 |
|---|---|---|
| negative-injected | neg-1 | source_turn=999999 超出材料轮次 1..2 |

## 5. 跨材料明细（10 条 cross 样本）

| sample_id | 期望 M1 carry-over | 命中 | 准确率 | 逐项 |
|---|---|---|---|---|
| p5-001 | 2 | 0 | 0.0000 | a3=miss; a4=miss |
| p5-002 | 1 | 0 | 0.0000 | a3=miss |

## 6. 口径与已知限制

1. 评测集是**合成材料 + 用户逐条人工确认**（`frozen=true`、`review_status=human-confirmed`）；期望标签只来自冻结集，绝不用模型输出反填。
2. 场景强制：每条材料建 PASTE 任务后调用 A 的 `POST /api/v1/tasks/{id}/scene`（P3-C1 改判，**同步重跑结构化、不重跑 ASR**），并回读 `scene` 确认；若 A 端点形状变化，按实际 API 改 `eval/a_public.py` 并在 README 记录。
3. B 只拿到 A 的 summary/keypoints/todos + 同标签近邻未完成 todos，不拿 transcript；因此模型无法真正读取轮次，`source_turn` 的来源校验按「材料非空行轮次范围 / 任务是否存在」客观判定（任一条无效即零编造 0）。
4. F1 按 `what` + `who` 归一化（去标点/空白/大小写，中文保留）后**精确匹配**；期望 `who=null` 与输出空 who 视为相同，任何一侧不同即不匹配。
5. 跨材料准确率分母 = 期望 `source_task_id="M1"` 的 carry-over 总数；输出必须 `source_task_id` 映射到 M1 的实际 task_id 且 who/what 匹配才计命中。
6. 成本只计 A `usage_record(source='agent')`（B 经 A 内部代理的 LLM 调用），A 建任务/改判产生的 `source='task'` 用量不计入；无 DB 时报告展示估算值，但成本阈值必须由 usage_record 判定。
7. P95 是 B CLI 子进程墙钟耗时（含 Python 启动），**不含 A 转写/建任务**；`--negative` 注入样本不计入 P95。
8. A 的 internal todos 字段为 `owner/deadline`，B 的 `app/tools/normalize.py` 白名单读的是 `who/when`；若跨材料搬运时 who/when 丢失，本 harness 如实计为不匹配，**不改 B 业务代码**（写码方无权在本卡修）。
9. `--limit N` 是 smoke：报告标 SMOKE、不判定通过；`--negative` 构造一条来源不存在的行动项，证明 gate 会红（exit 1）。

## 7. 复现命令

```powershell
$env:EVAL_A_BASE_URL = "http://127.0.0.1:8080"
$env:EVAL_A_TOKEN = "<A 的 API_TOKEN 或账号令牌>"
$env:EVAL_A_USER_ID = "1"
$env:AGENT_INTERNAL_TOKEN = "<A 的 AGENT_INTERNAL_TOKEN>"
$env:EVAL_DB_CONTAINER = "meeting-notes-postgres-1"   # 只读 usage_record；不配则成本仅估算
$env:EVAL_DB_USER = "mn"
$env:EVAL_DB_NAME = "meetingnotes"
python eval/run.py --set 50 --out reports/p5-2026-12-11.md
```

