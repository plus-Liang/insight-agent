# P6 judge 翻转对人工裁决包（候选版）— p6-50

> **这是候选版，未人工确认，不得当正式指标。**
>
> 来源：`reports\p6-judge-flips.md`（SHA-256 `1eb101b640c2465a9d611f55117c7e280fe178f1561f47fdea931d92a85695ab`）的 24 对翻转，由 `python -m eval.p6.flip_review` 生成；不调用 LLM、不重跑 B、不改标签/阈值/产品。

## 0. 怎么读（口径）

- **三条件（必须同时成立）**：① same actor（候选对已按 who 相等筛选，本包再复核一次）；② same concrete action AND object；③ deadline normalized equal。
- **deadline**：去标点/空白/大小写，并折叠 `之前`→`前`、`这周`→`本周`、`本周内`→`本周`；输出缺截止日而 expected 有 → 不满足；两边都 null 才等价；其余必须归一化后完全相等。
- **action/object**：归一化后完全一致 → 满足；规则检出**子句级零词面重合**（一侧有子句、另一侧没有对应内容）→ 不满足（多出/漏掉独立动作或子动作）；其余（同义改写、限定词增删等）确定性规则无法判定 → 记「存疑」，交人工。
- **`new reason` 的口径**：它来自上一版宽松 new prompt（SHA-256 `44ce86945cac82c8f4b1984d98ab297517d42ae3310651c2367059e3bc98d600`）；本包生成时收紧后的 prompt 尚未重跑，因此 `new reason` **不是**收紧后的判定，不能当结论证据。
- **建议裁决只是规则初筛**：每对的最终裁决都标「待人工/外部确认」，本包不替人做最终裁决。

## 1. 汇总（全部待人工/外部确认）

| 项 | 值 |
|---|---|
| 翻转对总数 | 24 |
| 建议裁决：等价（规则初筛） | 0 |
| 建议裁决：不等价（规则初筛） | 13 |
| 建议裁决：存疑（规则初筛） | 11 |
| 方向 | old_false_new_true×24 |
| 上一版 new 判定 | true×24 / false×0 |
| old 判定 | true×0 / false×24 |
| 规则版本 | `three-conditions-v1`（确定性初筛，非最终裁决） |
| 建议分布解读 | 不等价 = 按三条件规则已可判不通过；存疑 = 需要人工看动作/对象是否真的不同 |

## 2. 逐对裁决包

### 01) `p5-001` / expected_id=`p5-001#a1`（task_id=945）

- 翻转方向：`old_false_new_true`
- expected：who=`李四`；what=`安排两人写调度器联调报告并带退避间隔对比数据`；when=`周五晚之前`；source_task_id=`945`
- output：id=`act-1`；who=`李四`；what=`安排两人写联调报告，带退避间隔对比数据并发群`；when=`周五晚之前`；source_task_id=`945`
- old：equivalent=false；reason=`输出缺少“调度器”且多了发群要求`
- 上一版 new：equivalent=true；reason=`Same assignment and deadline; minor wording differences only`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：output 多出子句：发群
- 三条件：deadline：归一化相等（周五晚前）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`调度器`；output 独有片段：`并发群`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 02) `p5-001` / expected_id=`p5-001#a2`（task_id=945）

- 翻转方向：`old_false_new_true`
- expected：who=`王五`；what=`整理验证码补发记录存档供审计`；when=``；source_task_id=`945`
- output：id=`act-3`；who=`王五`；what=`整理补发记录存档，供以后审计`；when=``；source_task_id=`945`
- old：equivalent=false；reason=`输出漏掉“验证码”，动作对象不完整`
- 上一版 new：equivalent=true；reason=`Same person and task; audit archiving matches`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：两边都为空
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`验证码`；output 独有片段：`以后`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 03) `p5-002` / expected_id=`p5-002#a2`（task_id=947）

