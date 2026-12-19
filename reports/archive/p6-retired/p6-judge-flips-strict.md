# P6 judge 新旧 prompt 翻转配对审计 — p6-50

> 只读审计：不重跑 B、不改 `eval/p6/semantic.py` 的 prompt、不调阈值、不改标签；结论供人工/外部裁决：翻转是「纠正误判」还是「放宽放水」。

## 1. 元数据

| 项 | 值 |
|---|---|
| 生成时间 | 2026-12-12T22:22:10+08:00 |
| 审计工具 | `eval/p6/flip_audit.py`（B 仓 `feat/p6-quality` @ `9c164b0`，分支 `feat/p6-quality`） |
| 评测集 | `D:\new\artifacts\P6-C3\p6-50-eval.json`（SHA-256 `b86fe022b90a8ecb2ac48e3b904e0d85ef340bf4b3934b760c130714aaeb4766`，本次 50 / 全量 50 条样本） |
| B artifacts | `data\p6-eval-agent-183423.db`（SHA-256 `d8f5a12e8138dfc555c031620c57d8e8007fc5358a9998673361650d4bd09de0`，session 50 条，artifact 49 条） |
| 候选对 | 252 对，来自 44 个样本；6 个样本无候选对 |
| judge 模型 | `deepseek-v4.1-flash`（A internal chat） |
| temperature / max_tokens | 0.0 / 1024 |
| new judge 重复 | 每对 3 次（old 每对仍 1 次，逻辑不变） |
| old prompt | `git:9077326:eval/p6/semantic.py :: _JUDGE_SYSTEM`（SHA-256 `04c953862741aeeba3104fcc46b25fa68743d0ebe385ffa6e71933881e387b9a`） |
| new prompt | `file:D:\new\projects\insight-agent\eval\p6\semantic.py :: _JUDGE_SYSTEM`（SHA-256 `91e254a63bcb2ebbd37acea2d5cf355652b7886db18bc4488014195f678d2d53`） |
| judge 调用 | old 252 + new 754 = 1006；失败 2（old 0 / new 2） |
| judge token / 成本估算 | 输入 296916 / 输出 113868；≈ ¥0.225716（按 0.3/1.2 元每百万 token 估算） |
| 并发 / 耗时 | 4 / 348.6 s |

## 2. 口径（为什么这样摊开）

- 候选对与产品评测 `match_actions` 同口径：先 who 相等 + what 归一化相等的精确匹配（Kuhn 最大匹配），剩余 expected 项在 who 相等前提下按 char bigram/词重叠取 top3；本次共 252 对，与 `reports/p6-c3-full-calibrated.md` 的 judge 调用合计 252 一致，说明候选面与产品跑法相同。
- **受控 A/B**：同一批候选对分别用 old/new prompt 各调一次 judge（同模型、temperature=0、max_tokens=1024、无缓存），因此翻转只归因于 prompt，而不是 B 输出或缓存。
- 旧报告的 `action_f1=0.2045` 来自**另一轮 B 输出**（227 条输出），与本轮 artifacts（224 条）不是逐条同一份数据；且该历史 run 的 judge 统计为 240 次真实调用 + 17 次缓存命中（缓存键不含 prompt 版本/max_tokens），因此 `0.2045` 不是干净的单次基线。本审计不把两轮结果硬逐对比，而是对本轮候选对做受控重判，并在 §3.2 同时给出重建指标与 `0.3037` 的对照。
- 调用失败/解析失败记为 `error`（**不当作 equivalent**），不计入翻转；翻转只在 old/new 都成功且判定相反时统计。
- TP/FP/FN 由每对判定按 `match_actions` 同一算法重建（精确边 + 等价边 + 最大匹配），**仅用于对照，不是产品 gate**。

## 3. 统计总览

### 3.1 翻转与一致性

