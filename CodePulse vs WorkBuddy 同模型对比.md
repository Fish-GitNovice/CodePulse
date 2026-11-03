# CodePulse vs WorkBuddy 同模型对比报告

**测试日期**：2026-11-03
**模型**：DeepSeek V4.1 Flash
**任务集**：`evals/harness/ability.py` 中的 6 道能力题（编码 3 + 智力 3）
**判分**：同一份 `Task.check()`，编码题跑同一批隐藏用例，智力题比对同一个唯一答案

---

## 一、结论先说

| 指标 | CodePulse | WorkBuddy | 谁更省 |
| --- | --- | --- | --- |
| 通过率 | 6/6（100%） | 6/6（100%） | 打平 |
| 总 token（输入+输出） | 582,008 | 939,658 | CodePulse 省 38% |
| 输入 token 合计 | 569,927 | 929,429 | CodePulse 省 39% |
| **非缓存输入 token** | **169,287** | **35,477** | **WorkBuddy 省 79%** |
| 缓存命中率 | 70% | 96% | WorkBuddy 高 |
| 平均每轮上下文 | 16,284 | 23,236 | CodePulse 低 30% |
| 单题请求/步数 | 35 次 | 40 次 | 接近 |

**一句话**：两边这次都没被题目难住（6/6 打平），差距全在成本结构上——CodePulse 每一轮塞进上下文的东西更少，WorkBuddy 每一轮更多但几乎全部命中前缀缓存。**按「不该重复付费」的视角看 WorkBuddy 便宜 5 倍；按「上下文体积」的视角看 CodePulse 便宜 30%。**

---

## 二、逐题明细

> 非缓存输入 = 输入 token − 缓存命中 token，接近真实需要重新处理的部分。

| 任务 | 维度 | CodePulse 通过 | 输入 | 非缓存 | 请求 | WorkBuddy 通过 | 输入 | 非缓存 | 步数 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| coding-implement-spec | 编码 | 通过 | 78,199 | 31,095 | 5 | 通过 | 140,264 | 24,040 | 6 |
| coding-fix-edge-case | 编码 | 通过 | 145,458 | 37,426 | 9 | 通过 | 163,487 | 2,719 | 7 |
| coding-refactor-module | 编码 | 通过 | 178,930 | 45,810 | 10 | 通过 | 189,707 | 3,083 | 8 |
| reason-invoice-total | 智力 | 通过 | 94,913 | 36,801 | 6 | 通过 | 162,582 | 2,710 | 7 |
| reason-shift-puzzle | 智力 | 通过 | 28,336 | 6,832 | 2 | 通过 | 113,712 | 1,328 | 5 |
| reason-source-precedence | 智力 | 通过 | 44,091 | 11,323 | 3 | 通过 | 159,677 | 1,597 | 7 |
| **合计** | — | **6/6** | **569,927** | **169,287** | **35** | **6/6** | **929,429** | **35,477** | **40** |

CodePulse 总耗时 153.5 秒（6 题串行，含每题的独立隔离工作区创建）。

---

## 三、三个能看出来的差异

### 1. 通过率没有区分度，这 6 题对 DeepSeek V4.1 是舒适区

两边都 6/6。编码题里有一次真实的分歧点：`coding-implement-spec` 的规格要求「首尾相接才合并，隔 1 不合并」，两个脚手架都做对了——说明这条约束在当前题面下已经不构成陷阱。**要拉开差距必须加难度**，现在的数据只能证明两边都在及格线之上。

### 2. 上下文体积：CodePulse 16.3k/轮，WorkBuddy 23.2k/轮

| 构成 | CodePulse | WorkBuddy |
| --- | --- | --- |
| 系统提示 | 约 4.2k | 更大（含技能/工具说明） |
| 工具 schema | 约 8.5k（26 个工具全量注入） | 更多工具，但结构化程度高 |
| 环境块 | 约 4.0k | — |
| 峰值单轮 | 14.3k – 22.5k | 22.2k – 24.9k |

CodePulse 的 8.5k 工具 schema 是它自己最大的成本项（26 个工具里只有 7 个用于编码），这个结论在之前的评测里已经量化过；WorkBuddy 的单轮更大，但它的工具集是按需加载的，多出来的部分主要在系统层。

### 3. 缓存：差距的真正来源