- 翻转方向：`old_false_new_true`
- expected：who=`王五`；what=`周五前交直播预告文案，素材缺口用库存图补`；when=`周五前`；source_task_id=`947`
- output：id=`act-4`；who=`王五`；what=`周五前提交直播预告文案`；when=`周五之前`；source_task_id=`947`
- old：equivalent=false；reason=`遗漏用库存图补素材缺口的要求`
- 上一版 new：equivalent=true；reason=`Same person, same copy submission, compatible Friday deadline.`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：expected 有子句在 output 中无对应：素材缺口用库存图补
- 三条件：deadline：归一化相等（周五前）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`素材缺口用库存图补`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 04) `p5-002` / expected_id=`p5-002#a4`（task_id=947）

- 翻转方向：`old_false_new_true`
- expected：who=`赵六`；what=`渠道拆分口径初版在群内过审后再实现`；when=`周三周四`；source_task_id=`947`
- output：id=`act-3`；who=`赵六`；what=`按原计划周三周四推进渠道拆分`；when=`周三周四`；source_task_id=`947`
- old：equivalent=false；reason=`Output omits group review prerequisite before implementation`
- 上一版 new：equivalent=true；reason=`Both advance channel split on Wed/Thu; review detail is non-essential.`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：归一化相等（周三周四）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`口径初版在群内过审后再实现`；output 独有片段：`按原计划周三周四推进`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 05) `p5-010` / expected_id=`p5-010#a2`（task_id=963）

- 翻转方向：`old_false_new_true`
- expected：who=`王五`；what=`出两版延迟推送文案做 A/B`；when=`周三前`；source_task_id=`963`
- output：id=`act-3`；who=`王五`；what=`出两版推送文案做A/B`；when=`周三前`；source_task_id=`963`
- old：equivalent=false；reason=`输出遗漏“延迟”，动作对象不一致`
- 上一版 new：equivalent=true；reason=`Same person, same two-version push copy A/B task, same deadline.`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：归一化相等（周三前）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`延迟`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 06) `p5-011` / expected_id=`p5-011#a3`（task_id=964）

- 翻转方向：`old_false_new_true`
- expected：who=`王五`；what=`明天发全员培训邮件与速查手册`；when=`明天`；source_task_id=`964`
- output：id=`act-3`；who=`王五`；what=`写完速查手册并发全员邮件`；when=`明天`；source_task_id=`964`
- old：equivalent=false；reason=`Output adds writing the manual; expected only sending it.`
- 上一版 new：equivalent=true；reason=`Same person, manual and all-staff email by tomorrow`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：归一化相等（明天）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`明天`、`培训`；output 独有片段：`写完`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 07) `p5-013` / expected_id=`p5-013#a1`（task_id=966）

- 翻转方向：`old_false_new_true`
- expected：who=`李四`；what=`今天催供应商周三前寄完三十多份实物奖`；when=`周三前`；source_task_id=`966`
- output：id=`act-1`；who=`李四`；what=`催供应商，周三前寄完剩余实物奖`；when=`周三前`；source_task_id=`966`
- old：equivalent=false；reason=`Output omits specific thirty-plus quantity and says remaining instead.`
- 上一版 new：equivalent=true；reason=`Same person, supplier shipping awards before Wednesday`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：归一化相等（周三前）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`今天`、`三十多份`；output 独有片段：`剩余`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 08) `p5-013` / expected_id=`p5-013#a4`（task_id=966）

- 翻转方向：`old_false_new_true`
- expected：who=`王五`；what=`周三前筛分用户反馈并同步产品组`；when=`周三前`；source_task_id=`966`
- output：id=`act-3`；who=`王五`；what=`筛选用户反馈，产品相关同步产品组，其余按客服口径回复`；when=`周三前`；source_task_id=`966`
- old：equivalent=false；reason=`Output adds extra customer-service reply action not in expected.`
- 上一版 new：equivalent=true；reason=`Same action: filter user feedback and share product items by Wednesday`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：output 多出子句：其余按客服口径回复
- 三条件：deadline：归一化相等（周三前）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`周三前筛分`；output 独有片段：`筛选`、`相关`、`其余按客服口径回复`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 09) `p5-014` / expected_id=`p5-014#a2`（task_id=967）

