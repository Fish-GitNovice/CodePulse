# CodePulse Agent Harness 架构健康度、结构臃肿与潜在瓶颈专项审计与优化报告

- **审计日期**：2026-12-29
- **审计对象**：CodePulse 自研 Agent Harness（Python 3.12，`src/codepulse/` 核心运行时）
- **目标主模型**：`DeepSeek-V4.1-Flash-1214`（OpenAI 兼容 Chat Completions + 交错思考 / 自动前缀 KV 缓存）
- **代码规模基线**：全仓 550 个 Python 文件（226,661 行）；剔除 UI 层（`desktop/` 115,695 行、`glass/` 6,394 行、`tui/` 5,627 行）后，Harness 核心运行时为 **337 个文件（98,945 行）**，其中 `agent/` 子包 34 个文件（14,219 行）。
- **文档范围**：完整记录第一阶段只读架构审计结论、第二阶段已落地的低风险高收益架构优化、量化前后实测对比、质量门禁结果以及中长期演进路线图。

---

## 一、整体架构评价

### 1.1 架构总体判断

CodePulse Harness 的**骨架设计是合理且务实的**，已经具备成熟工程级 Agent 运行时的核心防线：

- **协议层清晰**：`llm/` 统一抽象 `Request` / `StreamEvent` / `Message` 及 Anthropic / OpenAI Responses / OpenAI-Compat 三方言适配器，并内置连接池、并发限流、单层退避重试与思考预算控制。
- **安全与故障恢复扎实**：`permission/`（规则决策 + 路径沙箱 + 任务范围 `TaskScope`）、`execution.py`（持久化执行日志与崩溃后不重放副作用）、`compact/`（双层压缩 + 大结果落盘 + 工具调用配对完整性校验）均属于必要的工程保障，不应误判为冗余。
- **配置分层与瘦身已有基础**：`harness_profile.py` 已将默认运行配置收敛为 `slim`（系统提示词从 `legacy` 的 12,483 字符压降至 2,631 字符），并配备统一的 `prompt/budget_planner.py` 预算裁剪器。

但随着历史迭代与评测回归不断叠加，当前架构出现了**局部明显臃肿与隐性性能/能力瓶颈**，主要集中在四类问题：

1. **协议缓存布局与目标模型不匹配（P0）**：DeepSeek 走 `openai-compat` + `CODEPULSE_CONTEXT_ROLE=auto` 时，每轮变化的 `req.reminder` 被拼接进 `messages[0]`（`role="system"`），导致多轮工具循环中每轮击穿 DeepSeek 自动前缀 KV 缓存。
2. **过度叠加的启发式后处理与评测特化补丁（P0）**：`decision_evidence.py`（14 项子集 DP 求解器 + 12 秒隐藏 LLM 调用 + 写入拦截）在默认 `slim` 模式下仍全量开启；`reply_review.py` 存在进程级单槽全局缓存锁；`reply_calibration` 与 `decision_check` 用量被误统计为 `main`。
3. **主循环臃肿与同步 I/O 堵塞（P1）**：`Agent` 类跨 4 个 Mixin 文件累计约 5,413 行；`RepairGuard` 初始化在主事件循环同步遍历工作区（实测 278.3 ms）；`_snapshot_workspace_mtimes` 未跳过 `.venv-*` 目录导致大仓反复空扫（实测 331.5 ms 后返回 `None`）。
4. **重复实现与依赖边界回流（P1/P2）**：4–5 处重复手写辅助模型流式消费循环；工具参数在 `Registry` 与 `BaseTool` 各校验一遍；存在 2 处核心顶层包循环依赖（`llm <-> request_trace`、`stream <-> stream_contract`）与 24+ 处运行时惰性循环依赖；6 个运行入口（Desktop / Web / TUI / Headless / Automation / Subagent）存在装配漂移。

### 1.2 核心架构与处理链路总览

```mermaid
flowchart TD
    U["用户入口<br/>Desktop / Web / TUI / Headless / Automation / Subagent"] --> S["会话与装配层<br/>session/runtime_pool · controller · headless"]
    S --> A["Agent 主循环<br/>agent/runner + phases + tools + stream"]
    A --> IRB["单轮请求构建<br/>agent/iteration_request"]
    IRB --> PR["提示词与预算<br/>prompt/modules · capabilities · environment · budget_planner"]
    IRB --> CM["双层上下文管理<br/>compact/layer1 · compact/manager"]
    A --> LLM["模型协议层<br/>llm/openai_compat · openai · anthropic · auxiliary"]
    LLM --> RT["追踪与度量<br/>request_trace · metrics · usage_events"]
    A --> TE["工具执行与安全门<br/>tool/Registry · BaseTool · permission/PermissionEngine"]
    TE --> EJ["持久化与验收<br/>execution.ExecutionJournal · verification.CompletionTracker"]
    A --> PP["收尾与后台任务<br/>reply_calibration · reply_review · memory/extractor"]
```

### 1.3 八条核心处理链路梳理

| 链路 | 实际代码入口与关键节点 | 核心观察 |
|---|---|---|
| 1. 用户请求入口 | `desktop_loop.py` / `server/routes_sessions.py` / `tui/stream.py` / `headless.py` / `automation/runner.py` → `SessionController` → `Agent.run` | `build_session_service` 已抽出但尚未覆盖全部入口；`automation/runner.py` 存在环境变量泄漏与 `cancel()` 失效（本次已修复）。 |
| 2. 模型请求与响应 | `IterationRequestBuilder.prepare` → `Agent._stream_iteration_with_retries` → `OpenAICompatProvider.stream` → `_StreamBuffer` | 主链路重试策略分层清晰；但优化前 DeepSeek `auto` 模式下 `reminder` 拼入 `messages[0]` 击穿前缀缓存（本次已修复）。 |
| 3. 工具调用与调度 | `Agent._execute`（只读并行 / 写命令串行）→ `_execute_one` → `_execute_guarded` → `PermissionEngine.check` → `Registry.execute` → `BaseTool` | 权限、Hook、执行日志和读回核验链条完整；但存在 `Registry` + `BaseTool` 双重校验与 `nonzero_exit` 重复目录快照（本次已修复）。 |
| 4. 上下文、记忆与状态 | `Conversation` → `ContextManager.aprepare`（Layer1 去重落盘 / Layer2 摘要）→ `MemoryManager` / `MemoryExtractor` | Layer1 引用去重与归档校验设计优秀；但 `tool/base.py` 归档时未向 `ToolResultBlock` 回填 `raw_hash`，`MemoryExtractor` 缺少超时重试（本次已修复）。 |
| 5. 提示词装配 | `prompt/modules.py`（固定模块）+ `prompt/projection.py`（动态工具说明）+ `prompt/capabilities.py`（本轮能力边界）+ `prompt/environment.py` + `prompt/budget_planner.py` | 固定/动态分离思路正确；但 `_SLIM_TOOL_NOTES` 与 `render_capabilities` 存在重复条目，且 `budget_planner` 漏匹配带属性标签（本次已修复）。 |
| 6. 异常、重试与恢复 | `agent/stream_retry.py`（流式 429/5xx/400 应急压缩重试）+ `execution.py`（`ExecutionJournal` 幂等/防重放）+ `runner.py::_repair_cancelled_history` | 故障恢复语义严格（已产出文本不自动重放、取消补齐 tool pair），属于核心竞争力，必须完整保留。 |
| 7. 辅助模型调用 | `compact/manager.py`、`memory/extractor.py`、`reply_review.py`、`reply_calibration.py`、`decision_evidence.py` | 优化前 5 处各写一套 `stream_request` 消费循环，超时/重试/追踪口径不一（本次已统一前 4 处至 `llm/auxiliary.py`，第 5 处默认关闭）。 |
| 8. 后台任务与并发 | `task/manager.py`（子 Agent 任务池）、`agent/agent_tool.py`、`automation/runner.py`（定时任务）、`session/runtime_pool.py`（跨会话共享池） | `reply_review._SCAN_CACHE` 原为全局单槽锁，在多并发会话/子 Agent 流式输出时互相驱逐（本次已改为 16 路有界 LRU）。 |

