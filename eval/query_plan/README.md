# D-427 查询理解评测（规则-only vs 规则+LLM）

本目录只评测 **QueryPlan（查询理解/路由）**：intent、材料时间筛选、scope、改口。
**不评测**检索召回、回答正确性、拒答、引用、最终页面体验——端到端小样本见 `../end_to_end/`。

## 数据集

- `dataset.jsonl`：99 条 = 90 条来自 B 真实会话（2026-12-23 之前、status=succeeded、去重；当天真栈探针不计入）+ 9 条构造用例。
- 真实记录带**真实会话上下文**：若是多选会话则填 `selected_ids`；若同 `conversation_id` 有更早成功会话则填 `history`（B `_load_history` 的 question/summary/material_ids，最近 8 条）；`user_id`/`anchor` 取会话实际归属，避免评测用错账号/锚点。
- 每条 4 个槽位标签：`intent`、`time_kind`、`is_correction`、`scope_mode`。
- 26 条原本依赖历史/选中上下文；补齐后 **17 条可评**，仍 9 条（自动检索且无更早历史）排除；**有效 90 = 81 真实 + 9 构造**。
- 3 条构造用例允许合理区间：`上周三` 允许 answer 或 clarify；混合意图允许带出 today 时间槽；改口允许 answer 或 clarify；选中材料+时间允许 clarify 时保留时间槽。
- 标签含义：`time_kind` 是**材料时间筛选**；内容里的“下周/本周五”应为 none，不能拿来筛材料。

## 运行

```powershell
cd D:\new\projects\insight-agent
.\.venv\Scripts\python.exe eval\query_plan\run_eval.py --mode rules
.\.venv\Scripts\python.exe eval\query_plan\run_eval.py --mode hybrid
```

- `rules`：当前规则层，不调模型。
- `hybrid`：规则未命中才经 A `/internal/agent/chat`；按记录使用实际用户/锚点（真实材料会话用会话语料），只评 QueryPlan，不调回答模型；会消耗少量 A 查询理解用量。
- 结果写 `report-rules.json` / `report-hybrid.json`；`failures` 是未命中标签的逐题明细。

## 2026-12-23 结果（有效 n=90；81 真实 + 9 构造；9 条无上下文排除）

| 指标 | rules | hybrid |
|---|---:|---:|
| all_slot_accuracy（全部 4 槽） | 95.56% | **100%** |
| real_slot_accuracy（81 条真实） | 97.53% | **100%** |
| constructed_slot_accuracy（9 条） | 77.78% | **100%** |
| intent_accuracy | 96.67% | **100%** |
| time_accuracy | 98.89% | **100%** |
| correction_accuracy | 100% | 100% |
| scope_accuracy | 100% | 100% |
| rule_plan_rate | 67.78% | 67.78% |
| LLM 调用（90 题） | 0 | 29 |
| QueryPlan tokens | 0 | 30,618 |
| 平均/ p95 延迟（本机） | 0.0 / 0.0 ms | 491 / 1,814 ms |

- hybrid 本次 0 失败；规则 4 个失败：
  - 两条真实题：`下周需要发群的两件事`、`这三份材料里，本周五前必须完成的`——选中材料 + 内容截止日期，规则仍当材料时间冲突而追问；hybrid 经 LLM 判断为内容时间并回答（保留选中）。
  - 两条构造题：`今天都录了啥？`（口语列表）、`上周三那个会`（需 explicit 日期）；hybrid 通过。
- 依据评测做的调整：`AGENT_QUERY_PLAN_MIN_CONFIDENCE` 0.65→0.5；prompt 默认 answer、严格区分 chat/answer、区分材料时间/内容时间；选中+时间先交给 LLM（无 LLM 才回退追问）；多问号混合意图先澄清；纯标点乱码先澄清。

## 结论与边界

- 在本轮样本（n=90，真实 81）上，hybrid 相对 rules 提升约 4.4 个百分点（95.56→100）；代价是 32% 的题多一次查询理解调用（平均 491ms、p95 1.8s，仅 QueryPlan，不含最终回答）。
- 样本来自单个真实账号（123）+ 管理员，90 条真实问法；**不是多用户随机样本，不能宣称“真实用户覆盖率”**。
- `rules` 是当前新规则层，不是改造前的旧 `_classify_intent` 实现；旧实现已删除，未单独重跑。
- 只跑了一次；LLM 有随机性；9 条无上下文题仍排除；**Plan 层 100% 不代表回答正确率**。
- 下一步/并行：`../end_to_end/` 是 7 条选中/自动检索 1022 的小样本（source/keyword/quote/latency），不是统计显著评测；还需要更大金标集、拒答与引用核验、多轮上下文评测。

**样本量 n=90（真实 81 + 构造 9）；无上下文排除 9；这是 Plan 层评测。**