- 翻转方向：`old_false_new_true`
- expected：who=`王五`；what=`周三前出十道高频典型题含答案解析`；when=`周三`；source_task_id=`967`
- output：id=`act-2`；who=`王五`；what=`出十道典型题，发张三看答案解析`；when=`周三`；source_task_id=`967`
- old：equivalent=false；reason=`Missing high-frequency and changes deliverable to sending to Zhang San`
- 上一版 new：equivalent=true；reason=`Same person, ten typical questions with answer explanations by Wednesday.`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：归一化相等（周三）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`周三前`、`高频`；output 独有片段：`发张三看`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 10) `p5-018` / expected_id=`p5-018#a1`（task_id=974）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`本周内推完极限与连续讲义剩余的全部例题`；when=`本周`；source_task_id=`974`
- output：id=`act-1`；who=``；what=`推完四十道讲义例题`；when=`这周`；source_task_id=`974`
- old：equivalent=false；reason=`Scope differs: all remaining limits/continuity examples vs forty examples.`
- 上一版 new：equivalent=true；reason=`Both mean finish remaining handout examples this week; 40 matches all remaining.`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：归一化相等（本周）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`本周内`、`极限与连续`、`剩余的全部`；output 独有片段：`四十道`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 11) `p5-021` / expected_id=`p5-021#a2`（task_id=977）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`完成退货原因分布透视表并用值筛选只看占比超百分之五的原因`；when=`周日前`；source_task_id=`977`
- output：id=`act-2`；who=``；what=`第三张透视表用值筛选只看占比超过5%的原因`；when=``；source_task_id=`977`
- old：equivalent=false；reason=`Output omits Sunday deadline and specific return reason pivot table.`
- 上一版 new：equivalent=true；reason=`Same pivot value-filter >5%; no conflicting deadline.`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ❌
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：输出缺截止日（expected=周日前，output=空）→ 不满足
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`完成退货`、`分布`、`百分之五`；output 独有片段：`第三张`、`过5`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 12) `p5-022` / expected_id=`p5-022#a3`（task_id=978）

