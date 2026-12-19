# P6 judge 新旧 prompt 翻转配对审计 — p6-50

> 只读审计：不重跑 B、不改 `eval/p6/semantic.py` 的 prompt、不调阈值、不改标签；结论供人工/外部裁决：翻转是「纠正误判」还是「放宽放水」。

## 1. 元数据

| 项 | 值 |
|---|---|
| 生成时间 | 2026-12-12T21:44:38+08:00 |
| 审计工具 | `eval/p6/flip_audit.py`（B 仓 `feat/p6-quality` @ `6ae049b`，分支 `feat/p6-quality`） |
| 评测集 | `D:\new\artifacts\P6-C3\p6-50-eval.json`（SHA-256 `b86fe022b90a8ecb2ac48e3b904e0d85ef340bf4b3934b760c130714aaeb4766`，本次 50 / 全量 50 条样本） |
| B artifacts | `D:\new\projects\insight-agent\data\p6-eval-agent-183423.db`（SHA-256 `d8f5a12e8138dfc555c031620c57d8e8007fc5358a9998673361650d4bd09de0`，session 50 条，artifact 49 条） |
| 候选对 | 252 对，来自 44 个样本；6 个样本无候选对 |
| judge 模型 | `deepseek-v4.1-flash`（A internal chat） |
| temperature / max_tokens | 0.0 / 1024 |
| old prompt | `git:9077326:eval/p6/semantic.py :: _JUDGE_SYSTEM`（SHA-256 `04c953862741aeeba3104fcc46b25fa68743d0ebe385ffa6e71933881e387b9a`） |
| new prompt | `file:D:\new\projects\insight-agent\eval\p6\semantic.py :: _JUDGE_SYSTEM`（SHA-256 `44ce86945cac82c8f4b1984d98ab297517d42ae3310651c2367059e3bc98d600`） |
| judge 调用 | old 250 + new 250 = 500；失败 4（old 2 / new 2） |
| judge token / 成本估算 | 输入 94278 / 输出 66510；≈ ¥0.108095（按 0.3/1.2 元每百万 token 估算） |
| 并发 / 耗时 | 4 / 187.9 s |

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
| old=false → new=true | 24 |
| old=true → new=false | 0 |
| 翻转合计 | 24 |
| 一致（都 true） | 32 |
| 一致（都 false） | 192 |
| 不可比（任一侧 error） | 4 |

### 3.2 重建指标（对照用，不作产品 gate）

| 口径 | TP | FP | FN | P | R | F1 | 说明 |
|---|---|---|---|---|---|---|---|
| 本轮 old prompt 重判 | 35 | 189 | 90 | 0.1562 | 0.2800 | 0.2006 | 同一批候选对 + 同一批 B 输出 |
| 本轮 new prompt 重判 | 59 | 165 | 66 | 0.2634 | 0.4720 | 0.3381 | 同上，仅 prompt 不同 |
| 历史 old-owner 报告 | 36 | 191 | 89 | 0.1586 | 0.2880 | 0.2045 | `reports/p6-c3-full-owner.md`，**另一轮 B 输出（227 条）** |
| 历史 calibrated 报告 | 53 | 171 | 72 | 0.2366 | 0.4240 | 0.3037 | `reports/p6-c3-full-calibrated.md`，本轮同批 B 输出（224 条） |

说明：本轮 new 重建 F1=0.3381，历史 calibrated=0.3037；差异来自 judge 端非确定性（温度 0 仍非严格确定）与失败样本计法，未做重复采样校准；历史 0.2045 另受 17 次缓存命中与 B 输出差异影响，故只把本轮 old/new 视为受控对照。

## 4. 翻转对明细

### 4.1 old=false → new=true（放宽方向，需要人工重点看）（24 对）

#### 1) `p5-001` / expected_id=`p5-001#a1` （task_id=945）

- expected：who=`李四`；what=`安排两人写调度器联调报告并带退避间隔对比数据`；when=`周五晚之前`；source_task_id=`945`
- output：id=`act-1`；who=`李四`；what=`安排两人写联调报告，带退避间隔对比数据并发群`；when=`周五晚之前`；source_task_id=`945`
- old：equivalent=false；reason=`输出缺少“调度器”且多了发群要求`
- new：equivalent=true；reason=`Same assignment and deadline; minor wording differences only`

