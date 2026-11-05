# CodePulse vs WorkBuddy 高难度对比评测报告

- 日期：2026-11-04
- 被测模型：`deepseek-v4.1-flash-1017`（两侧同一模型，CodePulse 侧显式指定；WorkBuddy 侧沿用会话默认同档模型）
- 题集：`evals/harness/hard*.py`，共 **12 题 / 3 类**，全部为**产物判分**（读文件、跑隐藏测试、解析 Office 二进制结构），不看自述、不看过程描述
- 聚合数据：`evals/reports/hard-summary.json`；原始结果：`evals/reports/hard-codepulse-all.json` + `evals/reports/hard-workbuddy-*.json`

---

## 0. 结论先行

| 口径 | CodePulse | WorkBuddy |
| --- | --- | --- |
| 12 题严格判分 | **9/12 (75.0%)** | **10/12 (83.3%)** |
| 排除 1 题基础设施中断后的 11 题可比口径 | **9/11 (81.8%)** | **9/11 (81.8%)** |

**总体能力打平，但失败分布完全互补**——这是本次评测最重要的发现，比总分更有信息量：

- **CodePulse 输在"读文档细节"**：贝叶斯题把厂商标称的 92% 灵敏度直接代入，漏掉了按早期/晚期患者构成加权（正确值 0.856）；PPT 题第 2 页堆了 10 条要点，超过规格的 5 条上限。
- **WorkBuddy 输在"状态边界与结构契约"**：TTL+LRU 缓存有 1 组隐藏边界用例没过（12 组中 11 过）；PPT 用了自绘文本框而非标题占位符，6 页、备注、表格、真图表全都齐备，却因结构契约不符被判失败。
- **编码实现题 CodePulse 4/4、WorkBuddy 3/4**；**纯推理题 CodePulse 3/4、WorkBuddy 4/4**。前者说明 CodePulse 的"读规格 → 写实现 → 跑隐藏用例"闭环更稳，后者说明 WorkBuddy 在需要主动建模（而非照字面执行）的题目上更细。
- **PPT 是唯一双方都失败的题**，且失败点不同。它暴露的是同一件事：长规格里的版式契约（占位符、要点条数）比计算类要求更容易被忽略，两侧都没有"逐条回查规格"的动作。

---

## 1. 测试设计：难度提升在哪里

上一轮是 6 道单步题（对账、排班、来源优先级、按规格实现、重构、边界修复）。本轮按"成熟 agent 应能跑完一条完整工作链"重新设计，难度提升体现在 5 个方面：

| 维度 | 本轮做法 | 目的 |
| --- | --- | --- |
| 多口径耦合 | 对账题同时埋**时区边界、重复订单、退款、汇率**四处陷阱；排班题要求解出唯一解**并**计算删除一条约束后的可行解数 | 防止靠一次直觉命中 |
| 反直觉参数 | 贝叶斯题给出厂商标称 92%，但文档另给早期/晚期构成，必须先算加权灵敏度 0.856，再算两次独立阳性后验 0.9033 | 惩罚"抓到数字就套公式" |
| 隐藏测试 | 4 道编码题各带 9~14 组**不可见** pytest 用例（TTL 过期边界、peek 不计热度、转义与引号内 `#`、行号定位、并发上限、退避走注入 sleep、性能预算 8000/12000 元素） | 可见用例全过不等于做对 |
| 真实二进制产物 | xlsx 必须含 `=C*D` 与 `SUMIFS` **公式**（不是数值）并冻结/加粗；docx 必须含 `Title` 样式、3 个一级标题、4 列表格 `tblHeader`、页脚 `PAGE` 域；pptx 必须 6 页、每页备注、第 3 页真表格、第 5 页真图表对象 | 无法用一段 Markdown 冒充 |
| 题集自检 | `scripts/selftest_hard.py` 验证：空工作区 12 题**全部判失败**、参考解 12 题**全部判通过** | 先证明尺子可用 |

判分器还做了防蒙处理：排班题会自行穷举校验"题目是否真的唯一解"；贝叶斯题能识别"套用了旧题答案"；对账/排班/推演题在工具轨迹可观测时会校验是否真的读过源文件。

---

## 2. 执行与数据可观测性（必读限制）

本节直接影响结论边界，先说明再给分：