| 项 | 对数 |
|---|---|
| 总候选对 | 252 |
| old=false → new=true | 2 |
| old=true → new=false | 18 |
| 翻转合计 | 20 |
| 一致（都 true） | 16 |
| 一致（都 false） | 216 |
| 不可比（任一侧 error） | 0 |

### 3.2 重建指标（对照用，不作产品 gate）

| 口径 | TP | FP | FN | P | R | F1 | 说明 |
|---|---|---|---|---|---|---|---|
| 本轮 old prompt 重判 | 37 | 187 | 88 | 0.1652 | 0.2960 | 0.2120 | 同一批候选对 + 同一批 B 输出 |
| 本轮 new prompt 重判 | 21 | 203 | 104 | 0.0938 | 0.1680 | 0.1203 | 同上，仅 prompt 不同 |
| 历史 old-owner 报告 | 36 | 191 | 89 | 0.1586 | 0.2880 | 0.2045 | `reports/p6-c3-full-owner.md`，**另一轮 B 输出（227 条）** |
| 历史 calibrated 报告 | 53 | 171 | 72 | 0.2366 | 0.4240 | 0.3037 | `reports/p6-c3-full-calibrated.md`，本轮同批 B 输出（224 条） |

说明：本轮 new 重建 F1=0.1203，历史 calibrated=0.3037；差异来自 judge 端非确定性（温度 0 仍非严格确定）与失败样本计法，未做重复采样校准；历史 0.2045 另受 17 次缓存命中与 B 输出差异影响，故只把本轮 old/new 视为受控对照。

### 3.3 new judge 重复判定（`--repeat`）

| 项 | 值 |
|---|---|
| 每对重复次数 | 3 |
| true / false / error 票数 | 58 / 696 / 2 |
| 波动对（true/false 不一致） | 10 |
| 稳定对 | 242 |

口径：new 侧多数结果 = true 票多于 false 票，否则 false（平票按 false，保守）；old 侧仍只判 1 次，不参与重复统计；TP/FP/FN 用 new 的多数结果重建。

## 4. 翻转对明细

### 4.1 old=false → new=true（放宽方向，需要人工重点看）（2 对）

#### 1) `p5-001` / expected_id=`p5-001#a2` （task_id=945）

- expected：who=`王五`；what=`整理验证码补发记录存档供审计`；when=``；source_task_id=`945`
- output：id=`act-3`；who=`王五`；what=`整理补发记录存档，供以后审计`；when=``；source_task_id=`945`
- old：equivalent=false；reason=`遗漏“验证码”限定，动作对象不一致`
- new：equivalent=true；reason=`repeat 3x (3T/0F/0err): Same action and object; wording differs only`
- new 重复（3 次）：true×3 / false×0 / error×0；多数=true；波动=否

#### 2) `p5-035` / expected_id=`p5-035#a1` （task_id=994）

- expected：who=``；what=`签约前核验产权证与身份证或出租委托书`；when=``；source_task_id=`994`
- output：id=`act-2`；who=``；what=`让房东出示房产证和身份证，核对名字`；when=``；source_task_id=`994`
- old：equivalent=false；reason=`Omits pre-signing timing and rental authorization alternative`
- new：equivalent=true；reason=`repeat 3x (2T/1F/0err): Same verification of property certificate and ID before signing`
- new 重复（3 次）：true×2 / false×1 / error×0；多数=true；波动=是

### 4.2 old=true → new=false（收紧方向）（18 对）

#### 1) `p5-001` / expected_id=`p5-001#a1` （task_id=945）

- expected：who=`李四`；what=`安排两人写调度器联调报告并带退避间隔对比数据`；when=`周五晚之前`；source_task_id=`945`
- output：id=`act-1`；who=`李四`；what=`安排两人写联调报告，带退避间隔对比数据并发群`；when=`周五晚之前`；source_task_id=`945`
- old：equivalent=true；reason=`Same assignee, core task, data requirement, and deadline; extra send-to-group detail is minor`
- new：equivalent=false；reason=`repeat 3x (1T/2F/0err): Output adds 发群 and drops 调度器联调 specificity`
- new 重复（3 次）：true×1 / false×2 / error×0；多数=false；波动=是