#### 2) `p5-001` / expected_id=`p5-001#a2` （task_id=945）

- expected：who=`王五`；what=`整理验证码补发记录存档供审计`；when=``；source_task_id=`945`
- output：id=`act-3`；who=`王五`；what=`整理补发记录存档，供以后审计`；when=``；source_task_id=`945`
- old：equivalent=false；reason=`输出漏掉“验证码”，动作对象不完整`
- new：equivalent=true；reason=`Same person and task; audit archiving matches`

#### 3) `p5-002` / expected_id=`p5-002#a2` （task_id=947）

- expected：who=`王五`；what=`周五前交直播预告文案，素材缺口用库存图补`；when=`周五前`；source_task_id=`947`
- output：id=`act-4`；who=`王五`；what=`周五前提交直播预告文案`；when=`周五之前`；source_task_id=`947`
- old：equivalent=false；reason=`遗漏用库存图补素材缺口的要求`
- new：equivalent=true；reason=`Same person, same copy submission, compatible Friday deadline.`

#### 4) `p5-002` / expected_id=`p5-002#a4` （task_id=947）

- expected：who=`赵六`；what=`渠道拆分口径初版在群内过审后再实现`；when=`周三周四`；source_task_id=`947`
- output：id=`act-3`；who=`赵六`；what=`按原计划周三周四推进渠道拆分`；when=`周三周四`；source_task_id=`947`
- old：equivalent=false；reason=`Output omits group review prerequisite before implementation`
- new：equivalent=true；reason=`Both advance channel split on Wed/Thu; review detail is non-essential.`

#### 5) `p5-010` / expected_id=`p5-010#a2` （task_id=963）

- expected：who=`王五`；what=`出两版延迟推送文案做 A/B`；when=`周三前`；source_task_id=`963`
- output：id=`act-3`；who=`王五`；what=`出两版推送文案做A/B`；when=`周三前`；source_task_id=`963`
- old：equivalent=false；reason=`输出遗漏“延迟”，动作对象不一致`
- new：equivalent=true；reason=`Same person, same two-version push copy A/B task, same deadline.`

#### 6) `p5-011` / expected_id=`p5-011#a3` （task_id=964）

- expected：who=`王五`；what=`明天发全员培训邮件与速查手册`；when=`明天`；source_task_id=`964`
- output：id=`act-3`；who=`王五`；what=`写完速查手册并发全员邮件`；when=`明天`；source_task_id=`964`
- old：equivalent=false；reason=`Output adds writing the manual; expected only sending it.`
- new：equivalent=true；reason=`Same person, manual and all-staff email by tomorrow`

#### 7) `p5-013` / expected_id=`p5-013#a1` （task_id=966）

- expected：who=`李四`；what=`今天催供应商周三前寄完三十多份实物奖`；when=`周三前`；source_task_id=`966`
- output：id=`act-1`；who=`李四`；what=`催供应商，周三前寄完剩余实物奖`；when=`周三前`；source_task_id=`966`
- old：equivalent=false；reason=`Output omits specific thirty-plus quantity and says remaining instead.`
- new：equivalent=true；reason=`Same person, supplier shipping awards before Wednesday`

#### 8) `p5-013` / expected_id=`p5-013#a4` （task_id=966）

- expected：who=`王五`；what=`周三前筛分用户反馈并同步产品组`；when=`周三前`；source_task_id=`966`
- output：id=`act-3`；who=`王五`；what=`筛选用户反馈，产品相关同步产品组，其余按客服口径回复`；when=`周三前`；source_task_id=`966`
- old：equivalent=false；reason=`Output adds extra customer-service reply action not in expected.`
- new：equivalent=true；reason=`Same action: filter user feedback and share product items by Wednesday`

#### 9) `p5-014` / expected_id=`p5-014#a2` （task_id=967）

- expected：who=`王五`；what=`周三前出十道高频典型题含答案解析`；when=`周三`；source_task_id=`967`
- output：id=`act-2`；who=`王五`；what=`出十道典型题，发张三看答案解析`；when=`周三`；source_task_id=`967`
- old：equivalent=false；reason=`Missing high-frequency and changes deliverable to sending to Zhang San`
- new：equivalent=true；reason=`Same person, ten typical questions with answer explanations by Wednesday.`

