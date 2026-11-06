# 整改实施记录（2026-11-03）

核对对象：`docs/remediation-plan-2026-11-03.md` 与当前工作树。方案抓住了工具结果预算的单位错误；部分建议需要调整实现方式，部分属于后续独立重构。

## 已实施

| 项目 | 实际改动与边界 |
| --- | --- |
| P0-1 字符预算 | 单条工具结果按 64,000 字符、一条消息按 160,000 字符判断；重复结果阈值同样改用字符。保留首 4,096 / 尾 1,024 字符，并限制预览正文最多 160 行。完整原文仍写入归档，持久历史不改成预览。 |
| P0-1 合计预算补充 | 已处理过的结果、预览包装和归档路径都计入消息总量，修复原实现只扣除原文、不加回预览的漏算。已冻结的历史投影仍保持稳定；写盘失败或自引用时保留原文，预算属于尽力约束。 |
| P0-2 归档读取 | 根据当前 Agent 的会话归档目录识别文件，绕过该目录内文件的 `already_read` 短路，追加分页提示；普通文件去重不变。拒绝生成指向自身的归档预览。 |
| P0-3 命令输出 | stdout / stderr 各保留 30,000 字符。另修正更底层的字节捕获上限：每流预留 120,000 字节，再按字符裁切，避免中文或 emoji 在到达展示上限前丢失。JSON 元信息和转义仍会占用最终结果空间。 |
| P0-4 调整执行方式 | 保留通用 `MAX_CONTENT = 256 * 1024`。将文本读取的字节上限独立为 `MAX_READ_BYTES = 256 * 1024`，与 48K 字符展示上限分开命名、分开使用。 |
| P1-1 能力描述去重 | 删除与工具 schema 重复的 read、文档图像读取、find/search、write/edit、检索工具简介、load_skill、子 Agent 目录介绍；保留检索来源、视觉边界、预览流程、交付与验证等策略。 |
| P1-2 提醒频率 | 常规回复提醒改为第 1、5、9……轮注入。规划模式约束及一次性的 Hook 提醒仍按各自规则及时发送。 |
| P1-3 请求估算复用 | `usage_categories` 接受已算出的总量，常规轮次不再隐式重复估算；压缩改变输入后重建请求并重新计算，不能跨内容变更沿用旧值。 |
| P1-4 连接复用 | 普通桌面回合的回复检查与摘要 provider 接入现有项目连接池。只有协议、密钥、地址、headers、超时和重试设置相同时才复用；模型和输出参数仍由各自 provider 保持。未借用的候选客户端立即关闭，借出的连接由项目池管理。 |
| P1-5 异常隔离补充 | 注册表本来已将多数工具异常转换成 `execution_error`。补充处理注册表调用意外抛错和返回非 `Result` 的情况，作为该调用的 `internal_error`。取消、权限、执行日志和结果持久化故障仍向上暴露，避免把保存失败伪装成工具失败；结果不确定的写操作继续受恢复规则保护。 |
| P1-6 非负统计 | 分配时将负权重和负总量归零，剩余历史量只补非负值；正常分类仍与总估算严格相加一致。 |
| P1-7 兼容端点消息角色 | openai-compat 每轮运行时上下文（环境快照、模式提醒）从末尾 system 改作末尾 user 轮，规避严格端点拒绝「非首条 system」。它之前的整段历史逐轮不变，隐式前缀缓存继续命中；块内仍带「不是用户原文」包装，边界不混入真实用户材料。Responses / Anthropic 序列化各自不变。本轮只做受控回归，不据离线模拟承诺真实严格端点行为，留待上游验证。 |
| P1-8 缓存断点 | 把随工具集变化的四个模块（外部 MCP、工具用法、编辑、检索）从 `stable` 稳定前缀整体移到缓存断点之后的动态尾部（`environment`）。稳定前缀不再因切 plan 或收尾轮而改变，作废整段 `tools → system → 历史` 缓存的问题消除；工具边界仍跟着过滤后的本轮请求走。自定义 opaque 系统提示保持原样、不额外拼入工具说明，避免撑大动态尾部误中预算门。 |
| P2-4 断导入环 | 零依赖的 `ToolPhase` / `Phase` 下沉到 `agent/events.py`，`task/manager` 不再加载整个 `agent` 包（`Agent` 改为 `TYPE_CHECKING` 注解，模块已开 future annotations）。跨 worker/UI 边界的 `EventScope` / `UiEvent` / `PreviewRequested` 下沉到中立的 `codepulse/events.py`，`desktop_events` 再导出保持历史 import 不变，`tool/preview` 从 `..events` 取 `PreviewRequested`，不再反向依赖 `desktop_` 前缀模块。 |
| 回归发现的清理竞态 | MCP stdio 子进程在等待超时与 `kill()` 之间自行退出时，忽略 `ProcessLookupError` 后继续等待和排空管道，防止取消流程被清理异常覆盖。 |

### 为什么没有把 MAX_CONTENT 降到 96K

原代码还把它用作文件读取的**字节**上限。直接降到 96,000 会让中文文件在约 32,000 字处遇到原始读取上限，低于 48,000 字符展示预算，再次造成中英文差异。通用工具截断发生在内容已经生成以后，降低它也不会省掉生成整串的成本，反而会在归档前丢弃原文。本次先解耦字节读取与字符展示，保留完整证据的现有边界。