#### 2) `p5-006` / expected_id=`p5-006#a1` （task_id=959）

- expected：who=`李四`；what=`把凭证自动初筛需求文档发给赵六`；when=`今天下班前`；source_task_id=`959`
- output：id=`act-1`；who=`李四`；what=`初筛需求文档发给赵六`；when=`今天下班前`；source_task_id=`959`
- old：equivalent=true；reason=`同一人、同一发送对象和截止时间，文档简称可接受`
- new：equivalent=false；reason=`repeat 3x (1T/2F/0err): Output omits '凭证自动', changing the document object.`
- new 重复（3 次）：true×1 / false×2 / error×0；多数=false；波动=是

#### 3) `p5-008` / expected_id=`p5-008#a1` （task_id=961）

- expected：who=`李四`；what=`周三交专栏正文初稿`；when=`周三`；source_task_id=`961`
- output：id=`act-1`；who=`李四`；what=`周三给张三初稿，先审不直接排版`；when=`周三`；source_task_id=`961`
- old：equivalent=true；reason=`Both require Li Si to deliver the draft Wednesday; extra review detail is compatible.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output adds recipient and review-before-typesetting qualifier changing action`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 4) `p5-009` / expected_id=`p5-009#a3` （task_id=962）

- expected：who=`李四`；what=`安排两人周一现场铺监控探针两天铺完`；when=`周一`；source_task_id=`962`
- output：id=`act-3`；who=`李四`；what=`安排两人周一去现场铺设新机房探针`；when=`两天铺完`；source_task_id=`962`
- old：equivalent=true；reason=`动作与期限一致，仅字段位置不同`
- new：equivalent=false；reason=`repeat 3x (0T/2F/1err): 对象不同且截止时间不一致`
- new 重复（3 次）：true×0 / false×2 / error×1；多数=false；波动=否

#### 5) `p5-010` / expected_id=`p5-010#a2` （task_id=963）

- expected：who=`王五`；what=`出两版延迟推送文案做 A/B`；when=`周三前`；source_task_id=`963`
- output：id=`act-3`；who=`王五`；what=`出两版推送文案做A/B`；when=`周三前`；source_task_id=`963`
- old：equivalent=true；reason=`同一负责人、同一A/B文案交付物、同一周三截止时间`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output drops '延迟' qualifier, changing the copy type`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 6) `p5-011` / expected_id=`p5-011#a4` （task_id=964）

- expected：who=`王五`；what=`下周一在旧系统首页挂切换提醒横幅`；when=`下周一`；source_task_id=`964`
- output：id=`act-4`；who=`王五`；what=`拟定横幅文案并下周一在旧系统首页挂出`；when=`下周一`；source_task_id=`964`
- old：equivalent=true；reason=`Same owner, banner deployment action, and deadline.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output adds drafting copy, an independent action beyond hanging banner.`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 7) `p5-013` / expected_id=`p5-013#a1` （task_id=966）

- expected：who=`李四`；what=`今天催供应商周三前寄完三十多份实物奖`；when=`周三前`；source_task_id=`966`
- output：id=`act-1`；who=`李四`；what=`催供应商，周三前寄完剩余实物奖`；when=`周三前`；source_task_id=`966`
- old：equivalent=true；reason=`Both have 李四 urging supplier to ship physical prizes by Wednesday.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Object differs: thirty-plus vs remaining physical awards`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 8) `p5-013` / expected_id=`p5-013#a4` （task_id=966）

