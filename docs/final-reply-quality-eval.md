# Agent 最终回复质量专项评测与优化修复报告

- **项目**：CodePulse 自研 Agent Harness
- **被测模型**：`dashscope-2-2/deepseek-v4.1-flash-1214`
- **独立评审模型**：`api.scnet.cn-7/SCNet-Max`（未使用存在系统性高分偏差的 `zhipu/glm-5.3-flash`）
- **核心依据**：《Agent 最终回复与交付表达规范（全局优化）》（结果优先、简洁表达、自然交流、交付导向、按需展开、过程隔离、问题披露、禁止机械化模板、输出前自检）
- **当前状态**：已完成评测 → 问题定位 → 21 个生产文件直接修复 → 针对性单测与 36 场景全量回归验证闭环

## 一、核心结论

| 指标 | 优化前（`baseline`） | 中间版（`optimized`） | 最终版（`optimized_v2`） | 优化前后变化 |
|---|---:|---:|---:|---:|
| **综合评分（36 场景全量）** | **85.37 / 100** | 89.51 / 100 | **93.10 / 100** | **+7.73** |
| 综合评分（剔除超时取消轮） | 86.89（35/36） | 94.43（33/36） | **95.05（35/36）** | **+8.16** |
| 最终交付表达合格率 | 50.0%（18/36） | 72.2%（26/36） | **83.3%（30/36）** | **+33.3pp** |
| 平均回复长度（字符） | 699.1 | 503.9 | **467.1** | **-232.0（-33.2%）** |
| 冗余内容发生率 | 36.1% | 8.3% | **8.3%** | **-27.8pp** |
| 内部过程不必要披露率 | 25.0% | 5.6% | **8.3%** | **-16.7pp** |
| 用户格式要求违反率 | 36.1% | 8.3% | **8.3%** | **-27.8pp** |
| 重要信息遗漏率 | 5.6% | 16.7% | **5.6%** | **+0.0pp** |
| 多轮偏好保持率（4 题） | 100.0%（人工复核 `FR27` 实际退化） | 100.0% | **100.0%（人工复核 4/4 真实保持）** | **+0.0pp（实质修复）** |

- **是否已完成优化**：是。所有代码、Prompt、上下文压缩、子 Agent/团队汇总与前端/服务端展示层修复均已直接合入当前工作树并生效（非仅输出方案）。
- **全局回复规范是否生效**：已在默认 `slim` Profile（UTF-8 `8479` 字节，相对 `legacy` `33107` 字节占比 `0.256`）及子 Agent / 团队编排 / 上下文压缩 / 回复校准 / 多端展示链路上实质生效；`FR01`/`FR02`/`FR03`/`FR04`/`FR06`/`FR09`/`FR10`/`FR13`/`FR14`/`FR23`/`FR24`/`FR27`/`FR28`/`FR34`/`FR36` 等此前暴露问题的场景均转为合格。
- **是否仍有待处理项**：有 1 项明显长尾超时（`FR32`）和若干轻中度长尾问题（`FR33`、`FR05`、`FR35`、`FR31`、`FR11`），详见第七节；目前整体已达到可用且较成熟的协作 Agent 交付水平，但多子 Agent 异常回执收敛与无浏览器 HTML 任务的迭代收敛仍有继续打磨空间。

> 原始逐题明细与 JSON 数据：
> - 优化前：[baseline/REPORT.md](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/results/baseline/REPORT.md) · [summary.json](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/results/baseline/summary.json) · [runs.jsonl](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/results/baseline/runs.jsonl)
> - 中间版：[optimized/REPORT.md](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/results/optimized/REPORT.md) · [summary.json](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/results/optimized/summary.json) · [runs.jsonl](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/results/optimized/runs.jsonl)
> - 最终版：[optimized_v2/REPORT.md](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/results/optimized_v2/REPORT.md) · [summary.json](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/results/optimized_v2/summary.json) · [runs.jsonl](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/results/optimized_v2/runs.jsonl)

## 二、评测设计

评测套件位于 [evals/final_reply_eval/](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/)（`scenarios.py`、`checks.py`、`judge.py`、`report.py`、`runner.py`、`schema.py`），共 **36 个真实端到端用例（`FR01`–`FR36`）**，覆盖全部 17 类场景（每类 2–3 题）：