- 翻转方向：`old_false_new_true`
- expected：who=`张三`；what=`两周后带新体测数据复诊调整计划`；when=`两周后`；source_task_id=`978`
- output：id=`act-4`；who=`张三`；what=`带新体测数据来复测`；when=`两周后`；source_task_id=`978`
- old：equivalent=false；reason=`Output only retests; expected includes follow-up visit to adjust plan.`
- 上一版 new：equivalent=true；reason=`Same person, same follow-up with new data in two weeks`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：归一化相等（两周后）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`两周后`、`复诊调整计划`；output 独有片段：`来复测`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 13) `p5-023` / expected_id=`p5-023#a1`（task_id=979）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`两周内提交第一个 PR 并在群里同步链接`；when=`两周内`；source_task_id=`979`
- output：id=`act-1`；who=``；what=`提交自己的第一个 PR`；when=`两周内`；source_task_id=`979`
- old：equivalent=false；reason=`Missing requirement to sync PR link in group`
- 上一版 new：equivalent=true；reason=`Same core action and deadline; link sharing is extra detail`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：expected 有子句在 output 中无对应：在群里同步链接
- 三条件：deadline：归一化相等（两周内）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`两周内`、`并在群里同步链接`；output 独有片段：`自己的`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 14) `p5-028` / expected_id=`p5-028#a1`（task_id=984）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`同一线稿完成清晨、黄昏、深夜三套配色，周三、周五、周日各交一套`；when=`周三、周五、周日`；source_task_id=`984`
- output：id=`act-1`；who=``；what=`同一张线稿完成清晨、黄昏、深夜三套配色`；when=``；source_task_id=`984`
- old：equivalent=false；reason=`Output omits the required Wednesday, Friday, Sunday submission deadlines.`
- 上一版 new：equivalent=true；reason=`Same three color schemes; no conflicting deadline`
- 三条件状态：actor ✅｜action/object ❌｜deadline ❌
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：expected 有子句在 output 中无对应：周三、周五、周日各交一套
- 三条件：deadline：输出缺截止日（expected=周三周五周日，output=空）→ 不满足
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`周三周五周日各交一套`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 15) `p5-029` / expected_id=`p5-029#a3`（task_id=985）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`工作日两小时、周末四小时学习并在群打卡时长截图`；when=`每天`；source_task_id=`985`
- output：id=`act-4`；who=``；what=`工作日每天学两小时，周末每天学四小时`；when=``；source_task_id=`985`
- old：equivalent=false；reason=`Missing group check-in with duration screenshot.`
- 上一版 new：equivalent=true；reason=`Same study hours by weekday/weekend; check-in detail omitted.`
- 三条件状态：actor ✅｜action/object ❌｜deadline ❌
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：expected 有子句在 output 中无对应：在群打卡时长截图
- 三条件：deadline：输出缺截止日（expected=每天，output=空）→ 不满足
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`学习并在群打卡时长截图`；output 独有片段：`每天学`、`每天学`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 16) `p5-035` / expected_id=`p5-035#a1`（task_id=994）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`签约前核验产权证与身份证或出租委托书`；when=``；source_task_id=`994`
- output：id=`act-3`；who=``；what=`二房东要看出租委托书`；when=``；source_task_id=`994`
- old：equivalent=false；reason=`Output only requires rental authorization, missing property certificate/ID verification.`
- 上一版 new：equivalent=true；reason=`Both require verifying rental authorization before signing.`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：两边都为空
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`签约前核验产权证与身份证或`；output 独有片段：`二房东要看`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 17) `p5-035` / expected_id=`p5-035#a1`（task_id=994）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`签约前核验产权证与身份证或出租委托书`；when=``；source_task_id=`994`
- output：id=`act-2`；who=``；what=`让房东出示房产证和身份证，核对名字`；when=``；source_task_id=`994`
- old：equivalent=false；reason=`Missing signing deadline and rental authorization alternative`
- 上一版 new：equivalent=true；reason=`Both verify property ownership and ID before signing`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：output 多出子句：核对名字
- 三条件：deadline：两边都为空
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`签约前核验产权证与`、`或出租委托书`；output 独有片段：`让房东出示房产证和`、`核对名字`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 18) `p5-036` / expected_id=`p5-036#a1`（task_id=995）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`通勤听故事型或访谈型音频学知识`；when=``；source_task_id=`995`
- output：id=`act-1`；who=``；what=`听书选故事型或访谈型`；when=``；source_task_id=`995`
- old：equivalent=false；reason=`Missing commute context and learning purpose; output only selects audiobook type`
- 上一版 new：equivalent=true；reason=`Both describe listening to story/interview audio; no deadline.`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：两边都为空
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`通勤听`、`音频学知识`；output 独有片段：`听书选`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 19) `p5-038` / expected_id=`p5-038#a2`（task_id=997）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`把删除的段落换成可验证事实，让每段字都证明能力或靠谱`；when=``；source_task_id=`997`
- output：id=`act-1`；who=``；what=`将自我评价中的形容词换成可验证事实`；when=``；source_task_id=`997`
- old：equivalent=false；reason=`Different target: deleted paragraph vs adjectives in self-evaluation`
- 上一版 new：equivalent=true；reason=`Both replace unverifiable wording with verifiable facts.`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：expected 有子句在 output 中无对应：让每段字都证明能力或靠谱
- 三条件：deadline：两边都为空
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`把删除的段落`、`让每段字都证明能力或靠谱`；output 独有片段：`将自我评价中的形容词`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 20) `p5-039` / expected_id=`p5-039#a1`（task_id=998）

- 翻转方向：`old_false_new_true`
- expected：who=``；what=`按三个不买原则采购首次露营装备`；when=``；source_task_id=`998`
- output：id=`act-2`；who=``；what=`第一次露营先带一张折叠桌、两把椅子，不买整套桌椅厨具`；when=``；source_task_id=`998`
- old：equivalent=false；reason=`Output narrows to table and chairs, not three no-buy principles`
- 上一版 new：equivalent=true；reason=`Both concern first-camping gear and avoiding buying a full set.`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：output 多出子句：两把椅子
- 三条件：deadline：两边都为空
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`按三个`、`原则采购首`、`装备`；output 独有片段：`第一`、`先带一张折叠桌两把椅子`、`整套桌椅厨具`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 21) `p5-047` / expected_id=`p5-047#a1`（task_id=950）