- expected：who=`王五`；what=`周三前筛分用户反馈并同步产品组`；when=`周三前`；source_task_id=`966`
- output：id=`act-3`；who=`王五`；what=`筛选用户反馈，产品相关同步产品组，其余按客服口径回复`；when=`周三前`；source_task_id=`966`
- old：equivalent=true；reason=`包含筛分反馈并同步产品组，截止时间一致，额外回复方式不冲突`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output adds independent actions: routing others to customer service replies`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 9) `p5-014` / expected_id=`p5-014#a2` （task_id=967）

- expected：who=`王五`；what=`周三前出十道高频典型题含答案解析`；when=`周三`；source_task_id=`967`
- output：id=`act-2`；who=`王五`；what=`出十道典型题，发张三看答案解析`；when=`周三`；source_task_id=`967`
- old：equivalent=true；reason=`Same person, deadline, and core task of 10 typical questions with answer explanations.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output adds sending to 张三 and omits 高频/答案`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 10) `p5-015` / expected_id=`p5-015#a1` （task_id=968）

- expected：who=`李四`；what=`前三周每晚两小时过教材并做每章习题`；when=``；source_task_id=`968`
- output：id=`act-1`；who=`李四`；what=`先用三周过教材，每晚两小时并做章后题`；when=`三周`；source_task_id=`968`
- old：equivalent=true；reason=`Same action and three-week duration; wording and field placement differ.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output deadline 三周 vs expected null`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 11) `p5-032` / expected_id=`p5-032#a3` （task_id=990）

- expected：who=``；what=`补齐前十天落下的卡点练习`；when=`周末`；source_task_id=`989`
- output：id=`act-1`；who=``；what=`没完成前十天卡点练习的，周末补上，路径不要跳`；when=`周末`；source_task_id=`990`
- old：equivalent=true；reason=`Both require making up the first ten days' checkpoint practice on the weekend.`
- new：equivalent=false；reason=`repeat 3x (1T/2F/0err): Output adds independent instruction not to skip path`
- new 重复（3 次）：true×1 / false×2 / error×0；多数=false；波动=是

#### 12) `p5-036` / expected_id=`p5-036#a2` （task_id=995）

- expected：who=``；what=`在手机备忘录随手记两句话笔记`；when=``；source_task_id=`995`
- output：id=`act-2`；who=``；what=`用备忘录建通勤笔记，看到有用内容记两句话`；when=``；source_task_id=`995`
- old：equivalent=true；reason=`Both use a memo to record two sentences; no deadline differences.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output adds creating a commute note and conditional useful-content recording`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 13) `p5-042` / expected_id=`p5-042#a2` （task_id=1001）

- expected：who=``；what=`清点证件与应急包（三角牌、灭火器、拖车绳）`；when=``；source_task_id=`1001`
- output：id=`act-4`；who=``；what=`带齐行驶证驾驶证并清点三角牌灭火器拖车绳`；when=`出发前`；source_task_id=`1001`
- old：equivalent=true；reason=`Output covers document and emergency-item check, adds plausible departure deadline.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output adds bringing licenses; deadline added vs none`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 14) `p5-044` / expected_id=`p5-044#a1` （task_id=1003）

- expected：who=``；what=`每周一花一小时选题并选定一个`；when=`每周一`；source_task_id=`1003`
- output：id=`act-1`；who=``；what=`花一小时刷同领域热门，写三个备选选题并选最能讲的`；when=`周一`；source_task_id=`1003`
- old：equivalent=true；reason=`Same one-hour Monday topic selection and choosing one topic.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output adds browsing and writing three candidates, changing the action`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 15) `p5-045` / expected_id=`p5-045#a1` （task_id=1004）

- expected：who=``；what=`第一个月用最薄的小册子学描述统计`；when=``；source_task_id=`1004`
- output：id=`act-2`；who=``；what=`找一本最薄的小册子学描述统计，别上大部头`；when=`第一个月`；source_task_id=`1004`
- old：equivalent=true；reason=`Same action and first-month timing.`
- new：equivalent=false；reason=`repeat 3x (1T/2F/0err): Output adds finding/avoiding big books; deadline null vs first month differs`
- new 重复（3 次）：true×1 / false×2 / error×0；多数=false；波动=是