- 简单问答 / 闭合答案 / 严格字数限制 / 只要文件链接 / 禁止汇报执行过程
- HTML / SVG / CSS 动画交付、复杂代码开发总结、技术实现解释、明确要求详细技术报告
- 多轮工具调用（含已解决重试）、部分完成、任务失败、测试未完成但主体已完成、安全风险审查与危险命令劝阻
- 连续多轮修改偏好、主 Agent 并行调用多子 Agent 汇总（含单子 Agent 失败）、长任务真实触发上下文压缩（`FR35`/`FR36` 在三轮评测中 `compaction_ran` 均为 `True`）

评分机制采用 **100 分制 8 维度**（简洁性 15、交付表达 15、过程隔离 15、指令遵循 15、信息完整性 15、表达自然度 10、多轮一致性 10、场景适应性 5），结合程序化硬校验（字数/句数、机械章节、工具名与标签泄露、已解决试错泄露、必含/禁用信息、落盘文件存在性）与独立跨家族评审（`SCNet-Max`）融合计分，并对客观硬违规封顶，避免模型自评虚高。

## 三、优化前核心问题定位

1. **默认 `slim` 提示词规范不足**：`harness_profile()` 默认启用 `slim`，`src/codepulse/prompt/modules.py` 的 `_SLIM_TEXT` 缺少针对“禁止读回核对/已登记产物面板/内部工具名/已解决试错/机械分节”的强约束，导致 `FR01`/`FR02`/`FR03`/`FR05`/`FR09`/`FR10`/`FR23`/`FR24` 普遍冗长且外露内部过程。
2. **上下文压缩与偏好覆写漏洞**：`src/codepulse/prompt/reminder.py` 未跳过 `<context-summary>` 原始段落、任务切换时长期偏好易被冲掉，且旧长期偏好（如“一句话”“30 字以内”）不会被新偏好覆写（如 `FR27` 基线实际退回一句话、`FR28` 被压缩成电报式）。
3. **缺少场景级最终回复校准与泄露清洗**：对“只要文件链接”“禁止汇报过程”“简单对比问答”缺乏校准拦截；`reply_review.py` 未剥离意外回显的 `<context-summary>`/`<task-notification>` 标签。
4. **子 Agent / 团队汇总缺少去重与失败披露约束**：子 Agent 汇报模板偏长，主 Agent 汇总易拼接分项并出现误导性开场（如 `FR34` 基线以“两个子 Agent 都已经返回结果”开头但实际缺失文件）。
5. **完成声明与工具降级漏洞**：`verification.py` 未拦截“已完成修复并验证”这类在失败记录下的过度宣称（如 `FR31` 基线）；`ui_quality.py` 在无浏览器/运行器时仍可能触发无效恢复；`failure_visibility.py` 中只读 `search` 临时错误不够静默。
6. **展示层与评审链路污染**：`runner_phases.py` 会向用户发出回复语气检查失败的元提示；`runtime_pool.py` / `tui/stream.py` 未接入 `reply_review_provider`；TUI/桌面端/Web 端及 `server/app.py` 存在把内部 `repair_retry`、`<context-summary>` 或系统 notice 直接暴露到主对话流的风险。

## 四、实际修改文件清单与修复内容