- 翻转方向：`old_false_new_true`
- expected：who=`王师傅`；what=`周三前完成充电桩方案与报价`；when=`周三前`；source_task_id=`950`
- output：id=`act-1`；who=`王师傅`；what=`给出充电桩报价`；when=`周三前`；source_task_id=`950`
- old：equivalent=false；reason=`缺少充电桩方案，仅包含报价`
- 上一版 new：equivalent=true；reason=`same person, quote deliverable, same Wednesday deadline`
- 三条件状态：actor ✅｜action/object ⚠️｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：归一化后 what 不同，且无零重合子句，需人工判断
- 三条件：deadline：归一化相等（周三前）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`周三前完成`、`方案与`；output 独有片段：`给出`
- 建议裁决：**存疑**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 22) `p5-049` / expected_id=`p5-049#a4`（task_id=1009）

- 翻转方向：`old_false_new_true`
- expected：who=`张三`；what=`翻译附录 B 并对每章交稿一周内给复审意见`；when=``；source_task_id=`1009`
- output：id=`act-3`；who=`张三`；what=`翻译附录B`；when=``；source_task_id=`1009`
- old：equivalent=false；reason=`Output omits required review comments after each chapter submission.`
- 上一版 new：equivalent=true；reason=`Both center on translating Appendix B by Zhang San`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：expected 有子句在 output 中无对应：对每章交稿一周内给复审意见
- 三条件：deadline：两边都为空
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`并对每章交稿一周内给复审意见`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 23) `p5-050` / expected_id=`p5-050#a1`（task_id=1010）

- 翻转方向：`old_false_new_true`
- expected：who=`王五`；what=`周五前交试吃摊设备清单并办理卫生许可`；when=`周五前`；source_task_id=`1010`
- output：id=`act-2`；who=`王五`；what=`提交试吃摊设备清单`；when=`周五前`；source_task_id=`1010`
- old：equivalent=false；reason=`输出遗漏办理卫生许可`
- 上一版 new：equivalent=true；reason=`Same core action: Wang Wu submits equipment list by Friday`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：expected 有子句在 output 中无对应：办理卫生许可
- 三条件：deadline：归一化相等（周五前）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`周五前`、`并办理卫生许可`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

### 24) `p5-050` / expected_id=`p5-050#a3`（task_id=1010）

- 翻转方向：`old_false_new_true`
- expected：who=`赵六`；what=`下周五前再征集两家手作摊主，凑不满则减两个摊位`；when=`下周五`；source_task_id=`1010`
- output：id=`act-4`；who=`赵六`；what=`再发一轮手作摊主征集`；when=`下周五`；source_task_id=`1010`
- old：equivalent=false；reason=`Output omits recruiting two more and contingency of reducing two stalls`
- 上一版 new：equivalent=true；reason=`Same person, same action of recruiting makers, same deadline.`
- 三条件状态：actor ✅｜action/object ❌｜deadline ✅
- 三条件：actor：一致（候选对已按 who 相等筛选，本包复核）
- 三条件：action/object：expected 有子句在 output 中无对应：凑不满则减两个摊位
- 三条件：deadline：归一化相等（下周五）
- 词面差异（供人工核对，不等于判据）：expected 独有片段：`下周五前再`、`两家`、`凑不满则减两个摊位`；output 独有片段：`再发一轮`
- 建议裁决：**不等价**（规则初筛，按三条件，非最终裁决）
- 最终裁决：**待人工/外部确认**（☐等价 ☐不等价 ☐存疑）

## 3. 限制与未验证项

- 未调用 LLM：收紧后的 `_JUDGE_SYSTEM` 只改了 prompt 与解析契约，尚未对 24 对重跑真 judge；本包不能说明收紧后 judge 的实际判定，也不能当正式指标。
- 未重跑 B、未改标签/阈值/产品；输入是 `reports/p6-judge-flips.md` 的既有 24 对，原始逐对判定受 judge 端非确定性影响。
- 初筛规则是启发式：子句切分/零重合只用于提示，可能误报（同义改写被判成多句）；「存疑」必须人工逐对确认。
- 规则版本 `three-conditions-v1`；生成时间 2026-12-12T22:05:00+08:00；输入 SHA-256 `1eb101b640c2465a9d611f55117c7e280fe178f1561f47fdea931d92a85695ab`。

## 4. 复现

```powershell
python -m eval.p6.flip_review --flips reports\p6-judge-flips.md --out reports\p6-judge-flips-review.md
```