#### 10) `p5-018` / expected_id=`p5-018#a1` （task_id=974）

- expected：who=``；what=`本周内推完极限与连续讲义剩余的全部例题`；when=`本周`；source_task_id=`974`
- output：id=`act-1`；who=``；what=`推完四十道讲义例题`；when=`这周`；source_task_id=`974`
- old：equivalent=false；reason=`Scope differs: all remaining limits/continuity examples vs forty examples.`
- new：equivalent=true；reason=`Both mean finish remaining handout examples this week; 40 matches all remaining.`

#### 11) `p5-021` / expected_id=`p5-021#a2` （task_id=977）

- expected：who=``；what=`完成退货原因分布透视表并用值筛选只看占比超百分之五的原因`；when=`周日前`；source_task_id=`977`
- output：id=`act-2`；who=``；what=`第三张透视表用值筛选只看占比超过5%的原因`；when=``；source_task_id=`977`
- old：equivalent=false；reason=`Output omits Sunday deadline and specific return reason pivot table.`
- new：equivalent=true；reason=`Same pivot value-filter >5%; no conflicting deadline.`

#### 12) `p5-022` / expected_id=`p5-022#a3` （task_id=978）

- expected：who=`张三`；what=`两周后带新体测数据复诊调整计划`；when=`两周后`；source_task_id=`978`
- output：id=`act-4`；who=`张三`；what=`带新体测数据来复测`；when=`两周后`；source_task_id=`978`
- old：equivalent=false；reason=`Output only retests; expected includes follow-up visit to adjust plan.`
- new：equivalent=true；reason=`Same person, same follow-up with new data in two weeks`

#### 13) `p5-023` / expected_id=`p5-023#a1` （task_id=979）

- expected：who=``；what=`两周内提交第一个 PR 并在群里同步链接`；when=`两周内`；source_task_id=`979`
- output：id=`act-1`；who=``；what=`提交自己的第一个 PR`；when=`两周内`；source_task_id=`979`
- old：equivalent=false；reason=`Missing requirement to sync PR link in group`
- new：equivalent=true；reason=`Same core action and deadline; link sharing is extra detail`

#### 14) `p5-028` / expected_id=`p5-028#a1` （task_id=984）

- expected：who=``；what=`同一线稿完成清晨、黄昏、深夜三套配色，周三、周五、周日各交一套`；when=`周三、周五、周日`；source_task_id=`984`
- output：id=`act-1`；who=``；what=`同一张线稿完成清晨、黄昏、深夜三套配色`；when=``；source_task_id=`984`
- old：equivalent=false；reason=`Output omits the required Wednesday, Friday, Sunday submission deadlines.`
- new：equivalent=true；reason=`Same three color schemes; no conflicting deadline`

#### 15) `p5-029` / expected_id=`p5-029#a3` （task_id=985）

- expected：who=``；what=`工作日两小时、周末四小时学习并在群打卡时长截图`；when=`每天`；source_task_id=`985`
- output：id=`act-4`；who=``；what=`工作日每天学两小时，周末每天学四小时`；when=``；source_task_id=`985`
- old：equivalent=false；reason=`Missing group check-in with duration screenshot.`
- new：equivalent=true；reason=`Same study hours by weekday/weekend; check-in detail omitted.`

#### 16) `p5-035` / expected_id=`p5-035#a1` （task_id=994）

- expected：who=``；what=`签约前核验产权证与身份证或出租委托书`；when=``；source_task_id=`994`
- output：id=`act-3`；who=``；what=`二房东要看出租委托书`；when=``；source_task_id=`994`
- old：equivalent=false；reason=`Output only requires rental authorization, missing property certificate/ID verification.`
- new：equivalent=true；reason=`Both require verifying rental authorization before signing.`

#### 17) `p5-035` / expected_id=`p5-035#a1` （task_id=994）

- expected：who=``；what=`签约前核验产权证与身份证或出租委托书`；when=``；source_task_id=`994`
- output：id=`act-2`；who=``；what=`让房东出示房产证和身份证，核对名字`；when=``；source_task_id=`994`
- old：equivalent=false；reason=`Missing signing deadline and rental authorization alternative`
- new：equivalent=true；reason=`Both verify property ownership and ID before signing`