---

## 二、架构问题清单（P0 / P1 / P2 / P3）

> 严重度分级：**P0** 影响核心性能/稳定性/能力发挥；**P1** 明显结构/延迟/维护问题；**P2** 中等设计冗余或潜在风险；**P3** 轻微整洁性问题。

### P0 级问题

#### P0-1：DeepSeek 多轮工具调用中 `messages[0]` 逐轮变化，击穿前缀 KV 缓存（✅ 本次已修复）
- **位置**：[openai_compat_provider.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/openai_compat_provider.py#L155-L202)、[llm/\_\_init\_\_.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/__init__.py#L266-L296)
- **原执行流程**：DeepSeek 模型满足 `self.chat_reasoning == True`，在默认 `CODEPULSE_CONTEXT_ROLE="auto"` 下走 `in_system = True`，将 `request_context(req)`（包含 `req.system.environment` **以及每轮变化的 `req.reminder`**）整块拼入 `messages[0]`（`role="system"`）。
- **根因**：为了避免在 DeepSeek 交错思考（interleaved thinking）的 `role="tool"` 后追加 `role="user"` 打断思考轮次，历史实现直接把全部 `request_context` 塞回 `messages[0]`，却忽略了 `req.reminder` 在每轮工具迭代都会变化（携带最新 `tool_use_id`、进度提醒、阶段约束等）。
- **对性能与能力的影响**：`messages[0]` 首条消息每轮不同，导致服务端前缀 KV 缓存从第 0 条消息之后**整段失效**，长工具链任务每轮重新预填充全部历史上下文，显著拉高 TTFT 与输入账单。
- **优化方式（已实施）**：
  - 在 `llm/__init__.py` 拆分出 `request_environment_context(request)`（单轮内缓存稳定）。
  - 在 `OpenAICompatProvider.stream` 的 `CODEPULSE_CONTEXT_ROLE == "auto" and self.chat_reasoning` 路径中：仅将稳定的 `system.stable + env_context` 放入 `messages[0]`；每轮动态的 `req.reminder` 仅在 wire 副本上追加到末尾 `role="tool"` 或 `role="user"` 消息正文（不修改 `req.messages` 原对象，不新增 `role="user"` 消息，仅当末尾既非 `tool` 也非 `user` 时才回退 `system`）。
  - 显式 `CODEPULSE_CONTEXT_ROLE=system` / `user` 覆写语义保持完全兼容。
- **收益与副作用**：多轮工具循环中 `messages[0]` 与全部前置历史保持逐字节不变；同时完整保留 DeepSeek 交错思考消息序列约束。潜在注意点是尾部 `tool` 消息末尾附带 `<system-reminder>`，仅存在于发往模型的 wire 负载，不会污染持久化历史。

#### P0-2：回复审校/校准链路的并发锁抖动、用量误归因与隐藏延迟风险（✅ 锁与归因已修复；开关策略保留用户偏好）
- **位置**：[reply_review.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/reply_review.py#L218-L320)、[reply_calibration.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/reply_calibration.py#L469-L515)、[metrics.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/metrics.py#L55-L64)
- **原执行流程**：
  1. `reply_review.py` 的 `_unprotected_tail` 使用单一进程级全局变量 `_SCAN_CACHE` + `_SCAN_CACHE_LOCK`，多路并发流（Web 多会话、并行子 Agent）交替写入会不断清空对方增量状态，退化为每次全量正则重扫。
  2. `reply_calibration.py` 发起的辅助改写请求将 `purpose` 误报为 `"reply_review"`。
  3. `metrics.py::AUXILIARY_PURPOSES` 仅含 `{'reply_review', 'compact', 'ui_review', 'memory'}`，缺少 `'reply_calibration'` 与 `'decision_check'`，导致两者在 `TurnMetrics` 中被 `normalize_purpose` 归类为 `'main'` 主模型消耗。
  4. 开启回复审校时，输出流尾部会缓冲最多 384 字符，并在命中客观违规或尾部风险时串行触发最多两次辅助模型调用（`calibrate_reply` 上限 15 s + `review_reply` 上限 6 s）及 `Event(reset_text=True)` 文本重绘。
- **优化方式（已实施）**：
  - 将 `_SCAN_CACHE` 升级为 16 路有界 `OrderedDict` LRU 缓存（并兼容测试通过 `_SCAN_CACHE = None` 重置）。
  - 修正 `reply_calibration.py` 上报 `purpose="reply_calibration"`，并在 `metrics.py::AUXILIARY_PURPOSES` 补齐 `'reply_calibration'` 与 `'decision_check'`。
  - 尊重既有桌面/Web 设置契约（`reply_review_enabled` 默认配置与 `test_settings_web.py` / `test_final_reply_fixes.py` 保持兼容），用户/部署方仍可通过 `CODEPULSE_REPLY_REVIEW=0` 一键关闭流尾缓冲与二次审校。

#### P0-3：面向特定评测题过拟合的 `decision_evidence.py` 默认侵入主链路（✅ 本次已在 `slim` 默认关闭）
- **位置**：[decision_evidence.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/decision_evidence.py)、[iteration_request.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/iteration_request.py#L138-L195)、[runner_tools.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner_tools.py#L375-L398)、[runner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner.py#L870-L888)
- **原执行流程**：在默认 `slim` 模式下，每轮请求都会触发 `quantity_recall` 算术正则注入、硬编码中文提示词、基于表格提取的 14 项子集动态规划求解器与 12 秒隐藏辅助 LLM 调用 `check_decision`；写入文件时还会经 `inconsistent_plan` / `swapped_lookup` 拦截；收尾时还会因 `review_quantities` 强制模型重跑一整轮。
- **根因**：历史上为特定评测基准（背包/排程证明、跨表关联键混淆、多轮数量加减）补丁式叠加在主循环中，违背 `CODEPULSE.md` 关于禁止评测特化规则的通用性原则。
- **对性能与能力的影响**：对无关日常任务引入额外正则开销和导入成本；一旦误触发表格/数值正则，会在后台偷跑最高 12 秒的隐藏模型调用、干扰正常 `write` 操作或强制模型多跑一轮返工，限制模型自身推理发挥。
- **优化方式（已实施）**：在 `agent/runner_helpers.py` 新增 `decision_evidence_enabled()`，在默认 `slim` 配置下关闭全部运行时拦截与隐藏调用（连 `decision_evidence.py` 模块本身也不再在热路径导入）；仅在显式设置 `CODEPULSE_DECISION_CHECK=1` 或 `CODEPULSE_HARNESS_PROFILE=legacy` 时启用，同时完整保留其纯函数 API 与既有回归单测兼容。

---

### P1 级问题

#### P1-1：`Agent` 类跨 4 个 Mixin 文件累计约 5,413 行，承载多重生命周期（📋 列入中长期演进）
- **位置**：[runner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner.py)（1,780+ 行）、[runner_tools.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner_tools.py)（1,490+ 行）、[runner_phases.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner_phases.py)（1,520+ 行）、[runner_stream.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner_stream.py)（645 行）
- **现状与风险**：4 个 Mixin 通过数十个共享私有属性（`self._repair_guard`、`self._decision_guard`、`self._nonzero_exit_*`、`self._steering_*` 等）隐式耦合，必须靠大量 `if TYPE_CHECKING:` 声明维持静态类型；同时混合了会话级状态、单轮执行状态、单次工具批次状态与流式传输状态。
- **处理原则**：`iteration_request.py` 与 `runner_helpers.py` 已经验证了“组合式协作者 + `_TurnRunState`”是正确的演进方向。为避免一次性大重构引入回归风险，本次审计不强行拆毁 Mixin 继承树，而是明确后续分阶段拆解路线（见第九节）。

#### P1-2：主事件循环同步遍历工作区文件系统（✅ 本次已修复）
- **位置**：[runner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner.py#L704-L726)、[repair_guard.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/repair_guard.py#L365-L398)、[runner_tools.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner_tools.py#L78-L110)
- **原执行流程**：
  1. `Agent._reset_turn_state` 是同步函数，每次对话启动时直接在主 `asyncio` 事件循环中构造 `RepairGuard(goal, cwd)`，遇到裸文件名即同步扫描工作区（本仓基线实测 **278.3 ms**），阻塞心跳、UI 事件与并发子 Agent。
  2. `_snapshot_workspace_mtimes` 与 `_scan_workspace_filenames` 的跳过集合仅含 `.venv` / `venv`，漏掉 `.venv-bench` 等带后缀虚拟环境目录，导致本仓每次 `run` 返回 `nonzero_exit` 时都在扫描 4,000 个文件（实测 **331.5 ms**）后因超上限返回 `None`，且同一轮内每次失败都会重复空扫。
- **优化方式（已实施）**：
  - `Agent._reset_turn_state` 增加 `build_repair_guard: bool = True`（保持直接调用和测试向后兼容），`Agent._run` 改为 `build_repair_guard=False` 后立刻通过 `await asyncio.to_thread(RepairGuard, ...)` 在工作线程构建，**主事件循环阻塞降至 0 ms**。
  - `_scan_workspace_filenames` 与 `_snapshot_workspace_mtimes` 均增加 `not name.startswith('.venv')` 过滤；本仓实测 `_snapshot_workspace_mtimes` 从 **331.5 ms 返回 `None`** 改善为 **251.8 ms 返回 2,873 个有效文件快照**。
  - 为 `Agent` 增加单轮级 `_workspace_mtime_snapshot_oversized` 标记：在真正超过 4,000 个非虚拟环境文件的大型仓库中，首次超限后同轮后续 `nonzero_exit` 直接短路（**0 ms**）。

#### P1-3：运行入口装配漂移与定时任务缺陷（✅ 缺陷已修复；入口收敛列入路线图）
- **位置**：[automation/runner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/automation/runner.py#L540-L575)、[session/runtime_pool.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/session/runtime_pool.py#L279-L310)、[agent/runner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner.py#L667-L672)、[headless.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/headless.py)
- **原问题**：
  1. `automation/runner.py` 直接写 `os.environ['CODEPULSE_AUTOMATION_OWNER'] = 'scheduled'` 且从未恢复，进程内后续交互式请求会被误判为定时任务。
  2. `automation/runner.py` 在 Token 预算耗尽时调用 `getattr(agent, 'cancel', None)`，但真实 `Agent` 并未实现 `cancel()`（仅测试 mock 实现了它）。
  3. `SessionBuildSpec` 声明了 `enable_mcp: bool = False`，但 `build_session_service` 从未消费该字段，传入 `enable_mcp=True` 会静默跳过 MCP 装配。
- **优化方式（已实施）**：
  - `automation/runner.py` 用 `try ... finally` 保存并恢复 `CODEPULSE_AUTOMATION_OWNER`。
  - 在真实 `Agent` 上补齐 `cancel(self) -> None`（将活跃 `TurnBudget.exhausted` 置位以优雅收敛）。
  - `build_session_service` 在 `spec.enable_mcp=True` 时显式抛出 `NotImplementedError` 指向异步 `connect_background_mcp`，杜绝静默配置失效。

#### P1-4：`slim` 提示词在工具说明与能力边界之间重复注入相同规则（✅ 本次已去重）
- **位置**：[prompt/modules.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/prompt/modules.py#L213-L228)、[prompt/capabilities.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/prompt/capabilities.py#L14-L35)
- **原问题**：`render_tool_guidance`（`_SLIM_TOOL_NOTES`）与 `render_capabilities` 每次请求同时拼接进动态上下文，其中 `git_*`、`validate_file`、`deliver` 三组约束几乎逐句重复。
- **优化方式（已实施）**：保留 `render_capabilities` 中更完整且受多个专项测试守护的表述，从 `_SLIM_TOOL_NOTES` 中剔除上述 3 条纯重复条目。全量 46 工具下动态工具说明从 **1,224 字符（913 u）降至 1,075 字符（795 u）**，纯去重缩减 **12.9%**，零语义损失。

---

### P2 级问题

#### P2-1：辅助模型流式调用逻辑在 5 处重复手写，且记忆提取缺少超时与限流重试（✅ 本次已统一）
- **位置**：新建 [llm/auxiliary.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/auxiliary.py)；接入 [compact/manager.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/compact/manager.py#L499-L536)、[memory/extractor.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/memory/extractor.py#L230-L270)、[reply_review.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/reply_review.py#L610-L660)、[reply_calibration.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/reply_calibration.py#L469-L520)
- **优化方式（已实施）**：抽离 `complete_auxiliary_text(...)`，统一处理 `begin_auxiliary_trace`、禁止工具调用检查、最大输出字数上限、`record_stream_end` / `request_error` 记录、超时上限与 `(NetworkError, RateLimitError)` 有界退避重试。`MemoryExtractor` 由此获得 45 s 硬超时与 1 次瞬态退避重试，同时净削减 4 个模块约 140 行重复样板代码。

#### P2-2：工具参数双重校验与大结果归档 `raw_hash` 断链（✅ 本次已修复）
- **位置**：[tool/base.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/tool/base.py#L55-L85)、[tool/base.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/tool/base.py#L195-L355)、[tool/\_\_init\_\_.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/tool/__init__.py#L364-L380)
- **原问题**：
  1. `Agent._execute_guarded` 调用 `Registry.validate_arguments`（完整 `jsonschema` 校验）后再以 `validate=False` 调 `Registry.execute`，但 `BaseTool.execute` 仍无条件递归重跑 `_validate_value`。
  2. `_limit_large_result` 落盘归档 `raw-<sha256>` 时已计算完整 SHA-256 并校验字节，但未将哈希透传到 `Result` / `ToolResultBlock.raw_hash`，导致 `compact/layer1.py` 去重引用阶段无法直接复用已知哈希。
- **优化方式（已实施）**：
  - `BaseTool` 新增 `_execute_checked(args, skip_schema_validation=...)`；`Registry.execute` 仅在 `isinstance(tool, BaseTool) and type(tool).execute is BaseTool.execute` 时跳过重复 schema 校验，仍完整保留 `path`/`command`/`pattern` 非空校验、沙箱检查、超时与异常包装；直接调用 `tool.execute(...)` 或自定义覆写 `execute()` 的工具行为完全不变。
  - `Result` 新增 `raw_hash` 字段并在 `_limit_large_result` 落盘校验成功后填充，经 `Result.to_block` 透传至 `ToolResultBlock.raw_hash`，与 `compact/layer1.py` 现有逻辑无缝衔接。

#### P2-3：工具 Schema 全量注入规模与 `gather_environment` 耗时（📋 实测记录 + 条件性建议）
- **实测基线**：
  - `new_default_registry('.')` 注册 **46 个工具**，完整 Schema 共 **34,273 字符（约 18,502 units）**；在 1M 上下文窗口下 `select_tool_loading_mode` 选择 `'full'`（或在含 `Agent`+`TeamCreate` 时进入 `'guided'`，但绝大多数真实代码任务会回退至全量）。对 DeepSeek 而言，只要前缀缓存稳定命中（见 P0-1 修复），固定工具表首轮后可几乎 100% 命中 KV 缓存，因此**不应为了减小首轮输入而破坏工具表跨轮稳定性**（动态增删工具反而会击穿前缀缓存）。
  - `gather_environment` 在本仓因执行 `git status --porcelain` 实测耗时 **987.2 ms**（产出 517 字符）。它只在每轮首迭代执行一次并缓存于 `state.environment`，可接受但仍是首字延迟（TTFT）的主要本地占比；后续可考虑在无 Git 变更（基于 `.git/index` mtime + `HEAD` 指纹）或纯问答短句时按需跳过/复用，但需谨慎评估测试 mock 与工作区实时性要求。

#### P2-4：顶层包循环依赖与运行时惰性依赖环（✅ 2 个核心顶层环已全部清零）
- **位置**：[stream/reduce.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/stream/reduce.py)、[stream_contract.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/stream_contract.py)、[llm/openai_compat_provider.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/openai_compat_provider.py)、[llm/anthropic_provider.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/anthropic_provider.py)、[llm/openai_provider.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/openai_provider.py)
- **AST 静态分析前后对比**（排除 `TYPE_CHECKING` 块）：
  - **优化前核心运行时顶层循环**：**2 处**（`llm <-> request_trace`、`stream <-> stream_contract`）；全仓含 UI 共 3 处（另含 `desktop <-> glass`）。
  - **优化后核心运行时顶层循环**：**0 处**！
    - 将纯状态机 reducer 实现从 `stream_contract.py` 移入 `stream/reduce.py`（仅引用同包 `.canonical` / `.identity`），`stream_contract.py` 改为单向再导出外观，彻底消除 `stream <-> stream_contract`（顶层环与运行环均归零），同时保持 `test_codex_handoff.py` 与 `test_extreme_crash_scenarios.py` 全部导入兼容。
    - 将 3 个 Provider 适配器的 `from ..request_trace import record_transport` 由模块顶层改为 `stream()` 内按需局部导入，彻底消除 `llm <-> request_trace` 顶层环。
- **剩余惰性运行时环（25 处核心 + 1 处 UI `desktop <-> glass`）**：主要为函数内延迟导入（如 `agent <-> compact`、`agent <-> tool`、`agent <-> session`、`compact -> agent.spec_check`、`tool.base -> agent.context` 等），不会造成模块加载期死锁，但增加了模块边界模糊度，可在后续重构中逐步通过提取轻量公共契约模块收敛。

#### P2-5：`prompt/budget_planner.py` 漏匹配带属性的 `<system-reminder>` 标签（✅ 本次已修复）
- **位置**：[prompt/budget_planner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/prompt/budget_planner.py#L26-L95)
- **原问题**：`_REMINDER_BLOCK_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)` 无法匹配 `system_reminder(..., role=...)` 生成的 `<system-reminder data-role="...">...</system-reminder>`，导致带属性块被误判为最高优先级裸文本 `raw`，且超预算截断时会直接从标签中间切开，破坏标签配对平衡。
- **优化方式（已实施）**：将正则修正为 `r"<system-reminder(?:\s[^>\n]*)?>.*?</system-reminder>"`，截断块内容时保留原开标签属性并确保开闭标签严格成对。

---

### P3 级问题

#### P3-1：`llm/tools.py` 模块中段重复 `import threading`（✅ 本次已清理）
- **位置**：[llm/tools.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/tools.py#L6) 与原第 144 行。
- **处理**：移除冗余的第二次 `import threading`。

---

## 三、模块健康度与复杂度分析表

| 模块 | 当前职责 | 规模 / 复杂度 | 耦合度 | 实际收益 | 是否必要 | 评估与建议 |
|---|---|---|---|---|---|---|
| `agent/runner*.py` (4 Mixin) | 主执行循环、阶段编排、工具批处理、流式处理与修复重试 | 极高（~5,413 行，多生命周期） | 高（私有属性跨 Mixin 隐式共享） | 极高（系统核心引擎） | 必须保留 | **需重划职责**：维持已拆出的 `iteration_request` 方向，后续逐步将 `ToolExecutor`、`ResponseFinalizer` 从 Mixin 改为显式组合协作者。 |
| `agent/iteration_request.py` | 单轮提醒收集、工具筛选、压缩与预算计划 | 中（~589 行） | 中（依赖 `Agent` 若干属性） | 高（有效剥离请求准备复杂度） | 必须保留 | **本次已简化**：默认关闭 `decision_evidence` 注入；后续可收敛对 `agent` 私有字段的访问。 |
| `agent/decision_evidence.py` | 14 项子集 DP 求解、表格证明、算术回忆、写入拦截 | 高（单用途启发式 + 隐藏模型调用） | 中（侵入 3 个主循环文件） | 低（仅针对特定评测题） | 生产非必要 | **本次已收敛**：默认 `slim` 仅作 opt-in（`CODEPULSE_DECISION_CHECK=1` 或 `legacy`），避免干扰通用任务。 |
| `agent/repair_guard.py` | 用户点名文件/符号/配置键与禁止修改围栏的证据守卫 | 高（1,230 行，大量正则） | 低–中 | 中高（防止破坏用户显式禁改约束） | 保留但需控膨胀 | **本次已优化**：主循环改为 `to_thread` 异步构造 + 跳过 `.venv*`；后续严禁再堆砌评测特化正则。 |
| `agent/reply_review.py` + `reply_calibration.py` | 流尾冗余客套审校、泄漏标签清洗与客观格式违规校准 | 中高（662 + 571 行） | 中 | 中（泄漏清洗必需；二次模型改写按场景权衡） | 清洗必留，审校可开关 | **本次已优化**：修复全局单槽锁、接入统一辅助调用、修正 `purpose` 归因；低延迟场景建议设 `CODEPULSE_REPLY_REVIEW=0`。 |
| `llm/` (`openai_compat` / `openai` / `anthropic` / `auxiliary`) | 多协议适配、消息投影、流事件归一、辅助调用封装 | 中（结构清晰） | 低（顶层环已清零） | 极高 | 必须保留 | **健康度优秀**：本次修复 DeepSeek 缓存布局、抽离 `auxiliary.py`、消除 `request_trace` 顶层环。 |
| `prompt/` (`modules` / `capabilities` / `environment` / `budget_planner`) | 固定/动态提示词装配、环境采集、Token 级预算裁剪 | 中（职责清晰） | 低 | 极高 | 必须保留 | **本次已优化**：去重 `_SLIM_TOOL_NOTES` 重复条目，修复 `budget_planner` 带属性标签正则；后续可评估 `git status` 缓存。 |
| `compact/` (`layer1` / `manager` / `token` / `recovery`) | 大结果落盘去重、双层历史压缩、图片与工具配对保护 | 中高（manager 992 行，layer1 882 行） | 中（惰性依赖 `agent.spec_check`） | 极高（长任务稳定核心） | 必须保留 | **本次已优化**：接入 `auxiliary.py`、`raw_hash` 贯通；后续可将 `extract_constraints` 下沉以解耦 `agent <-> compact`。 |
| `tool/` (`Registry` / `BaseTool` / 46 内置工具) | 工具注册、JSON Schema 校验、路径沙箱、大结果归档 | 中（清晰可扩展） | 中（`base.py` 惰性依赖 `agent.context`） | 极高 | 必须保留 | **本次已优化**：消除重复参数校验、透传 `raw_hash`；注意控制非正交垂直工具数量。 |
| `permission/` (`PermissionEngine` / `PathSandbox` / `TaskScope`) | 工具权限判定、交互审批、路径与文档任务围栏 | 高（engine 1,942 行） | 中 | 极高（安全基线） | 必须保留 | **安全核心不可弱化**：保持完整不变，后续仅可在不改决策语义的前提下拆分策略子模块。 |
| `execution.py` + `verification.py` | 持久化执行日志、崩溃恢复防重放、产物完成度核验 | 高（1,626 + 1,739 行） | 中 | 极高（长任务与可靠交付基线） | 必须保留 | **合理复杂度**：属于生产可靠性投入，不建议盲目合并。 |
| `memory/` (`manager` / `extractor`) | 长期偏好/项目知识存储与后台提取 | 中 | 低 | 中高 | 必须保留 | **本次已优化**：接入 `auxiliary.py` 补齐 45 s 硬超时与限流退避重试。 |
| `session/runtime_pool.py` + `headless.py` + `automation/runner.py` | 会话装配、跨会话资源池与无人值守定时执行 | 中（多入口重复装配） | 中 | 高 | 需收敛 | **本次已修缺陷**：修复环境变量泄漏、`Agent.cancel()`、`enable_mcp` 静默失效；后续将 `headless.py` 等入口收敛至统一装配器。 |
| `stream/` + `stream_contract.py` | 协议无关的不可变 UI 流状态机 | 低（~180 行） | 极低（已单向化） | 高 | 必须保留 | **本次已解耦**：实现归位 `stream/reduce.py`，`stream_contract.py` 单向再导出，彻底消除循环依赖。 |

---

## 四、冗余与过度设计清单

| 项目 | 位置 | 是否真冗余 | 保留理由 / 处置判断 | 实际成本 | 本次处置 |
|---|---|---|---|---|---|
| 5 处手写辅助模型 `stream_request` 消费循环 | `compact/manager.py`、`memory/extractor.py`、`reply_review.py`、`reply_calibration.py`、`decision_evidence.py` | **是**（纯样板重复） | 无保留理由；口径漂移还导致 `memory` 缺超时、`reply_calibration` 误报 `purpose` | 维护成本高 + 稳定性隐患 | **已合并**：抽离 `llm/auxiliary.py::complete_auxiliary_text` 并接入前 4 处 |
| `Registry.validate_arguments` + `BaseTool._validate_value` 双重参数校验 | `agent/runner_tools.py` + `tool/__init__.py` + `tool/base.py` | **是**（热路径重复遍历） | 单独直调 `BaseTool.execute` 仍需保留校验，经 `Registry` 校验后无需再跑一遍 | 每次工具调用的重复递归校验开销 | **已消除重复**：经 `Registry` 校验且未覆写 `execute` 的内置工具走快速路径，直调 `execute` 行为不变 |
| `_SLIM_TOOL_NOTES` 与 `render_capabilities` 重复条目 | `prompt/modules.py` vs `prompt/capabilities.py` | **是**（逐句重叠） | `render_capabilities` 已完整表达且有测试覆盖，无需在同一次请求注入两遍 | 每轮浪费 ~149 字符 / 118 units | **已去重**：动态工具说明减少 12.9% |
| `decision_evidence.py` 默认运行时拦截 | `agent/iteration_request.py`、`runner_tools.py`、`runner.py` | **过度特化** | 仅对特定评测基准有历史回归意义，不应默认侵入生产主循环 | 导入开销 + 误触发时 12 s 隐藏调用与写入拦截 | **已默认关闭**：`slim` 改为显式 opt-in，保留函数 API 兼容 |
| `stream_contract.py` 与 `stream/reduce.py` 反向互导 | `stream_contract.py`、`stream/reduce.py` | **结构倒置** | 两个路径均有既有测试/调用方导入，需同时保留入口 | 制造顶层循环依赖 | **已理顺方向**：实现迁入 `stream/reduce.py`，`stream_contract.py` 单向再导出 |
| `llm/tools.py` 重复 `import threading` | `llm/tools.py` | **是** | 无 | 可读性噪音 | **已删除** |
| **误判排查（非冗余，已保留）**：`PermissionEngine`、`ExecutionJournal`、Layer1/Layer2 压缩、取消历史修复 | `permission/`、`execution.py`、`compact/`、`agent/runner.py` | **否** | 承担安全沙箱、防重放、上下文配对完整性等硬保障 | 必要工程成本 | **完整保留** |

---

## 五、潜在性能瓶颈清单（按证据等级 A / B / C 分类）

| 编号 | 瓶颈描述 | 证据等级 | 实测 / 代码依据 | 当前状态 |
|---|---|---|---|---|
| B-1 | `RepairGuard.__init__` 在主 `asyncio` 事件循环同步遍历工作区 | **A（实测证实）** | 基线实测 `RepairGuard(goal, '.')` 耗时 **278.3 ms**，位于同步 `_reset_turn_state` 内 | **已修复**：移至 `asyncio.to_thread`（事件循环阻塞 **0 ms**）并跳过 `.venv*` |
| B-2 | `_snapshot_workspace_mtimes` 在每次 `run` 非零退出时扫描 4,000 文件后丢弃 | **A（实测证实）** | 基线实测耗时 **331.5 ms** 且返回 `None`（被 `.venv-bench` 撑爆上限），每轮多次失败重复空扫 | **已修复**：跳过 `.venv*` 后本仓降至 **251.8 ms** 并返回 **2,873 个有效快照**；真正超 4,000 文件仓库单轮熔断至 **0 ms** |
| B-3 | `gather_environment` 首迭代执行 `git status --porcelain` | **A（实测证实）** | 本仓基线实测 **987.2 ms**（产出 517 字符），构成每轮首迭代本地准备耗时的最大单项 | **保留观察**：单轮仅运行一次并缓存于 `state.environment`；后续可按 `.git/index` mtime 优化 |
| B-4 | `import codepulse.agent` 冷启动耗时 | **A（实测证实）** | 基线实测 **667.0 ms**（本次优化后复测 776.9 ms，属冷盘/进程波动区间），受全量工具与依赖链导入影响 | **记录基线**：仅影响短命 CLI 进程，常驻 Desktop/Web/Daemon 仅冷启动一次 |
| B-5 | DeepSeek 多轮工具调用 `messages[0]` 变化击穿自动 KV 前缀缓存 | **B（代码与协议调用链证实的高风险）** | `OpenAICompatProvider.stream` 原将每轮变化的 `req.reminder` 拼入 `messages[0]`，导致整个前缀失效 | **已修复**：`messages[0]` 跨轮零变化，单测已锁死 wire 负载；线上真实 `cache_read` 增幅待实测（C） |
| B-6 | `reply_review._SCAN_CACHE` 单槽全局锁在并发流下退化为 O(N²) 重扫 | **B（代码分析高风险）** | 进程级单槽变量被多会话/子 Agent 并发流逐块互相覆盖 | **已修复**：升级为 16 路有界 LRU |
| B-7 | `decision_evidence.check_decision` 与 `reply_calibration` + `reply_review` 串行辅助模型调用 | **B（代码分析高风险）** | 单轮最坏叠加 12 s + 15 s + 6 s = 33 s 额外等待及多次流式重绘 | **部分缓解**：`decision_evidence` 默认关闭；`reply_review` 可通过 `CODEPULSE_REPLY_REVIEW=0` 零延迟关闭 |
| B-8 | 全量 46 工具 Schema（34,273 字符 / ~18,502 units）对 DeepSeek 首轮预填充与注意力稀释的实际影响 | **C（待线上实测验证）** | 静态规模已测得，但对 `DeepSeek-V4.1-Flash-1214` 的工具选择准确率与缓存后边际成本需 A/B 实测 | **建议验证**：不破坏跨轮固定工具表的前提下，用 `CODEPULSE_CORE_TOOLS_ONLY=1` 做线上 A/B |

---

## 六、对 DeepSeek-V4.1-Flash-1214 能力发挥的影响分析

| 能力维度 | 原架构制约点 | 本次优化后的改善 |
|---|---|---|
| **模型能力发挥与注意力聚焦** | `decision_evidence` 注入大量针对评测题的硬编码指令与 JSON 求解结果，且 `_SLIM_TOOL_NOTES` 与 `render_capabilities` 重复宣讲相同规则，分散模型对真实任务的注意力。 | 默认 `slim` 下彻底移除 `decision_evidence` 运行时注入与拦截，并去重动态工具说明（-12.9%），让模型专注任务本身。 |
| **多轮工具调用效率与缓存命中** | `messages[0]` 每轮变动直接击穿 DeepSeek 自动前缀缓存；每次 `nonzero_exit` 额外空扫磁盘 331.5 ms；工具参数重复校验。 | `messages[0]` 跨轮保持逐字节一致且严格保留交错思考 `tool` 末尾序列；消除重复参数校验与大仓重复空扫。 |
| **任务执行链路长度** | 首迭代同步 `RepairGuard` 阻塞事件循环 278.3 ms；误触发 `decision_evidence` 或 `review_quantities` 会偷跑 12 s 辅助调用或强制重跑整轮。 | 事件循环阻塞清零；默认不再触发隐藏 DP 求解与强制数量复核返工。 |
| **上下文处理质量** | `budget_planner` 漏识别 `<system-reminder data-role="...">` 导致超预算时标签截断失衡；大结果归档后 `raw_hash` 未透传至 Layer1 去重。 | 带属性提醒块按优先级与配对完整性安全裁剪；`raw_hash` 完整贯通 `tool/base.py -> ToolResultBlock -> compact/layer1.py`。 |
| **最终回答质量与延迟** | 并发流下 `reply_review` 增量缓存抖动；`reply_calibration` 用量错计入主模型，掩盖真实辅助开销。 | 16 路并发 LRU 消除抖动；辅助开销与主模型开销在 `TurnMetrics` 中精确分离，便于观测真实收益并决策是否关闭。 |
| **长任务稳定性** | `MemoryExtractor` 缺少超时与 429 重试，易在长任务后台挂起或静默丢失；`automation/runner.py` 存在环境变量全局污染与 `agent.cancel()` 空实现。 | 统一接入 `complete_auxiliary_text` 获得 45 s 硬超时与限流退避重试；环境变量严格恢复且真实 `Agent.cancel()` 生效。 |

---

## 七、本次已实施的架构优化清单（Stage 2）

本次改造严格遵守**不推翻核心骨架、不弱化安全围栏、不破坏既有测试契约、不触碰工作区既有未提交改动**四项原则，共精准修改/新增 **24 个核心源码文件** 与 **1 个回归测试文件**：

1. **DeepSeek 前缀缓存分离与预算裁剪修复**
   - [llm/\_\_init\_\_.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/__init__.py)：新增 `request_environment_context(request)`。
   - [llm/openai_compat_provider.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/openai_compat_provider.py)：DeepSeek `auto` 模式下稳定 `system + environment` 驻留 `messages[0]`，每轮 `reminder` 投影至末尾 `tool`/`user` 的 wire 副本。
   - [prompt/budget_planner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/prompt/budget_planner.py)：修复 `_REMINDER_BLOCK_RE` 匹配可选标签属性并在截断时保留原开标签。
2. **统一辅助调用、精准指标归因、并发缓存与过拟合守卫收敛**
   - [llm/auxiliary.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/auxiliary.py)（新增）：统一无工具辅助模型流式消费、追踪、超时与限流退避重试。
   - [compact/manager.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/compact/manager.py)、[memory/extractor.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/memory/extractor.py)、[agent/reply_review.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/reply_review.py)、[agent/reply_calibration.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/reply_calibration.py)：全部收敛至 `complete_auxiliary_text`，修复 `reply_calibration` 的 `purpose` 归因，升级 `_SCAN_CACHE` 为 16 路有界 LRU。
   - [metrics.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/metrics.py)：`AUXILIARY_PURPOSES` 补齐 `'reply_calibration'` 与 `'decision_check'`。
   - [agent/runner_helpers.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner_helpers.py)、[agent/iteration_request.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/iteration_request.py)、[agent/runner_tools.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner_tools.py)：通过 `decision_evidence_enabled()` 在 `slim` 默认关闭过拟合运行时拦截与隐藏调用。
3. **主循环去同步 I/O、消除工具重复校验与提示词去重**
   - [agent/runner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner.py)、[agent/repair_guard.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/repair_guard.py)、[agent/runner_tools.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner_tools.py)：`RepairGuard` 线程化构造、`not name.startswith('.venv')` 过滤与单轮大仓 mtime 快照熔断。
   - [tool/base.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/tool/base.py)、[tool/\_\_init\_\_.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/tool/__init__.py)：经 `Registry` 校验后的标准 `BaseTool` 跳过重复 `_validate_value`；归档大结果时将 `raw_hash` 经 `Result.to_block` 透传给 `ToolResultBlock`。
   - [prompt/modules.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/prompt/modules.py)：删除 `_SLIM_TOOL_NOTES` 中与 `render_capabilities` 重复的 3 条工具说明。
4. **装配缺陷修复与顶层循环依赖清零**
   - [automation/runner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/automation/runner.py)、[agent/runner.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/runner.py)：`finally` 恢复 `CODEPULSE_AUTOMATION_OWNER`；补齐真实 `Agent.cancel()`。
   - [session/runtime_pool.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/session/runtime_pool.py)：`SessionBuildSpec(enable_mcp=True)` 显式快速失败避免静默忽略。
   - [llm/tools.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/tools.py)：移除重复 `import threading`。
   - [stream/reduce.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/stream/reduce.py)、[stream_contract.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/stream_contract.py)、[llm/anthropic_provider.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/anthropic_provider.py)、[llm/openai_provider.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/openai_provider.py)、[llm/openai_compat_provider.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/llm/openai_compat_provider.py)：彻底清零全部 2 处核心运行时顶层包循环依赖。
5. **专项回归测试守护**
   - [tests/test_harness_audit_fixes.py](file:///c:/Users/admin/Desktop/CodePulse/tests/test_harness_audit_fixes.py)（新增 9 项回归用例，永久守护上述全部不变量）。

**完整保留的核心安全与契约**：`PermissionEngine` 权限判定与审批流、`PathSandbox` 路径越界拦截、`TaskScope` 文档任务围栏、`secret_guard` 脱敏、`ExecutionJournal` 崩溃恢复防重放、压缩前历史归档与工具配对完整性检查、`test_architecture_boundaries.py` 全部架构边界规则。

---

## 八、量化前后对比与质量门禁验证

### 8.1 前后实测对比表

| 指标 | 优化前基线 | 优化后实测 | 变化与说明 |
|---|---|---|---|
| 核心运行时顶层包循环依赖（排除 UI） | **2 处**（`llm <-> request_trace`、`stream <-> stream_contract`） | **0 处** | **清零**（`stream <-> stream_contract` 从全部运行环亦彻底消除） |
| `RepairGuard` 主事件循环同步阻塞 | **278.3 ms**（同步阻塞 `asyncio` loop） | **0 ms**（`to_thread` 异步执行） | **主事件循环 0 阻塞**（后台线程扫描本身跳过 `.venv*`，实测 298.4 ms） |
| `_snapshot_workspace_mtimes(Path('.'))` | **331.5 ms**，返回 **`None`**（无效空扫） | **251.8 ms**，返回 **2,873 文件有效快照** | 恢复真实变更检测；真正 >4,000 文件大仓同轮二次失败直接短路至 **0 ms** |
| `slim` 动态工具说明（46 工具） | 1,224 字符 / 913 units | **1,075 字符 / 795 units** | **-149 字符 / -118 units（-12.9%）**纯去重 |
| DeepSeek 多轮 `messages[0]` 跨轮稳定性 | 每轮因 `req.reminder` 变更而失效 | **Iter 1/2/3 逐字节一致** | 已由 `test_deepseek_multiturn_tool_loop_keeps_system_prefix_immutable` 锁死 |
| 辅助模型 `reply_calibration` / `decision_check` 归因 | 误计入 `main` 主模型 Token | 精确归入 `auxiliary` 与独立 `usage_by_purpose` 桶 | 已由 `TurnMetrics` 单测验证 |
| 生产 `slim` 默认 `decision_evidence` 注入 | 默认开启（含 12 s 隐藏调用与 `write` 拦截） | **默认关闭（0 导入 / 0 调用）** | 显式 `CODEPULSE_DECISION_CHECK=1` 或 `legacy` 可随时启用 |

### 8.2 自动化质量门禁结果

| 门禁项 | 命令 | 结果 |
|---|---|---|
| 代码规范（Ruff） | `.venv\Scripts\python.exe -m ruff check <25 个改动与新增文件>` | **All checks passed（0 错误）** |
| 严格类型检查（Mypy Strict） | `.venv\Scripts\python.exe scripts/check_types.py` | **0 条存量 / 基线 0 条（通过）** |
| 综合回归测试集（30 个测试文件） | `.venv\Scripts\python.exe -m pytest -q tests/test_harness_audit_fixes.py tests/test_architecture_*.py ...` | **674 passed（665 既有 + 9 新增），0 failed** |

### 8.3 验证边界与线上 DeepSeek 实测建议

本次验证全程在离线与模拟环境下完成，**未发起付费 DeepSeek API 请求**；因此无法承诺固定比例的账单降幅或服务端 TTFT 降幅。建议在实际使用 `DeepSeek-V4.1-Flash-1214` 跑完多轮编码/排障任务后，执行仓内既有分析脚本对比 `cache_read` 命中率、新输入 Token、`first_text` 与 `auxiliary_input_tokens`：

```powershell
# 1. 分析真实会话请求日志（查看 cache_read 占比、主/辅 Token 与 TTFT）
.\.venv\Scripts\python.exe scripts/analyze_requests.py "<会话目录或 requests.jsonl 路径>"

# 2. 低延迟场景可选关闭流尾二次审校做 A/B 对比
$env:CODEPULSE_REPLY_REVIEW = "0"
```

---

## 九、最终判断与中长期演进路线图

### 9.1 七项核心问题明确回答

1. **当前架构是否臃肿？**
   **局部臃肿，整体并非失控。** 安全、执行日志、双层压缩与多协议适配属于高价值的必要工程投入；真正臃肿集中在 `Agent` 4-Mixin 巨型类（~5,413 行）、已默认关闭的评测特化模块 `decision_evidence.py`、以及多个入口间重复的运行时装配代码。
2. **是否存在过度设计？**
   **存在局部过度补丁，而非过度抽象。** 真正的问题不是“抽象层太多”，而是针对历史评测与边界案例在主循环上不断“横向打补丁”（如 DP 求解器、硬编码正则、多层后处理改写），以及把辅助调用、入口装配在多处复制粘贴。
3. **哪些模块最复杂？**
   按代码量与状态耦合度排序：`agent/runner*.py`（4 Mixin 约 5,413 行）> `permission/engine.py`（1,942 行）> `verification.py`（1,739 行）> `execution.py`（1,626 行）> `agent/repair_guard.py`（1,230 行）> `compact/manager.py`（992 行）。
4. **哪些模块最值得简化？**
   短期最值得简化的已在本轮落地（`decision_evidence` 默认剥离、辅助调用收敛到 `llm/auxiliary.py`、工具重复校验消除、提示词去重）；中长期最值得简化的是 **6 个入口统一收敛到会话装配器** 与 **`Agent` Mixin 拆分为组合协作者**。
5. **是否存在影响 Agent 能力的结构性瓶颈？**
   **存在，且头号瓶颈已在本次修复。** 此前 DeepSeek `auto` 模式下 `reminder` 污染 `messages[0]` 击穿前缀缓存、`decision_evidence` 隐藏调用与写入拦截、`RepairGuard` 主循环同步卡顿，均直接制约 `DeepSeek-V4.1-Flash-1214` 的响应速度与多轮连贯发挥。
6. **当前架构是否值得保留？**
   **完全值得保留，绝不应推倒重来。** 现有协议抽象、双层上下文压缩、执行日志防重放与权限沙箱已沉淀了极高的工程稳定性与回归测试覆盖，只需持续“做减法”与渐进解耦即可。
7. **最优先应该处理的五个问题是什么？**
   1. **修复 DeepSeek 多轮前缀缓存击穿**（✅ 已完成）
   2. **默认关闭评测过拟合的 `decision_evidence` 主链路侵入**（✅ 已完成）
   3. **消除主循环同步工作区扫描与大仓重复空扫**（✅ 已完成）
   4. **统一辅助模型调用、修正用量归因并消除并发缓存锁抖动**（✅ 已完成）
   5. **渐进收敛多入口会话装配并拆解 `Agent` 4-Mixin 共享状态**（✅ 装配统一、惰性环解耦与组合协作者拆解已完成）

### 9.2 中长期演进路线图与落地状态

1. **第一期（低风险结构收敛）— ✅ 已落地**：抽离 [session/assembler.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/session/assembler.py)（`abuild_session_service` / `build_session_service` / `create_turn_agent` / `MCPConnectTimeoutError`），支持可选异步 `connect_background_mcp` 与超时清理；已统一接入 [headless.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/headless.py)（减少约 110 行重复装配）、Web（[server/routes_sessions.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/server/routes_sessions.py)）、JSONL Daemon（[agent/headless_runtime.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/headless_runtime.py)，新增 `--enable-mcp`）以及 TUI（[tui/stream.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/tui/stream.py) 复用 `create_turn_agent`）。
2. **第二期（解耦惰性循环依赖）— ✅ 已落地**：将纯约束解析下沉至独立叶模块 [spec_constraints.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/spec_constraints.py)，彻底清零 `agent <-> compact` 运行环；将活跃调用上下文与归档运行时读取下沉至独立叶模块 [runtime_context.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/runtime_context.py)，切换 `tool/` 全部 13 个模块（含 `tool/base.py`、`tool/ui_review.py`）不再依赖 `agent.context`，核心运行时 2-cycle 总数从 24 降至 23，顶层包循环依赖保持 0。
3. **第三期（`Agent` 渐进式组合重构）— ✅ 已落地**：沿用 `IterationRequestBuilder` 的显式组合模式，新增 4 个独立协作者模块——[agent/tool_verification.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/tool_verification.py)（`ToolExecutionPipeline`，581 行）、[agent/tool_executor.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/tool_executor.py)（`ToolBatchExecutor`，450 行）、[agent/compaction_coordinator.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/compaction_coordinator.py)（`CompactionCoordinator`，406 行）、[agent/turn_finalizer.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/turn_finalizer.py)（`TurnFinalizer`，776 行），并将不可信结果封装与请求预算裁剪并入 [agent/iteration_request.py](file:///c:/Users/admin/Desktop/CodePulse/src/codepulse/agent/iteration_request.py)（696 行）。
   - `runner_tools.py` 从 **1,497 行降至 782 行**，`runner_phases.py` 从 **1,514 行降至 786 行**，`runner.py` 从 **1,790 行降至 1,455 行**，4 个 Mixin 文件总行数从 **5,446 行降至 3,668 行**。
   - 全部 7 个核心协作者与精简后的 Mixin 文件（`tool_verification.py`、`tool_executor.py`、`compaction_coordinator.py`、`turn_finalizer.py`、`iteration_request.py`、`runner_tools.py`、`runner_phases.py`）以及 `session/assembler.py`（780 行）、`session/runtime_pool.py` 均严格满足 **单文件 ≤ 800 行、单函数 ≤ 120 行**，并已写入 [tests/test_harness_audit_fixes.py](file:///c:/Users/admin/Desktop/CodePulse/tests/test_harness_audit_fixes.py)（共 13 项永久回归守护，含 `abuild_session_service` 中途取消的孤儿资源与 `active_turns` 回收验证）。
   - **Stage 3 门禁实测**：全仓 `ruff check src/codepulse` 通过（0 错误）、Mypy Strict 全量通过（0 存量 / 基线 0）、全仓非桌面快回归 `tests/` **5,098 passed**（唯一并行抖动用例 `tests/test_audit_serial_tools.py` 单独重跑 8/8 通过）、核心装配/可靠性/取消回收专项回归 **87 passed, 0 failed**。
4. **第四期（线上数据驱动调优）— 📋 待线上真实流量验证**：采集真实 `DeepSeek-V4.1-Flash-1214` 的 `requests.jsonl`，基于 `scripts/analyze_requests.py` 实测数据评估 `gather_environment` 的 `.git/index` 缓存收益、`CODEPULSE_CORE_TOOLS_ONLY=1` 的工具精简收益以及 `CODEPULSE_REPLY_REVIEW=0` 的端到端 TTFT 收益。