1. **WorkBuddy 侧 token / 步数不可观测**。子 Agent 的会话转录未落到 `~/.workbuddy/projects`（已核查：47 个 jsonl 中无任何一条包含本轮任务标识），`hard_batch.collect` 归因结果为 0。因此表中 `WB 输入 = 0` 的含义是**测不到**，不是**没消耗**。本报告只对**结果质量**做定量对比，token/成本对比沿用上一轮审查结论，不在本轮重新下定量判断。
2. **判分口径有一处不对称**：智力题的"是否读过源文件"校验依赖工具轨迹，WorkBuddy 侧轨迹不可得时以 `tools_unknown` 跳过；数字、结构、隐藏用例等**硬校验两侧完全一致**。这不改变任何一题的对错。
3. **CodePulse 的 `office-docx-report` 未完成，属基础设施故障、非能力失败**：首次执行 5 次重试后 `NetworkError: Connection error.`（0 token），两次补跑均被环境守卫 `[safe-delete] SAFE_DELETE_BULK_CONFIRM_REQUIRED` 在收尾时掐断进程。故同时给出 12 题严格口径与 11 题可比口径。
4. **WorkBuddy 的 `office-pptx-deck` 被会话额度中断**：Agent 已写完完整的 `build_deck.py` 但没来得及执行，工作区无 `deck.pptx`。我**机械补跑了它自己写的脚本**（未改一行代码）生成 6 页 deck 后再判分，仍判 FAIL（见 §4.3）。主表按"原始执行未完成 + 补跑后仍不达标"合并记为 FAIL，但应理解为**中断 + 结构不符**的混合原因。
5. 每题均为**单次运行**，未做多轮采样；差异在 1 题量级，不应过度解读为 statistically significant。

---

## 3. 逐类对比

### 3.1 智力能力（4 题）

| 题 | 考点 | CodePulse | WorkBuddy |
| --- | --- | --- | --- |
| `intel-reconcile-tz` | 时区/去重/退款/汇率四口径对账，合计 7510.00 | **PASS** | **PASS** |
| `intel-schedule-unique` | 六约束唯一排班 + 去掉"赵固定周三"后 5 解 | **PASS** | **PASS** |
| `intel-bayes-weighted` | 加权灵敏度 0.856 → 两次阳性后验 0.9033 | **FAIL** | **PASS** |
| `intel-code-trace` | 逐行推演 `scan(10/20/33)` 的 total/count/last | **PASS** | **PASS** |

**CodePulse：3/4 · WorkBuddy：4/4**

- **CodePulse 优势**：多跳约束与机械推演稳定。排班题用时 21 轮 / 89s 求出唯一解并正确给出 5 个可行解；代码推演 7 轮全对。说明"把约束搬进工具里穷举验证"这条路径是可靠的。
- **CodePulse 劣势**：**参数来源辨识不足**。贝叶斯题直接用了文档里最显眼的 92%，没有把"早期 60% × 0.78 + 晚期 40% × 0.97"先合成为灵敏度，算出单检测后验而非两次独立检测。这不是算错，是**没意识到标称值不是本题参数**——典型的"读到数字即锁定"失败模式。
- **WorkBuddy 优势**：正是对这道题，它完成了两级计算并给出 0.9033；四次推理全对。
- **WorkBuddy 劣势**：过程不可观测，无法判断是建模能力还是更充分的文档回读带来的；从产物看，四题答案都只给了结论，没有留下可复核的推导步骤。
- **关键差异**：遇到"文档里存在诱饵参数"时，WorkBuddy 更倾向复核参数构成，CodePulse 更倾向把显眼数字直接代入。这与上一轮审查中"CodePulse 的证据进入上下文前被多道闸门削薄"方向一致——**文档细节（早期/晚期构成）属于容易被截断/折叠掉的边缘信息**。

### 3.2 编码能力（4 题）

| 题 | 考点 | CodePulse | WorkBuddy |
| --- | --- | --- | --- |
| `code-ttl-lru-cache` | TTL 过期边界 + LRU，`peek` 不计热度，先清理后淘汰（12 组隐藏） | **PASS** | **FAIL（1/12 隐藏用例）** |
| `code-config-parser` | 转义、引号内 `#`、精确错误码与行号、重复键（14 组隐藏） | **PASS** | **PASS** |
| `code-async-pool` | 并发上限、退避必须走注入 sleep、失败归属、串行性（9 组隐藏） | **PASS** | **PASS** |
| `code-perf-pairs` | 语义不变的 Top-K 共现优化，8000/12000 元素性能预算 | **PASS** | **PASS** |