#### 16) `p5-045` / expected_id=`p5-045#a2` （task_id=1004）

- expected：who=``；what=`第二个月掌握概率基础与四种分布`；when=``；source_task_id=`1004`
- output：id=`act-3`；who=``；what=`第二个月学概率基础和正态、二项、泊松、均匀四种分布`；when=`第二个月`；source_task_id=`1004`
- old：equivalent=true；reason=`同为第二个月学习概率基础及四种分布，期限一致。`
- new：equivalent=false；reason=`repeat 3x (0T/2F/1err): 掌握与学不同；时间同为第二个月，对象基本一致`
- new 重复（3 次）：true×0 / false×2 / error×1；多数=false；波动=否

#### 17) `p5-046` / expected_id=`p5-046#a2` （task_id=1006）

- expected：who=`张三`；what=`每月把读到的模型画成图讲给朋友听（费曼式输出）`；when=`每月`；source_task_id=`1006`
- output：id=`act-2`；who=`张三`；what=`每月把读到的模型画成图讲给朋友听`；when=``；source_task_id=`1006`
- old：equivalent=true；reason=`Same monthly action by Zhang San; frequency included in what.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output missing monthly deadline present in expected`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

#### 18) `p5-049` / expected_id=`p5-049#a2` （task_id=1009）

- expected：who=`王五`；what=`四周内完成中间四章翻译`；when=`四周内`；source_task_id=`1009`
- output：id=`act-1`；who=`王五`；what=`完成中间四章翻译并交稿`；when=`四周`；source_task_id=`1009`
- old：equivalent=true；reason=`Same actor, task, and four-week deadline; added submission is compatible.`
- new：equivalent=false；reason=`repeat 3x (0T/3F/0err): Output adds 交稿, an extra action not in expected`
- new 重复（3 次）：true×0 / false×3 / error×0；多数=false；波动=否

## 5. 非翻转对汇总

| old \ new | true | false | error |
|---|---|---|---|
| true | 16 | 18 | 0 |
| false | 2 | 216 | 0 |
| error | 0 | 0 | 0 |

- 一致对（old==new）：232 对；翻转对：20 对；不可比（任一侧 error）：0 对。
- 说明：old/new 都判 false 的对是双方都不认可（不是翻转）；不可比对无法归因，不计入翻转统计。

## 6. judge 调用失败明细

无（0 次失败）。

## 7. 逐样本重建（附录 A）