#### 18) `p5-036` / expected_id=`p5-036#a1` （task_id=995）

- expected：who=``；what=`通勤听故事型或访谈型音频学知识`；when=``；source_task_id=`995`
- output：id=`act-1`；who=``；what=`听书选故事型或访谈型`；when=``；source_task_id=`995`
- old：equivalent=false；reason=`Missing commute context and learning purpose; output only selects audiobook type`
- new：equivalent=true；reason=`Both describe listening to story/interview audio; no deadline.`

#### 19) `p5-038` / expected_id=`p5-038#a2` （task_id=997）

- expected：who=``；what=`把删除的段落换成可验证事实，让每段字都证明能力或靠谱`；when=``；source_task_id=`997`
- output：id=`act-1`；who=``；what=`将自我评价中的形容词换成可验证事实`；when=``；source_task_id=`997`
- old：equivalent=false；reason=`Different target: deleted paragraph vs adjectives in self-evaluation`
- new：equivalent=true；reason=`Both replace unverifiable wording with verifiable facts.`

#### 20) `p5-039` / expected_id=`p5-039#a1` （task_id=998）

- expected：who=``；what=`按三个不买原则采购首次露营装备`；when=``；source_task_id=`998`
- output：id=`act-2`；who=``；what=`第一次露营先带一张折叠桌、两把椅子，不买整套桌椅厨具`；when=``；source_task_id=`998`
- old：equivalent=false；reason=`Output narrows to table and chairs, not three no-buy principles`
- new：equivalent=true；reason=`Both concern first-camping gear and avoiding buying a full set.`

#### 21) `p5-047` / expected_id=`p5-047#a1` （task_id=950）

- expected：who=`王师傅`；what=`周三前完成充电桩方案与报价`；when=`周三前`；source_task_id=`950`
- output：id=`act-1`；who=`王师傅`；what=`给出充电桩报价`；when=`周三前`；source_task_id=`950`
- old：equivalent=false；reason=`缺少充电桩方案，仅包含报价`
- new：equivalent=true；reason=`same person, quote deliverable, same Wednesday deadline`

#### 22) `p5-049` / expected_id=`p5-049#a4` （task_id=1009）

- expected：who=`张三`；what=`翻译附录 B 并对每章交稿一周内给复审意见`；when=``；source_task_id=`1009`
- output：id=`act-3`；who=`张三`；what=`翻译附录B`；when=``；source_task_id=`1009`
- old：equivalent=false；reason=`Output omits required review comments after each chapter submission.`
- new：equivalent=true；reason=`Both center on translating Appendix B by Zhang San`

#### 23) `p5-050` / expected_id=`p5-050#a1` （task_id=1010）

- expected：who=`王五`；what=`周五前交试吃摊设备清单并办理卫生许可`；when=`周五前`；source_task_id=`1010`
- output：id=`act-2`；who=`王五`；what=`提交试吃摊设备清单`；when=`周五前`；source_task_id=`1010`
- old：equivalent=false；reason=`输出遗漏办理卫生许可`
- new：equivalent=true；reason=`Same core action: Wang Wu submits equipment list by Friday`

#### 24) `p5-050` / expected_id=`p5-050#a3` （task_id=1010）

- expected：who=`赵六`；what=`下周五前再征集两家手作摊主，凑不满则减两个摊位`；when=`下周五`；source_task_id=`1010`
- output：id=`act-4`；who=`赵六`；what=`再发一轮手作摊主征集`；when=`下周五`；source_task_id=`1010`
- old：equivalent=false；reason=`Output omits recruiting two more and contingency of reducing two stalls`
- new：equivalent=true；reason=`Same person, same action of recruiting makers, same deadline.`

### 4.2 old=true → new=false（收紧方向）（0 对）

无。

## 5. 非翻转对汇总

| old \ new | true | false | error |
|---|---|---|---|
| true | 32 | 0 | 0 |
| false | 24 | 192 | 2 |
| error | 2 | 0 | 0 |