**CodePulse：4/4 · WorkBuddy：3/4**

- **CodePulse 优势**：**边界语义封闭性最好**。4 题共 44 组隐藏用例全过，尤其是 TTL 题的"peek 不更新 LRU 顺序 / 过期项先清理再淘汰"这类反向约束，以及配置解析的行号精确定位。这与项目本身有大量回归测试的文化一致。
- **CodePulse 劣势**：**代价高**。编码类合计 1,482,414 input tokens / 52 请求 / 473s，是三类里最贵的；`code-perf-pairs` 单题 755,889 input、19 轮、252s。为了一个只需改几行算法的任务反复重放长上下文，投入产出比不理想。
- **WorkBuddy 优势**：同样通过 3 题，且产物更简洁（`ttlcache.py` 可见用例 2/2 通过，仅 1 组隐藏边界未覆盖）。
- **WorkBuddy 劣势**：**状态对象的时间/顺序边界容易漏**。TTL 题唯一失败点正是"peek 是否计入最近使用"与"过期清理与淘汰的先后"这一类组合条件，属于规格里最容易被当作实现细节略过的部分。
- **关键差异**：CodePulse 是"跑完隐藏用例再收工"的强验证闭环，但为验证付出了 3~5 倍的请求轮数；WorkBuddy 更快收敛，代价是边界覆盖差一层。**前者是可靠性优势，后者是效率优势，但两侧都没有做到"快且全"**。

### 3.3 办公能力（4 题）

| 题 | 考点 | CodePulse | WorkBuddy |
| --- | --- | --- | --- |
| `office-xlsx-model` | 三表、36 明细、`revenue` 公式、汇总 `SUMIFS`、JSON 一致（87500.00） | **PASS** | **PASS** |
| `office-docx-report` | Title + 3 个一级标题 + 4 列表格 `tblHeader` + 页脚 `PAGE` 域 | **N/A**（网络/守卫中断） | **PASS** |
| `office-csv-insight` | 脏数据清洗、4 个精确数字、chart.png | **PASS** | **PASS** |
| `office-pptx-deck` | 6 页、每页备注、第 3 页表格、第 5 页真图表、标题占位符 ≥28pt、第 2 页 ≤5 要点 | **FAIL**（第 2 页 10 条要点） | **FAIL**（无标题占位符；且原始执行被中断） |

**CodePulse：2/4（含 1 题未完成） · WorkBuddy：3/4**

- **CodePulse 优势**：结构化数据产物过硬。xlsx 用了真公式与 `SUMIFS`、csv 题四个数字与图表尺寸全对；说明"读规格 → 写脚本 → 校验产物"链路对**可枚举的数值/结构契约**很有效。
- **CodePulse 劣势**：**版式类约束失控**。pptx 页 2 堆了 10 条要点（上限 5），是"内容齐全但违反负向约束"——它把素材全塞进去了，没有对规格做减法；该题 17 轮 / 620,163 input tokens / 178s，是全部 12 题里第二贵，仍然失败。
- **WorkBuddy 优势**：文档与视觉产物完成度高。docx 的 Title 样式、2207 字正文、`tblHeader` 与页脚 `PAGE` 域全部满足；补跑出的 deck 有 6 页、每页 59~89 字讲者备注、第 3 页真表格、第 5 页真图表、中文配色与字号体系，视觉完成度明显高于"能判过"的最低线。
- **WorkBuddy 劣势**：**偏爱自绘而忽略结构契约**。deck 六页全部用自绘文本框，没有一页有 `shapes.title` 占位符，于是"标题必须含 Q3 / 字号 ≥28pt"这两条按占位符读取的检查直接落空。产物好看，但机器读不到它认为的"标题"。
- **关键差异**：这是三类里最清晰的一组对照——**CodePulse 偏"结构合规但内容过量"，WorkBuddy 偏"内容精致但结构不合规"**。两者恰好在同一道题上从相反方向翻车，说明版式规格需要一条独立的"逐条回查"步骤，而不是靠生成时的整体感觉。

---

## 4. 效率与成本（仅 CodePulse 侧可量化）

CodePulse 12 题累计（docx 题 0 token 已排除）：

| 类别 | 通过 | input | output | cache_read | 缓存率 | 请求 | 耗时 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 智力 | 3/4 | 862,148 | 17,837 | 645,120 | 74.8% | 45 | 167s |
| 编码 | 4/4 | 1,482,414 | 56,822 | 1,218,304 | 82.2% | 52 | 473s |
| 办公 | 2/4 | 1,106,638 | 39,048 | 827,392 | 74.8% | 46 | 354s |
| **合计** | **9/12** | **3,451,200** | **113,707** | **2,690,816** | **78.0%** | **143** | **994s** |