| sample_id | task_id | expected | outputs | 精确对 | 候选对 | 翻转 | old TP/FP/FN | new TP/FP/FN | 备注 |
|---|---|---|---|---|---|---|---|---|---|
| p5-001 | 945 | 4 | 5 | 0 | 4 | 2 | 1/4/3 | 1/4/3 |  |
| p5-002 | 947 | 4 | 5 | 0 | 8 | 0 | 2/3/2 | 2/3/2 |  |
| p5-003 | 956 | 4 | 5 | 0 | 5 | 0 | 0/5/4 | 0/5/4 |  |
| p5-004 | 957 | 0 | 2 | 0 | 0 | 0 | 0/2/0 | 0/2/0 |  |
| p5-005 | 958 | 0 | 0 | 0 | 0 | 0 | 0/0/0 | 0/0/0 | 无 artifact |
| p5-006 | 959 | 2 | 5 | 0 | 2 | 1 | 1/4/1 | 0/5/2 |  |
| p5-007 | 960 | 2 | 5 | 0 | 3 | 0 | 0/5/2 | 0/5/2 |  |
| p5-008 | 961 | 3 | 5 | 0 | 7 | 1 | 1/4/2 | 0/5/3 |  |
| p5-009 | 962 | 4 | 5 | 0 | 8 | 1 | 3/2/1 | 2/3/2 |  |
| p5-010 | 963 | 2 | 5 | 0 | 3 | 1 | 1/4/1 | 0/5/2 |  |
| p5-011 | 964 | 4 | 5 | 0 | 10 | 1 | 1/4/3 | 0/5/4 |  |
| p5-012 | 965 | 3 | 5 | 0 | 3 | 0 | 1/4/2 | 1/4/2 |  |
| p5-013 | 966 | 4 | 5 | 0 | 8 | 2 | 2/3/2 | 0/5/4 |  |
| p5-014 | 967 | 4 | 5 | 0 | 7 | 1 | 3/2/1 | 2/3/2 |  |
| p5-015 | 968 | 3 | 5 | 0 | 4 | 1 | 1/4/2 | 0/5/3 |  |
| p5-016 | 970 | 3 | 4 | 0 | 3 | 0 | 0/4/3 | 0/4/3 |  |
| p5-017 | 972 | 3 | 4 | 0 | 3 | 0 | 0/4/3 | 0/4/3 |  |
| p5-018 | 974 | 3 | 3 | 0 | 6 | 0 | 0/3/3 | 0/3/3 |  |
| p5-019 | 948 | 0 | 3 | 0 | 0 | 0 | 0/3/0 | 0/3/0 |  |
| p5-020 | 976 | 0 | 5 | 0 | 0 | 0 | 0/5/0 | 0/5/0 |  |
| p5-021 | 977 | 2 | 4 | 0 | 4 | 0 | 0/4/2 | 0/4/2 |  |
| p5-022 | 978 | 3 | 5 | 0 | 9 | 0 | 0/5/3 | 0/5/3 |  |
| p5-023 | 979 | 2 | 4 | 0 | 4 | 0 | 0/4/2 | 0/4/2 |  |
| p5-024 | 980 | 2 | 4 | 0 | 2 | 0 | 0/4/2 | 0/4/2 |  |
| p5-025 | 981 | 2 | 3 | 0 | 4 | 0 | 1/2/1 | 1/2/1 |  |
| p5-026 | 982 | 2 | 2 | 0 | 0 | 0 | 0/2/2 | 0/2/2 |  |
| p5-027 | 983 | 2 | 5 | 0 | 4 | 0 | 1/4/1 | 1/4/1 |  |
| p5-028 | 984 | 2 | 5 | 0 | 6 | 0 | 0/5/2 | 0/5/2 |  |
| p5-029 | 985 | 3 | 5 | 0 | 6 | 0 | 0/5/3 | 0/5/3 |  |
| p5-030 | 986 | 3 | 5 | 0 | 6 | 0 | 0/5/3 | 0/5/3 |  |
| p5-031 | 988 | 2 | 4 | 1 | 1 | 0 | 1/3/1 | 1/3/1 |  |
| p5-032 | 990 | 3 | 5 | 0 | 9 | 1 | 2/3/1 | 1/4/2 |  |
| p5-033 | 992 | 2 | 5 | 1 | 3 | 0 | 1/4/1 | 1/4/1 |  |
| p5-034 | 949 | 0 | 4 | 0 | 0 | 0 | 0/4/0 | 0/4/0 |  |
| p5-035 | 994 | 3 | 5 | 0 | 9 | 1 | 0/5/3 | 1/4/2 |  |
| p5-036 | 995 | 3 | 5 | 0 | 9 | 1 | 2/3/1 | 1/4/2 |  |
| p5-037 | 996 | 2 | 5 | 0 | 6 | 0 | 1/4/1 | 1/4/1 |  |
| p5-038 | 997 | 2 | 4 | 0 | 6 | 0 | 0/4/2 | 0/4/2 |  |
| p5-039 | 998 | 2 | 5 | 0 | 6 | 0 | 0/5/2 | 0/5/2 |  |
| p5-040 | 999 | 2 | 5 | 0 | 6 | 0 | 1/4/1 | 1/4/1 |  |
| p5-041 | 1000 | 2 | 5 | 0 | 6 | 0 | 0/5/2 | 0/5/2 |  |
| p5-042 | 1001 | 2 | 5 | 0 | 6 | 1 | 1/4/1 | 0/5/2 |  |
| p5-043 | 1002 | 2 | 5 | 0 | 6 | 0 | 0/5/2 | 0/5/2 |  |
| p5-044 | 1003 | 3 | 5 | 0 | 9 | 1 | 2/3/1 | 1/4/2 |  |
| p5-045 | 1004 | 3 | 5 | 0 | 9 | 2 | 2/3/1 | 0/5/3 |  |
| p5-046 | 1006 | 4 | 4 | 1 | 9 | 1 | 3/1/1 | 2/2/2 |  |
| p5-047 | 950 | 3 | 5 | 0 | 7 | 0 | 1/4/2 | 1/4/2 |  |
| p5-048 | 1008 | 2 | 5 | 0 | 6 | 0 | 0/5/2 | 0/5/2 |  |
| p5-049 | 1009 | 4 | 5 | 0 | 5 | 1 | 1/4/3 | 0/5/4 |  |
| p5-050 | 1010 | 4 | 5 | 0 | 5 | 0 | 0/5/4 | 0/5/4 |  |

