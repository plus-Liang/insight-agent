# D-427 查询理解评测（规则-only vs 规则+LLM）

本目录只评测 **QueryPlan（查询理解/路由）**：intent、材料时间筛选、scope、改口。
**不评测**检索召回、回答正确性、拒答、引用、最终页面体验——这些是下一层评测，当前数字不能代替它们。

## 数据集

- `dataset.jsonl`：99 条 = 90 条来自 B 真实会话（2026-12-23 之前、status=succeeded、去重；本轮改造当天的探针会话不计入）+ 9 条构造用例（口语、模糊时间、混合意图、改口、选中材料）。
- 每条 4 个槽位标签：`intent`、`time_kind`、`is_correction`、`scope_mode`。
- 26 条依赖历史/选中上下文（“他/这场/这段/这三份…”）；**Plan-only 评测无历史，先排除**，不计入准确率。剩余 73 条（64 真实 + 9 构造）。
- 3 条构造用例允许合理区间：`上周三` 允许 answer 或 clarify；混合意图允许带出 today 时间槽；改口允许 answer 或 clarify。
- 标签含义：`time_kind` 是**材料时间筛选**；内容里的“下周/本周五”应为 none，不能拿来筛材料。

## 运行

```powershell
cd D:\new\projects\insight-agent
.\.venv\Scripts\python.exe eval\query_plan\run_eval.py --mode rules
.\.venv\Scripts\python.exe eval\query_plan\run_eval.py --mode hybrid
```

- `rules`：当前规则层，不调模型。
- `hybrid`：规则未命中才经 A `/internal/agent/chat`，使用 A 内部 token 和 123 账号 task 1022 锚点；只评 QueryPlan，不调回答模型；会消耗少量 A 查询理解用量。
- 结果写 `report-rules.json` / `report-hybrid.json`；`failures` 是未命中标签的逐题明细。

## 2026-12-23 结果（n=73，26 条上下文题排除）

| 指标 | rules | hybrid |
|---|---:|---:|
| all_slot_accuracy（全部 4 槽） | 94.52% | **98.63%** |
| real_slot_accuracy（64 条真实） | 96.88% | **98.44%** |
| constructed_slot_accuracy（9 条） | 77.78% | **100%** |
| intent_accuracy | 95.89% | **98.63%** |
| time_accuracy | 98.63% | **100%** |
| correction_accuracy | 100% | 100% |
| scope_accuracy | 100% | 100% |
| rule_plan_rate | 63.01% | 63.01% |
| LLM 调用（73 题） | 0 | 28 |
| QueryPlan tokens | 0 | 27,929 |
| 平均/ p95 延迟（本机） | 0.0 / 0.0 ms | 624 / 1,888 ms |

- hybrid 的唯一失败：`退款申请一直压着不处理` 被 LLM 判成 clarify（期望 answer）；其余 72 条槽位命中。
- rules 的 4 个失败：`下周…` 内容时间被当材料时间而追问；乱码未澄清；`今天都录了啥？` 没识别为列表；`上周三` 未给出 explicit 日期。
- 因此当前 `AGENT_QUERY_PLAN_MIN_CONFIDENCE` 调为 **0.5**（原 0.65 会把 0.62 的 answer 误判低置信）；prompt 明确“默认 answer，不因没证据/没点名材料而 clarify”。

## 结论与边界

- 在这 73 条 Plan 层样本上，**hybrid 比 rules 高约 4.1 个百分点**；增益主要来自口语列表、`上周三` 日期、内容时间与乱码；代价是 37% 的题会多一次查询理解调用（平均 624ms、p95 1.9s，仅 QueryPlan，不含最终回答）。
- 样本来自一个真实账号（123）+ 管理员，90 条真实问法；不是多用户随机样本；**不能宣称“真实用户覆盖率”**。
- `rules` 是当前新规则层，不是改造前的旧 `_classify_intent` 实现；旧基线已删除，未单独重跑。
- 只有一次运行；LLM 有随机性；没有多轮/上下文、回答正确率、引用、检索召回、最终成本（人民币）数据。
- 下一步：把 26 条上下文题补上会话/选材后评测；再做带金标材料的检索/回答层评测（召回、答对/答错/拒答、引用核验），并固定重复次数。

**样本量 n=73（真实 64 + 构造 9）；上下文排除 26；这是 Plan 层评测，不是端到端问答质量评测。**