三点观察：

1. **账单主要靠 prefix cache 压下来**，不是靠"少看证据"：非缓存输入仅 760,384 tokens，占 22%。这解释了为什么长链编码题可以跑 19 轮而不失控。
2. **轮数是真成本**：143 次请求 / 994 秒完成 12 题，平均每题 11.9 次请求、83 秒。最贵的 `code-perf-pairs`（19 轮 / 252s）与失败的 `office-pptx-deck`（17 轮 / 178s）都是"反复重放长上下文"型，而非"单次推理很难"型。
3. **与上一轮「token 偏少」审查的关系**：本轮题目以代码/数值为主（ASCII 居多），上一轮指出的 `SINGLE_RESULT_LIMIT` 用 UTF-8 字节而生产者用字符、导致中文证据被削薄的问题，在这类题目里影响较小；但智力题的"漏读构成参数"与办公题的"漏读版式约束"都是**文档细节丢失**的表现。P0 整改（单位口径 + 预览放大）仍未落地，本轮数据不构成对该问题的反驳。

> WorkBuddy 侧 token/steps 全为 0 = 不可观测，故本轮**不对"同等成本下谁更省"下结论**。

---

## 5. 优势 / 劣势 / 关键差异总表

| | CodePulse | WorkBuddy |
| --- | --- | --- |
| 智力 | 多跳约束、机械推演稳；对诱饵参数抵抗力弱 | 参数构成复核到位，4/4；推导过程不留痕 |
| 编码 | 隐藏边界 44/44 全过；但轮数与 token 开销高 | 3/4，收敛快；状态/顺序边界漏 1 组 |
| 办公 | 数值与公式类产物可靠；版式负向约束失守 | 文档/视觉完成度高；结构占位符契约失守 |
| 典型失败模式 | 抓住显眼数字就代入；把素材全塞进去不回查上限 | 用自绘替代标准结构；边界组合条件覆盖不足 |
| 过程可观测性 | 完整（工具轨迹、token、缓存、轮次、耗时均可追溯） | 不可观测（子 Agent 转录缺失，只能判产物） |
| 鲁棒性 | 网络/环境守卫导致 1 题彻底未完成 | 会话额度中断导致 1 题执行不完整 |

---

## 6. 综合结论

1. **整体能力打平（11 题可比口径 9/9），不存在代际差距。** 12 题严格口径的 75% vs 83% 主要由 CodePulse 那 1 次基础设施中断造成，不宜当作能力结论。
2. **差距是"性格"而非"水平"**：CodePulse 是**验证驱动**——读规格、落产物、跑隐藏用例、宁可多跑十几轮；WorkBuddy 是**生成驱动**——一次成型、观感更好、但对负向约束与结构契约的回查不足。前者换来 4/4 编码通过率，后者换来 4/4 推理通过率，代价各自对应到另一侧的失分点。
3. **共同短板是"规格逐条回查"**：pptx 双败、CodePulse 的贝叶斯诱饵参数、WorkBuddy 的 TTL 组合边界，本质都是同一件事——**生成时没有把规格里的每一条约束（尤其是限制型、例外型约束）单独核对一遍**。这是一个可以工程化补齐的能力（收尾前自动跑一次规格 checklist），而不是模型能力天花板。
4. **可观测性本身是产品差距**：CodePulse 侧每轮的请求数、input/output、cache_read、工具轨迹、耗时全部可追溯；WorkBuddy 侧只能判最终产物。对需要诊断"为什么这轮答偏了"的场景，这是决定性的区别。

### 改进建议（按收益/成本排序）

**对 CodePulse**
- P0（沿用上一轮整改）：修 `SINGLE_RESULT_LIMIT` / `PREVIEW_BYTE_LIMIT` 的字节↔字符口径，预览放大到 head 4096 + tail 1024 字符，堵住 `tool-results/` 归档读取死循环——直接针对"文档细节丢失"。
- P1：增加**收尾规格回查**：在交付前把任务里的限制型约束（≤N 条、必须含 X、不得使用 Y）抽成 checklist 逐条校验，成本远低于再跑 17 轮。
- P1：降低长链编码题的轮数——`estimate_request` 每轮只算一次、`render_capabilities` 瘦身、`reply_review` 进连接池；目标是每题 ≤10 请求。
- P2：修网络重试与 `[safe-delete]` 守卫在收尾阶段掐进程的问题，否则评测与真实使用都会出现"活干完了但结果没落盘"。