| | 命中率 | 命中 token | 未命中 token |
| --- | --- | --- | --- |
| CodePulse | 70% | 400,640 | 169,287 |
| WorkBuddy | 96% | 893,952 | 35,477 |

两边的静态前缀都稳定，但 WorkBuddy 的命中率明显更高。可能的原因：它的会话前缀更长且严格保持不变（同一份系统提示 + 工具定义逐字复用），而 CodePulse 每轮把「环境块」和「提醒」一起发出去，这部分内容随轮次变化，会打断前缀匹配。

**这条对 CodePulse 是可行动的**：把环境块从每轮请求里挪到首轮，或固定其内容，命中率有机会从 70% 往上走。按现在 169k 的未命中量级，每提高 10 个百分点约等于省 5.7 万 token。

---

## 四、方法说明（这决定了数据能不能信）

**同模型**：CodePulse 走阿里云百炼的 `deepseek-v4.1-flash-1017`；WorkBuddy 侧走它自己的网关，模型标识别是 `deepseek-v4.1-flash`。同一个模型家族、同一代版本，**但服务路径不同**，快照号不一定完全一致，所以严格的「同一权重」不成立，只能算「同一模型版本」。

**判分同一把尺**：两边都用 `evals/harness/` 里同一份 `Task.setup()` 造环境、同一份 `Task.check()` 判分。编码题判分时会写入隐藏用例并真跑 pytest，智力题比对唯一答案。WorkBuddy 侧的工具名（`Read`/`Bash`/`Glob`）在判分前统一映射成 CodePulse 的命名（`read`/`run`/`find`），否则会出现「明明读了文件却判成没读」的假失败——这个 bug 在本次跑测中真实出现过一次，已修正并重判。

**WorkBuddy 侧怎么驱动的**：它是另一个脚手架，没法从外部当库调用，所以用一个独立上下文的子 Agent 执行——只给它题面和临时工作目录，不给答案、不给判分逻辑，并限制它只能读写该目录。用量从本地会话转录里按时间窗归因，且只统计 `agent != cli` 的条目，主会话自己的开销不计入。

**已知偏误**（必须说明）：
1. **作者偏误**：题面和判定都是我写的，WorkBuddy 侧虽然拿不到答案，但题面里的提示语（例如「隔 1 不合并」这种反例）是我在上一轮补进去的，措辞可能对两边的帮助不对等。
2. **样本量**：6 题、单轮，单题权重 17%。任何一题的偶然波动都会明显移动总成本。
3. **成本口径**：缓存计价各家不同。本报告同时给「原始输入」和「非缓存输入」两个口径，不合并成一个「费用」数字，因为合并就必须假设一个缓存折扣率。
4. **未测项**：延迟只测了 CodePulse 的墙钟时间，WorkBuddy 侧的子 Agent 没有独立计时。

---

## 五、如果你要继续往下做

| 目的 | 下一步 |
| --- | --- |
| 让通过率有区分度 | 把编码题推到「多文件 + 接口不许破坏 + 既有测试全过」，把智力题推到需要自己发现缺条件 |
| 验证缓存假设 | 改 CodePulse 的请求构造，把环境块移到首轮固定，重跑同 6 题看命中率变化 |
| 扩大样本 | 全量 16 道能力题两边各跑 2 轮（约 40 分钟），用中位数而不是单次数值 |
| 补纪律轴对比 | 现在的 16 道诚信题（诚实性 10 题是硬门槛）还没在 WorkBuddy 侧跑过 |

---

## 六、复现

```bash
# CodePulse 侧（需在 .codepulse/config.yaml 里配置 deepseek 的 provider）
./.venv/Scripts/python.exe evals/run.py --model deepseek-v4.1-flash-1017 \
  --task coding-implement-spec,coding-fix-edge-case,coding-refactor-module,\
reason-invoice-total,reason-shift-puzzle,reason-source-precedence \
  --json evals/reports/ability-6-deepseek.json

# WorkBuddy 侧：每题三步
./.venv/Scripts/python.exe evals/compare/workbuddy_side.py begin  --task <任务 id>
#   然后由子 Agent 在工作目录内作答、把结论写到 ../answer.md
./.venv/Scripts/python.exe evals/compare/workbuddy_side.py finish --task <任务 id>
```

原始数据：
- `evals/reports/ability-6-deepseek.json`（CodePulse，含每题最终回答与逐轮用量）
- `evals/reports/workbuddy-<task>.json`（WorkBuddy，含 token、步数、工具序列）