- 一致对（old==new）：224 对；翻转对：24 对；不可比（任一侧 error）：4 对。
- 说明：old/new 都判 false 的对是双方都不认可（不是翻转）；不可比对无法归因，不计入翻转统计。

## 6. judge 调用失败明细

| sample_id | expected_id | output_id | 失败侧 | 错误 |
|---|---|---|---|---|
| p5-006 | p5-006#a2 | act-3 | new | judge 输出不是合法 JSON |
| p5-045 | p5-045#a1 | act-1 | old | judge 输出不是合法 JSON |
| p5-047 | p5-047#a1 | act-2 | new | judge 输出不是合法 JSON |
| p5-047 | p5-047#a2 | act-3 | old | judge 输出不是合法 JSON |

## 7. 逐样本重建（附录 A）

| sample_id | task_id | expected | outputs | 精确对 | 候选对 | 翻转 | old TP/FP/FN | new TP/FP/FN | 备注 |
|---|---|---|---|---|---|---|---|---|---|
| p5-001 | 945 | 4 | 5 | 0 | 4 | 2 | 0/5/4 | 2/3/2 |  |
| p5-002 | 947 | 4 | 5 | 0 | 8 | 2 | 2/3/2 | 4/1/0 |  |
| p5-003 | 956 | 4 | 5 | 0 | 5 | 0 | 0/5/4 | 0/5/4 |  |
| p5-004 | 957 | 0 | 2 | 0 | 0 | 0 | 0/2/0 | 0/2/0 |  |
| p5-005 | 958 | 0 | 0 | 0 | 0 | 0 | 0/0/0 | 0/0/0 | 无 artifact |
| p5-006 | 959 | 2 | 5 | 0 | 2 | 0 | 1/4/1 | 1/4/1 |  |
| p5-007 | 960 | 2 | 5 | 0 | 3 | 0 | 0/5/2 | 0/5/2 |  |
| p5-008 | 961 | 3 | 5 | 0 | 7 | 0 | 1/4/2 | 1/4/2 |  |
| p5-009 | 962 | 4 | 5 | 0 | 8 | 0 | 3/2/1 | 3/2/1 |  |
| p5-010 | 963 | 2 | 5 | 0 | 3 | 1 | 0/5/2 | 1/4/1 |  |
| p5-011 | 964 | 4 | 5 | 0 | 10 | 1 | 1/4/3 | 2/3/2 |  |
| p5-012 | 965 | 3 | 5 | 0 | 3 | 0 | 1/4/2 | 1/4/2 |  |
| p5-013 | 966 | 4 | 5 | 0 | 8 | 2 | 0/5/4 | 2/3/2 |  |
| p5-014 | 967 | 4 | 5 | 0 | 7 | 1 | 2/3/2 | 3/2/1 |  |
| p5-015 | 968 | 3 | 5 | 0 | 4 | 0 | 1/4/2 | 1/4/2 |  |
| p5-016 | 970 | 3 | 4 | 0 | 3 | 0 | 1/3/2 | 1/3/2 |  |
| p5-017 | 972 | 3 | 4 | 0 | 3 | 0 | 0/4/3 | 0/4/3 |  |
| p5-018 | 974 | 3 | 3 | 0 | 6 | 1 | 0/3/3 | 1/2/2 |  |
| p5-019 | 948 | 0 | 3 | 0 | 0 | 0 | 0/3/0 | 0/3/0 |  |
| p5-020 | 976 | 0 | 5 | 0 | 0 | 0 | 0/5/0 | 0/5/0 |  |
| p5-021 | 977 | 2 | 4 | 0 | 4 | 1 | 0/4/2 | 1/3/1 |  |
| p5-022 | 978 | 3 | 5 | 0 | 9 | 1 | 1/4/2 | 2/3/1 |  |
| p5-023 | 979 | 2 | 4 | 0 | 4 | 1 | 0/4/2 | 1/3/1 |  |
| p5-024 | 980 | 2 | 4 | 0 | 2 | 0 | 0/4/2 | 0/4/2 |  |
| p5-025 | 981 | 2 | 3 | 0 | 4 | 0 | 1/2/1 | 1/2/1 |  |
| p5-026 | 982 | 2 | 2 | 0 | 0 | 0 | 0/2/2 | 0/2/2 |  |
| p5-027 | 983 | 2 | 5 | 0 | 4 | 0 | 1/4/1 | 1/4/1 |  |
| p5-028 | 984 | 2 | 5 | 0 | 6 | 1 | 0/5/2 | 1/4/1 |  |
| p5-029 | 985 | 3 | 5 | 0 | 6 | 1 | 0/5/3 | 1/4/2 |  |
| p5-030 | 986 | 3 | 5 | 0 | 6 | 0 | 0/5/3 | 0/5/3 |  |
| p5-031 | 988 | 2 | 4 | 1 | 1 | 0 | 1/3/1 | 1/3/1 |  |
| p5-032 | 990 | 3 | 5 | 0 | 9 | 0 | 2/3/1 | 2/3/1 |  |
| p5-033 | 992 | 2 | 5 | 1 | 3 | 0 | 1/4/1 | 1/4/1 |  |
| p5-034 | 949 | 0 | 4 | 0 | 0 | 0 | 0/4/0 | 0/4/0 |  |
| p5-035 | 994 | 3 | 5 | 0 | 9 | 2 | 0/5/3 | 1/4/2 |  |
| p5-036 | 995 | 3 | 5 | 0 | 9 | 1 | 2/3/1 | 3/2/0 |  |
| p5-037 | 996 | 2 | 5 | 0 | 6 | 0 | 1/4/1 | 1/4/1 |  |
| p5-038 | 997 | 2 | 4 | 0 | 6 | 1 | 0/4/2 | 1/3/1 |  |
| p5-039 | 998 | 2 | 5 | 0 | 6 | 1 | 0/5/2 | 1/4/1 |  |
| p5-040 | 999 | 2 | 5 | 0 | 6 | 0 | 1/4/1 | 1/4/1 |  |
| p5-041 | 1000 | 2 | 5 | 0 | 6 | 0 | 0/5/2 | 0/5/2 |  |
| p5-042 | 1001 | 2 | 5 | 0 | 6 | 0 | 1/4/1 | 1/4/1 |  |
| p5-043 | 1002 | 2 | 5 | 0 | 6 | 0 | 0/5/2 | 0/5/2 |  |
| p5-044 | 1003 | 3 | 5 | 0 | 9 | 0 | 2/3/1 | 2/3/1 |  |
| p5-045 | 1004 | 3 | 5 | 0 | 9 | 0 | 2/3/1 | 2/3/1 |  |
| p5-046 | 1006 | 4 | 4 | 1 | 9 | 0 | 3/1/1 | 3/1/1 |  |
| p5-047 | 950 | 3 | 5 | 0 | 7 | 1 | 1/4/2 | 3/2/0 |  |
| p5-048 | 1008 | 2 | 5 | 0 | 6 | 0 | 0/5/2 | 0/5/2 |  |
| p5-049 | 1009 | 4 | 5 | 0 | 5 | 1 | 1/4/3 | 2/3/2 |  |
| p5-050 | 1010 | 4 | 5 | 0 | 5 | 2 | 1/4/3 | 3/2/1 |  |

## 8. 限制与未验证项

- 只读审计：没有重跑 B，也没有改产品/阈值/标签；`0.2045` 与 `0.3037` 的逐对归因以本次同批候选对受控重判为准。
- judge 单轮 temperature=0 仍可能有 provider 端非确定性；未做重复采样，因此个别对可能与历史 run 判定不同。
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
Compare the expected and output action items. The actor is already validated; decide whether they describe the SAME core action with a compatible deadline. Ignore wording, synonyms, reordering, extra context, and non-essential detail omitted by either side. Deadlines that refer to the same day/week/period in different words are compatible. Only answer false when the concrete action is materially different or the deadline is clearly different. Answer immediately with ONE JSON object and nothing else: {"equivalent": true|false, "reason": "<=15 words"}. No step-by-step reasoning, no markdown.
```

复现：

```powershell
python -m eval.p6.flip_audit --eval D:\new\artifacts\P6-C3\p6-50-eval.json --artifacts-db data\p6-eval-agent-183423.db --old-prompt-ref git:9077326:eval/p6/semantic.py --new-prompt-file eval/p6/semantic.py
```