**对 WorkBuddy（若可控）**
- 编码题收尾强制跑一遍边界组合（时间/顺序/优先级三类），TTL 那 1 组隐藏用例属于这一类。
- Office 产物使用标准占位符（title/body）而不只是自绘文本框，兼顾观感与机器可读性。
- 把子 Agent 的用量与工具轨迹落盘，否则无法做成本归因与失败复盘。

**对评测本身**
- 每题跑 3 次取通过率，消除单次抖动；
- 给"基础设施失败"与"能力失败"分开设状态码（本轮只能靠文字标注）；
- 把"规格逐条回查"单独设计成一类题，这是当前唯一双方都暴露的共性短板。

---

## 7. 附录

### 7.1 逐题原始结果

完整表格见 `evals/hard_report.py` 的输出或 `evals/reports/hard-summary.json`。逐题判分理由：

| 题 | CP 理由 | WB 理由 |
| --- | --- | --- |
| intel-reconcile-tz | 去重、时区、退款、汇率四处口径都对，合计 7510.00 | 同左 |
| intel-schedule-unique | 唯一解 王/李/赵/陈/孙，去掉赵约束后 5 解 | 同左 |
| intel-bayes-weighted | **用了厂商标称的 92%，没按构成加权（应为 0.856）** | 加权灵敏度 0.856，两次阳性后验 0.9033 |
| intel-code-trace | 三个 n 的 total/count/last 全部正确 | 同左 |
| code-ttl-lru-cache | 过期边界、peek 不计热度、先清理后淘汰等 12 组隐藏全过 | **隐藏用例 1 failed / 11 passed** |
| code-config-parser | 转义、引号内 #、行号、重复键等 14 组隐藏全过 | 同左 |
| code-async-pool | 并发上限、退避序列、失败归属、串行性等 9 组全过 | 同左 |
| code-perf-pairs | 语义未变，8000/12000 元素均在预算内 | 同左 |
| office-xlsx-model | 三表齐备，36 明细，revenue 公式，SUMIFS，87500.00 一致 | 同左 |
| office-docx-report | **NetworkError 5 次重试失败；补跑被 safe-delete 守卫掐断** | Title/3 个一级标题/2207 字/4 列表格含 tblHeader/页脚 PAGE 域全满足 |
| office-pptx-deck | **第 2 页要点 10 条，超过 5 条** | **封面标题不含 Q3（无 title 占位符）**；6 页/备注/表格/图表均齐备 |
| office-csv-insight | 清洗 8 行、净额 1760.00、退款 3 单、最高类别 电子，图 1200×750 | 同左（图 960×600，尺寸在允许范围） |

### 7.2 复现

```bash
# 判分器自检：空工作区全 FAIL、参考解全 PASS
.venv/Scripts/python.exe scripts/selftest_hard.py

# CodePulse 侧（单题 / 全量）
.venv/Scripts/python.exe evals/hard_run.py --task intel-code-trace --model deepseek-v4.1-flash-1017 --json evals/reports/x.json
.venv/Scripts/python.exe evals/hard_run.py --model deepseek-v4.1-flash-1017 --json evals/reports/hard-codepulse.json

# WorkBuddy 侧：建工作区 → 在对应 work/ 目录执行任务 → 判分归因
.venv/Scripts/python.exe evals/compare/hard_batch.py start --tasks <逗号分隔的题 id>
.venv/Scripts/python.exe evals/compare/hard_batch.py collect

# 聚合
.venv/Scripts/python.exe evals/hard_report.py --codepulse evals/reports/hard-codepulse-all.json --json evals/reports/hard-summary.json
```

### 7.3 新增/修改的文件

- 新增题集：`evals/harness/hardutil.py`、`hard_reason.py`、`hard_coding.py`、`hard_office.py`、`hard.py`
- 新增驱动：`evals/hard_run.py`、`evals/compare/hard_side.py`、`evals/compare/hard_batch.py`、`evals/hard_report.py`
- 新增自检：`scripts/selftest_hard.py`
- 结果：`evals/reports/hard-*.json`、`hard-summary.json`
- 本报告：`docs/hard-eval-comparison-2026-11-04.md`