## 本轮未实施

| 项目 | 评估与原因 |
| --- | --- |
| P2 桌面模块、TurnDeps、后端职责迁移 | 经用户确认列为后续独立重构。`desktop_glass.py` 有 1,100+ 符号与大量共享模块常量、4,831 行 Qt 宿主；`TurnHost` 的 47 处 `getattr` 默认和 `_run_turn` 的 registry/permission/provider 迁移都牵动并发会话与界面宿主，不能按“纯搬家、零行为变化”处理，需逐子项分开上线、逐项回归。 |
| P2 `_run` 大循环拆分 | 后续独立重构。`_run` 是约 650 行、携带大量局部状态的异步生成器；拆成 `_prepare_request` / `_stream_turn` / `_run_tools` / `_finish_turn` 不是纯搬家，需要重新设计跨方法状态传递，不应在证据预算修复里顺带改变事件、恢复和取消边界。 |

自动压缩阈值、停滞阈值、最大迭代数和 read 默认行数保持现有设置。

## 验证

- 真实 UTF-8 中文文件读取，以及 48K / 60K 中文工具结果保持完整。
- 200K 结果首尾预览、完整原文归档、160 行约束、六路读取合计预算。
- 归档分页重读，包括已经完整读过的小归档，不产生二次归档或自引用。
- 真实子进程中文和四字节 emoji 输出，两流各 30K 字符；31K 时才展示截断。
- 同一请求只估算一次，压缩后重新估算；空请求与已有 usage anchor 的分类加总。
- 第 1 / 5 / 9 轮提醒，其他轮的 Hook 提醒不延后。
- 单工具异常与非法返回值不破坏兄弟调用；取消、执行日志和保存故障不被吞掉。
- 连续两轮三种模型角色的连接复用，配置隔离，正常/失败收尾，失败借用及项目关闭释放。
- MCP 子进程恰在 kill 边界退出后的管道清理。
- P1-7：openai-compat 运行时上下文改作末尾 user，末尾之前的历史前缀逐字节一致；含工具结果之后的收尾轮；Responses / Anthropic 各自序列化不变。
- P1-8：工具用法、外部 MCP、编辑、检索从 stable 移到 environment；无工具、file-only、网络/MCP、browser 各投影与注册表一致；自定义 opaque 系统不拼入工具说明；收尾轮与常规轮 stable 恒定。
- P2-4：`ToolPhase` / `Phase` / `EventScope` / `UiEvent` / `PreviewRequested` 叶子化后，`from codepulse.agent import ToolPhase`、`from codepulse.desktop_events import …` 与预览投递、会话控制回归不变。

综合回归：方案列出的 24 个测试文件重跑 **361 passed, 3 skipped**（与之前同一集合的 364 总数一致，本轮 3 项按环境条件跳过，无失败）。覆盖方案列出的 6 个回归文件，以及 Agent、权限、审批、预算、计划、提示词投影、桌面回合、连接池、MCP、真实命令和文件读取等相关测试；P1-7 / P1-8 另跑 `test_prompt_projection.py`、`test_prompt_pipeline.py`、`test_general_agent.py`、`test_inference_runtime.py`，P2-4 另跑 `test_session_controller.py`、`test_desktop_preview.py`。

```powershell
$env:QT_QPA_PLATFORM='offscreen'
.venv/Scripts/python.exe -m pytest tests/test_compaction_strategy.py tests/test_context_management.py tests/test_request_projection_efficiency.py tests/test_compact.py tests/test_compact_responsiveness.py tests/test_inference_efficiency.py tests/test_request_preparation_reuse.py tests/test_general_agent.py tests/test_inference_runtime.py tests/test_connection_pool.py tests/test_turn_metrics.py tests/test_command_execution.py tests/test_agent.py tests/test_agent_permission.py tests/test_approval_states.py tests/test_turn_budget.py tests/test_native_plan.py tests/test_execution_efficiency.py tests/test_desktop_runtime.py tests/test_desktop_mcp.py tests/test_frontend_workflow.py tests/test_tool.py tests/test_file_read_preview.py tests/test_mcp.py -q
```

静态检查：本次涉及的代码与测试通过 Ruff；全量 mypy 仍报告 232 项错误、涉及 40 个文件（共检查 64 个源文件），未作为通过项，也未扩展为全仓类型整改。

已知既有缺口（与本批 P1-7 / P1-8 / P2-4 无关，**已于 2026-11-06 复核关闭**）：早前未提交的 native-plan 整改新增 `update_plan` 工具后，`test_subagent.py::test_launch_fork_shares_the_subagent_base` 及两个 `test_worktree.py` 隔离用例曾按旧工具集断言（fork 只期望 `read`、worktree 因 `update_plan` 写入被判脏而保留）。这些文件未在本次 24 文件回归集合内，属上一批 native-plan 集成未同步的测试。复核结果：`test_subagent.py` 38 条、`test_worktree.py` 46 条全绿，测试已随 native-plan 收尾同步，本条不再成立。

验证使用离线 provider、模拟连接及真实本机子进程，没有发起付费模型调用。方案给出的输入 token、TLS 握手与耗时改善数字尚无真实上游对比，不能作为实测结果；实际缓存命中率与端到端任务效果仍需在真实会话中观察。