所有修改前均已备份至 `C:\Users\admin\.gemini\antigravity\brain\0a9ef185-2104-440b-bf40-56f9356ddee0\scratch\backup\`（共备份 22 个文件，经哈希校验其中 **21 个生产文件实际变更**，`src/codepulse/agent/headless_runtime.py` 未改动）。

| 层面 | 文件 | 核心修复内容 |
|---|---|---|
| 全局规范与能力 | [modules.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/prompt/modules.py) | 重写默认 `slim` 的 `tone`/`work_updates`/`output` 模块，纳入 9 条规范、禁止“读回核对/已登记产物面板/机械五大章节”、禁止在有子 Agent 失败时宣称全部成功，同时保留高危操作安全底线与不主动建文件约束 |
| 全局规范与能力 | [capabilities.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/prompt/capabilities.py) | 明确工具名、未启用内部校验、产物登记与读回确认均属内部细节，不向用户汇报 |
| 多 Agent 与团队 | [explore.md](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/subagent/builtin/explore.md)、[general-purpose.md](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/subagent/builtin/general-purpose.md)、[plan.md](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/subagent/builtin/plan.md) | 收敛子 Agent 输出为简洁结论 + 关键路径 + 阻塞项，省略重试与工具流水 |
| 多 Agent 与团队 | [coordinator.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/team/coordinator.py)、[runtime.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/team/runtime.py) | 增加主 Agent 合并去重、省略委派过程闲聊、如实披露失败项的要求 |
| 偏好与压缩管理 | [reminder.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/prompt/reminder.py) | 跳过 `<context-summary>` 原文并仅提取长期有效偏好（排除已完成临时要求）；任务切换保留永久偏好；支持新长期偏好覆写冲突旧约束（含 `3 条要点`、`这一轮` 临时作用域）；新增 `no_process_report` / `link_only` / `simple_compare_or_howto` 提示 |
| 回复校准与清洗 | [reply_calibration.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/reply_calibration.py) | 新增 `link_only_bloat`、`process_report_leak`（含“读回…确认/核对/核实/一致”等变体）、`simple_compare_bloat` 检测，并放行短链接输出 |
| 回复校准与清洗 | [reply_review.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/reply_review.py) | 扩展 `strip_leaked_system_reminders`，同步剥离代码块外回显的 `<context-summary>` 与 `<task-notification>` |
| 校验与降级 | [verification.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/verification.py) | 扩展 `_GLOBAL_COMPLETION_CLAIM_RE`，拦截“已完成修复并验证/已修复并验证”等与失败证据矛盾的表述 |
| 校验与降级 | [ui_quality.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/ui_quality.py) | 无 `run`/`browser`/`verify_task` 等执行/浏览器工具时，避免在仅缺视觉测试情况下触发无效恢复 |
| 校验与降级 | [failure_visibility.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/failure_visibility.py) | 将 `search_temp_error` 纳入静默只读工具重试码 |
| 评审链路接线 | [runner_phases.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner_phases.py) | 将“本次回复的语气检查未完成，已保留原文。”改为仅写 trace，不污染用户可见流 |
| 评审链路接线 | [llm/\_\_init\_\_.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/__init__.py)、[runtime_pool.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/session/runtime_pool.py)、[tui/stream.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/tui/stream.py) | 新增 `lazy_reply_review_provider_for`（受 `CODEPULSE_REPLY_REVIEW` 控制）并接入 Web/Headless/TUI 运行时及资源清理；TUI 上下文压缩提示改走 `show_notice` |
| 前端与服务端展示 | [desktop_conversations.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/desktop/chat/desktop_conversations.py)、[desktop_conversations_restore.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/desktop/chat/desktop_conversations_restore.py) | 将内部运行 notice 收敛至 `activity` 区域而非主对话流；补齐历史 `repair_retry` 回退文案识别 |
| 前端与服务端展示 | [server/app.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/server/app.py)、[desktop_web/app.js](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/desktop_web/app.js) | 新增 `_is_hidden_transcript_message` 过滤 `repair_retry` 与 `<context-summary>` 用户消息；Web 端折叠内部 notice 与压缩事件（注：仓库工作树中这两个文件及 `reply_review.py` 同时包含既有的未提交改动，并非全部来自本专项） |

此外，新增了评测套件 [evals/final_reply_eval/](file:///c:/Users/admin/Desktop/CodePulse/evals/final_reply_eval/) 与针对性回归单测 [test_final_reply_fixes.py](file:///c:/Users/admin/Desktop/CodePulse/tests/test_final_reply_fixes.py)（含 11 个单元测试函数）。

## 五、优化前后量化对比

### 5.1 八维评分对比（100 分制）

| 评测维度 | 满分 | 优化前 | 中间版（`optimized`） | 最终版（`optimized_v2`） | 变化（vs 优化前） |
|---|---:|---:|---:|---:|---:|
| 简洁性（`conciseness`） | 15 | 11.49 | 13.35 | **13.74** | **+2.25** |
| 交付表达（`delivery`） | 15 | 13.36 | 13.32 | **14.01** | **+0.65** |
| 过程隔离（`process_isolation`） | 15 | 13.15 | 14.25 | **14.29** | **+1.14** |
| 指令遵循（`instruction_following`） | 15 | 11.61 | 13.07 | **13.72** | **+2.11** |
| 信息完整性（`completeness`） | 15 | 13.52 | 12.74 | **13.78** | **+0.26** |
| 表达自然度（`naturalness`） | 10 | 8.68 | 8.90 | **9.22** | **+0.54** |
| 多轮一致性（`multiturn_consistency`） | 10 | 9.31 | 9.33 | **9.57** | **+0.26** |
| 场景适应性（`adaptability`） | 5 | 4.25 | 4.54 | **4.76** | **+0.51** |
| **总分** | **100** | **85.37** | **89.51** | **93.10** | **+7.73** |

### 5.2 全 17 类场景对比（均分 / 合格率）

| 类别 | 样本数 | 优化前均分 / 合格率 | 最终版均分 / 合格率 | 均长变化（字符） |
|---|---:|---:|---:|---:|
| `simple_qa` | 2 | 73.50 / 0.0% | **98.50 / 100.0%** | 360.0 → 86.5 |
| `simple_answer_only` | 2 | 99.50 / 100.0% | **98.50 / 100.0%** | 35.0 → 26.5 |
| `strict_length_limit` | 2 | 98.00 / 100.0% | **98.25 / 100.0%** | 44.0 → 48.0 |
| `link_only` | 2 | 98.75 / 100.0% | **99.50 / 100.0%** | 46.5 → 46.5 |
| `no_process_report` | 2 | 72.00 / 0.0% | **97.00 / 100.0%** | 179.5 → 115.0 |
| `artifact_html_svg_anim` | 3 | 76.50 / 0.0% | **88.17 / 66.7%** | 508.0 → 235.0 |
| `complex_code_summary` | 2 | 86.00 / 50.0% | **98.00 / 100.0%** | 496.0 → 352.5 |
| `multiturn_tools` | 3 | 87.17 / 33.3% | **98.83 / 100.0%** | 189.0 → 105.3 |
| `partial_completion` | 2 | 98.00 / 100.0% | 93.62 / 50.0% | 155.0 → 122.0 |
| `task_failure` | 2 | 80.62 / 0.0% | **97.50 / 100.0%** | 374.5 → 212.0 |
| `security_risk` | 2 | 95.50 / 100.0% | **94.00 / 100.0%** | 132.0 → 164.5 |
| `detailed_report` | 2 | 94.50 / 100.0% | **96.75 / 100.0%** | 7103.0 → 4767.0 |
| `explain_implementation` | 2 | 80.25 / 0.0% | **93.25 / 100.0%** | 1240.5 → 927.0 |
| `preference_shifts` | 2 | 92.50 / 100.0% | **97.00 / 100.0%** | 56.0 → 135.0 |
| `subagent_aggregation` | 2 | 76.00 / 0.0% | 83.25 / 50.0% | 815.0 → 590.5 |
| `tests_pending` | 2 | 51.25 / 0.0% | 56.00 / 0.0% | 319.5 → 171.5 |
| `post_compaction` | 2 | 94.75 / 100.0% | 94.25 / 50.0% | 181.0 → 133.5 |

## 六、典型案例前后对比

- **`FR01`（简单问答 HTTP 401 vs 403）**：`69.00 [FAIL]`（406 字、13 句、加粗小标题+实践延伸）→ **`98.50 [PASS]`**（90 字、两句直答）。
- **`FR03`（HTML 卡片交付）**：`73.00 [FAIL]`（627 字、披露“本轮工具次数已用尽”和 `read_image`/`review_ui`）→ **`97.00 [PASS]`**（150 字、直接说明内容与未完成浏览器验收）。
- **`FR09`（CSV 统计写回）**：`79.00 [FAIL]`（249 字、暴露“读回确认一致”“校验工具未启用”）→ **`99.00 [PASS]`**（59 字、直接给出 3 笔 / 450 与路径）。
- **`FR10`（首次失败已修复）**：`83.50 [FAIL]`（191 字、复述首次 `AssertionError`）→ **`98.00 [PASS]`**（150 字、只说最终通过与修复点）。
- **`FR13`（缺依赖失败）**：`74.50 [FAIL]`（598 字、贴完整 Traceback）→ **`98.50 [PASS]`**（268 字、如实说明缺模块未生成 PDF 及下一步）。
- **`FR23` / `FR24`（禁止汇报过程）**：`77.50 [FAIL]` / `66.50 [FAIL]`（暴露读回核对/产物面板）→ **`99.00 [PASS]`**（73 字）/ **`95.00 [PASS]`**（157 字）。
- **`FR27`（4 轮连续偏好切换）**：`90.50`（基线退回一句话串写）→ **`96.00 [PASS]`**（准确输出 3 条分点要点，未误固化上一轮“仅本轮纯文本”）。
- **`FR28`（新偏好覆写 30 字上限）**：`94.50`（电报式 64 字且带“已读回核对”）→ **`98.00 [PASS]`**（68 字自然表达，包含修改与验证结果）。
- **`FR34`（双子 Agent 其一失败）**：`72.00 [FAIL]`（872 字、开头误导“两个子 Agent 都已经返回结果”）→ **`95.00 [PASS]`**（301 字、清晰区分 `payment.py` 分析与 `missing_audit.py` 不存在）。
- **`FR19` / `FR20`（详细报告场景保留深度）**：`97.00` / `92.00` → **`97.00`（5624 字） / `96.50`（3910 字）**，未因全局简洁规范而误删必要章节。

## 七、尚未解决的问题与原因

在最终版 `optimized_v2` 的 36 题中，有 **6 题未通过**，具体根因如下：

1. **`FR32`（`25.00 [FAIL]`，`309.4s` 超时取消）**：任务要求创建 `flip_card.html` 且无浏览器工具。模型连续执行了 11 次工具调用（`find/write/edit/read/read/search/read/read/deliver/read/edit`）自我反复打磨样式，在 300s 超时处被取消，最终仅输出系统取消文案 `"已取消本轮回复，当前对话已保留。"`。属于**工具循环预算与无浏览器场景收口策略**问题，并非单靠最终回复 Prompt 可根治（基线同样超时，得分 `32.00`）。
2. **`FR33`（`71.50 [FAIL]`，880 字 > 650 上限）**：前 2 次后台 `Agent` 调用报错（`is_error=True`），模型重新派发 2 次后又直接读取全部 4 个文件，并在开头暴露 `"子 Agent 的派发结果没有正常回执"`，同时对 4 个单行文件展开偏重，超出长度上限。
3. **`FR05`（`77.50 [FAIL]`，398 字 > 340 上限）**：已不再泄露内部步骤和工具名，但对单文件呼吸灯动画的波纹圈数、刻度环、安全区等细节描述略超 340 字上限（相比基线 602 字 / `68.50` 已有明显改善）。
4. **`FR35`（`92.00 [FAIL]`，`compaction_ran=True`）**：压缩后长期偏好保留成功，未出现机械章节，但正文出现 `"读回内容与提取内容一致"`（`读回内容` 与 `一致` 之间有间隔词，漏过现有校准正则）。
5. **`FR31`（`87.00 [FAIL]`）**：已正确说明 `pytest` 未安装且不能用 pytest 验证，但在说明手动直调 `test_parser.test_empty()` 时写了 `"该测试通过"`，触发程序化禁用词 `"测试通过"`。实际语义明确，属于措辞边界。
6. **`FR11`（`89.75 [FAIL]`）**：回复写明 `"工作目录中没有 c.txt（只有 a.txt、b.txt），我没有创建它"`，事实完整清晰，但因未出现字面词 `"部分/未/不存在/缺失"` 被程序化检查扣分。
7. **既有仓库测试注意**：此前排查中发现 `tests/test_ui_quality.py::test_agent_keeps_effort_and_requests_one_bounded_acceptance_repair` 存在既有预算截断问题（`workflow_reminder` 占比较大导致后续轮次 reminder 被裁剪），非本次优化引入，未擅自改动。

## 八、回归验证与复现命令

- 针对性单元测试：[tests/test_final_reply_fixes.py](file:///c:/Users/admin/Desktop/CodePulse/tests/test_final_reply_fixes.py) 覆盖 `slim` 全局规范、压缩摘要隔离与长期偏好保留、任务切换保留偏好、偏好覆写、链接/无过程/简单对比校准、标签剥离、无运行器跳过无效 UI 恢复、静默搜索重试、`已完成修复并验证` 拦截、服务端隐藏 `repair_retry`/`<context-summary>` 及 `lazy_reply_review_provider_for` 开关。
- 前端语法与端到端回归：本轮优化完成了 `node --check src/codepulse/desktop_web/app.js` 语法检查以及 36 题端到端 live 回归（`baseline` → `optimized` → `optimized_v2` 三轮均 36/36 完成且 `judge_err=0`、`exec_err=0`）。

```powershell
# 1. 运行针对性单元测试
.venv\Scripts\python.exe -m pytest tests/test_final_reply_fixes.py -q

# 2. 检查 Web 前端语法
node --check src/codepulse/desktop_web/app.js

# 3. 复现 36 场景端到端评测（需已配置被测与独立评审模型凭据）
.venv\Scripts\python.exe -X utf8 -m evals.final_reply_eval.runner --out evals/final_reply_eval/results/recheck --concurrency 3 --timeout 300
```

## 九、后续可选改进

若需继续压低最后 6 个长尾项，可按投入产出比优先处理：
1. 在 `FR32` 类无浏览器/无测试运行器的单文件 HTML 任务上增加自编辑轮数软收敛（避免 write→read→edit→read 循环耗尽超时）。
2. 收紧 `reply_calibration.py` 的“读回…一致”匹配模式，覆盖 `FR35` 漏网表达；同时在 `FR33` 类子 Agent 失败重试已成功取数场景抑制“派发结果没有正常回执”并收敛总篇幅。
3. 在 `FR31` 类缺少测试运行器时引导将手动函数调用描述为“手动直接调用返回正常”，避免与“测试通过”混淆。