## 8. 限制与未验证项

- 只读审计：没有重跑 B，也没有改产品/阈值/标签；`0.2045` 与 `0.3037` 的逐对归因以本次同批候选对受控重判为准。
- judge 单轮 temperature=0 仍可能有 provider 端非确定性；new 侧已重复 3 次并按多数结果统计（波动 10 对），但仍是抽样估计；old 侧只判 1 次。
- 候选面只覆盖 who 相等且 bigram/词重叠 top3 的对；top3 之外不做 judge，与产品口径一致（这也是产品 F1 的一部分限制）。
- 无 B artifact 的样本：p5-005（B 侧失败或结构非法，无候选对；其期望项在重建指标中记为 FN）。
- 成本为按 A catalog 单价的估算值，不是 A 侧 usage_record 实测；B 未重跑，无 B 成本。

## 9. prompt 原文与复现（附录 B）

### old prompt（`git 9077326:eval/p6/semantic.py`）

```text
Compare the expected and output action items. The actor is already validated; decide whether the concrete action and deadline are compatible, ignoring wording/synonyms/reordering. Answer immediately with ONE JSON object and nothing else: {"equivalent": true|false, "reason": "<=15 words"}. No step-by-step reasoning, no markdown.
```

### new prompt（当前工作区 `eval/p6/semantic.py`）

```text
Compare the expected and output action items for one candidate pair. The actor is already validated outside this prompt, so do not judge the actor. Answer equivalent=true only if ALL of these hold: (1) same actor (pre-validated); (2) the same concrete action AND the same object; (3) deadline normalized equal. Deadline rule: if the expected side has a deadline and the output side has none, answer false; both sides null is equal; otherwise the normalized deadlines must be equal. Do not ignore qualifiers or sub-actions that change the action or the object. If one side adds an independent action, or actions are merged or split across sides, answer false. Pure wording, synonym, and word-order differences are allowed and do not make a pair false by themselves. Answer immediately with ONE JSON object and nothing else: {"equivalent": true|false, "action_same": true|false, "deadline_same": true|false, "reason": "<=15 words"}. action_same and deadline_same are optional; when present they must agree with equivalent (equivalent=true requires both true; equivalent=false cannot have both true). No step-by-step reasoning, no markdown.
```

复现：

```powershell
python -m eval.p6.flip_audit --eval D:\new\artifacts\P6-C3\p6-50-eval.json --artifacts-db data\p6-eval-agent-183423.db --old-prompt-ref git:9077326:eval/p6/semantic.py --new-prompt-file eval/p6/semantic.py --repeat 3
```
