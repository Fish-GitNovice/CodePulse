# CodePulse 桌面端事件接口层梳理

> 下文的元组协议表保留为旧嵌入接口的对照。当前客户端使用 `desktop_events` 的
> 具名事件及固定归属，消费者位于 `desktop_conversations`，主窗口 `_drain` 为转发入口。
> 最新职责划分与过滤规则见 [会话与项目运行时](session-architecture.md)。

本文梳理 **"Agent 事件 → 桌面界面输出"** 这条接口链路的现状：模块职责、线程与队列协议、事件到组件的映射、回合生命周期，以及现存问题（P1/P2/P3）。

范围仅限桌面端（PySide6）界面输出路径；模型协议、Agent 循环、工具与权限判定属于核心层，见 [`ui-core-boundary.md`](./ui-core-boundary.md)。

失败回合的内容保留规则：模型请求因余额、网络或服务错误中断时，已经收到的正文、已完成的工具结果与执行记录继续保留。Agent 将未完成正文写入历史，并以本地 `turn_status` / `turn_error` 元数据记录失败；这些元数据不发送给模型。桌面端用独立的 `TurnFailureCard` 展示提示，原始错误默认折叠，过程区提供查看入口；保存并重新打开会话后保留相同语义。格式契约尚未校验通过、且未对用户展示的正文不作为有效答案保存。

---

## 1. 分层

```mermaid
flowchart TB
    subgraph Worker["工作线程（codepulse-worker，共享事件循环）"]
        RT["TurnRunner._run_turn / _run_compact"]
        AG["Agent.run"]
        RT --> AG
        AG -->|"async for event"| Q["self.messages.put((kind, ...))"]
    end
    Q -->|queue.Queue| DR
    subgraph GUI["GUI 线程（Qt 事件循环）"]
        DR["SilverDesktopApp._drain（QTimer 40ms）"]
        TR["ChatTranscript"]
        MSG["ChatMessage"]
        ACT["ActivityPanel"]
        DR --> TR --> MSG --> ACT
    end
    ACT --> OUT["界面输出：正文 / 思考过程 / 工具记录 / 变更卡"]
```

两条线程边界靠一个 `queue.Queue` 解耦：工作线程只负责 **把事件包成元组入队**，GUI 线程负责 **出队并渲染**。工作线程从不触碰任何 widget。

---

## 2. 模块职责

| 模块 | 角色 | 关键符号 |
| --- | --- | --- |
| `desktop_loop.py` | **事件生产者**（运行时组合根，与 GUI 无关） | `TurnRunner._run_turn`、`_run_compact`、`_submit_worker`、`worker_loop`、`_ask_permission`、`_agent_system_prompt` |
| `desktop_runtime.py` | Provider 包装：首事件/空闲超时、附件注入、关闭 | `DesktopProvider`（`MODEL_FIRST_EVENT_TIMEOUT=300s` / `MODEL_IDLE_TIMEOUT=120s`） |
| `desktop_glass.py` | **事件消费者**（窗口与渲染编排） | `SilverDesktopApp._drain`、`_render_conversation`、`_start_message`、`_append`、`_show_turn_changes`、`_notice`、`_set_status`、`apply_theme` |
| `desktop_chat.py` | **组件层**（纯渲染，无业务） | `ChatTranscript`、`ChatMessage`、`ActivityPanel`、`ToolRecord`、`TurnSummaryCard`、`MessageSurface`、`MessageAction` |
| `desktop_commands.py` | 斜杠命令适配器（复用 `command` 框架） | `new_desktop_registry`、`DesktopCommandUI`、`run_command` |
| `desktop_panels.py` | 侧栏 / 设置 / 上下文环 / 弹层 | `SettingsDialog`、`load_window_preferences` |
| `desktop_mcp.py` | 外部工具服务连接与信任边界 | `DesktopMCP.connect` |
| `desktop_theme.py` | 调色板：浅色 / 深色 / 跟随系统 | `color`、`css`、`accent`、`set_theme`、`style_widget`、`refresh_widgets` |
| `desktop_typography.py` | 文本色与字体（主题切换时被改写） | `INK` / `MUTED` / `ERROR`、`set_dark`、`text_font` |
| `worktree_adapter.py` | Worktree 访问器（桌面与 TUI 共用） | `WorktreeAdapter`、`open_manager` |

关键事实：`SilverDesktopApp` 以 **mixin** 形式继承 `desktop_loop.TurnRunner`（`class SilverDesktopApp(TurnRunner, QWidget)`），生产端整套逻辑住在 `desktop_loop.py` 里、不依赖任何 Qt 类型，所以可以直接被测试驱动。历史上那套 `desktop.py` + `_run_turn = ExistingAgentLoop._run_turn` 的复用方式已经删除。

---

## 3. 队列协议（`self.messages`）

元组首元素 `kind` 决定处理分支，`_drain` 是唯一出口。全部取值：

| kind | 载荷 | 界面动作 |
| --- | --- | --- |
| `event` | `Event` | 事件总开关，见 §4 |
| `status` | `str` | `_turn_stage`（阶段文案，进 activity 的 phase_label） |
| `permission` | `request, future, loop` | 弹 `GlassDialog`，`future.set_result(答复)` |
| `prompt_gate` | `decision` | 会话级 Hook 的判定结果（`None` = 放行） |
| `finished` | — | 收尾：折叠过程、变更卡、解禁输入、状态归位、冲刷队员消息 |
| `error` | `str` | 正文追加错误块，记 `_last_error` |
| `cancelled` | — | 记 `_stopped`，正文追加"已停止" |
| `command` | `text, is_error` | `_command_output`（literal 消息） |
| `command_send` | `—, text` | 走 `_submit` 提交一条用户消息 |
| `command_mode` | `mode` | `_apply_permission_mode` |
| `command_clear` | — | 新会话 |
| `command_quit` | — | 关窗 |
| `command_resume` | `session_id` | 恢复会话 |
| `command_extension` | `name, args` | 弹面板（settings / mcp / rewind / teams） |
| `command_usage` | `in, out` | 累计用量并刷新 |
| `command_lock` | `bool` | 输入锁定（Skill 执行中） |
| `command_assistant` | `text` | 落库 + 追加一条 assistant 消息 |
| `command_compact` | — | `_start_compact` |
| `task_notice` | `id, name` | 后台任务完成提示 |
| `team_message` | `text` | 队员来信：忙则攒着，`finished` 时唤醒 Lead 再开一轮 |

> 该协议是 **位置元组 + 字符串 kind**，没有 schema；新增分支要同时改生产端与 `_drain`，是这块最主要的可维护性成本（见 §7 P2-1）。

---

## 4. `Event` → 界面映射

`Event`（`agent/__init__.py`）是界面唯一的进度数据通道，字段与消费点：

| 字段 | 消费点 | 界面输出 |
| --- | --- | --- |
| `thinking` | `transcript.reasoning()` | 当前推理展开显示，结束后就地收成「深度思考」一行 |
| `text` | `_append()` | 回复正文（最终位置，边流边渲染） |
| `tool` | `transcript.tool_event()` | `ActivityPanel` 内的一条工具记录 |
| `reset_text` | `reset_body()` + `reset_reasoning()` | 流式重试：清掉重放前已渲染的正文与思考 |
| `notice` | `_append(..., "meta")` | 灰色提示（压缩、结果落盘等） |
| `err` | `_append(..., "error")` | 红色错误块 + 记 `_last_error` |
| `compact` | `_show_compact()` | 压缩前/后提示 |
| `iteration` | `_turn_stage` | 阶段文案 |
| `input/output_tokens`、`cache_read/write` | `_refresh_usage()` | 上下文环与状态栏用量 |
| `stop_reason == "cancelled"` | `_stopped` | 收尾按"已停止"呈现 |

`commit` / `done` 分支由 TUI 使用；桌面端以 `("finished",)` 元组作为收尾信号，不单独消费这两个字段。

---

## 5. 一次提问的完整生命周期

1. **提交**：`send()` → `_set_chat_mode(True)` → `conversation.add_user` → `_start_message("user")` + `_start_message("assistant")` → `transcript.start_activity(t0)` → 起 `_turn_thread`。
2. **运行**（工作线程 `_run_turn`）：建 registry → 连 MCP → 建 `DesktopProvider` / `Agent` → `async for event in agent.run(...)`：每个事件 `put(("event", event))`；期间 `put(("status", ...))` 刷新阶段。权限询问经 `_ask_permission` 把 `future` 入队，工作线程 `await` 该 future。
3. **消费**（GUI 线程 `_drain`，40ms/次）：按 kind 分派；`event` 分支把各字段画到正文、思考区、工具记录；末尾若 `busy` 则把 `_turn_stage` 写进 `activity.set_phase()`。
4. **收尾**：工作线程 finally `put(("finished",))` → `_drain` 里 `activity.finish()` 折叠 `process_content` + 显示 `用时 X ›` → `_show_turn_changes()` 追加变更汇总卡 → 解禁输入、刷新用量与侧栏。

---

## 6. 组件层（`desktop_chat.py`）

```
ChatTranscript (QScrollArea)
└── ChatMessage (一次发言)
    ├── body            正文（Markdown 微样式）
    ├── ActivityPanel   过程区
    │   ├── ActivityThought × N           思考块（当前展开、结束收起，按顺序保留）
    │   ├── commentary                    模型叙述（工具调用前的正文迁入此处）
    │   ├── phase_label                   当前阶段
    │   └── ToolRecord × N                工具记录（可展开详情 + ±行数）
    └── TurnSummaryCard  回合后变更卡（撤销 / 查看变更）
```

- **过程区折叠语义**：`finish()` 里 `process_content.hide()` + `summary_toggle` 显示 `用时 X ›`；`_toggle_history()` 由用户手动展开回看。
- **思考块的位置与生命周期**：每个 thinking 块各占一个 `ActivityThought`，插进 `tools` 布局的当前位置，与工具行、封存叙述按发生顺序交错。当前推理自动展开（`LIVE_HEIGHT=240` 限高、块内滚动、跟随底部）；收到块结束、开始下一块、进入工具或正文，以及本轮结束/失败/中断时，已结束的推理自动收起为「深度思考」。全文保留，用户仍可点击展开；重复结束事件不会覆盖用户重新展开的选择。历史恢复默认折叠，正在推理时手动收起也不会被后续增量反复打开。
- **正文迁移**：`transcript.tool_event()` 在工具请求/启动时，把已渲染的正文迁进 `commentary` 并清空 body，让过程与最终答案分离（对应图一 vs 图二）。
- **变更卡**：`_show_turn_changes` → `_turn_change_rows(activity)`（来自 `activity.edited_files()` + checkpoint 快照）→ `TurnSummaryCard`；撤销走 `_undo_turn_changes`，diff 走 `_show_turn_diff`。

---

## 7. 问题与风险

### P1
- ~~流式重试未清思考~~ **已修复**：`reset_text` 分支现在同时调用 `activity.reset_reasoning()`，否则重试后思考会显示两份。

### P2
1. **队列协议无 schema**：`kind` + 位置元组，生产端与 `_drain` 强耦合，漏改一处即静默丢事件。建议改成带类型的事件对象（或 `dataclass` 包装 + 联合类型），`_drain` 用 `match`/`isinstance` 分派。
2. **单次 `_drain` 同步渲染**：一帧内事件多（长思考、超长工具输出）时会阻塞 GUI。工具输出已做 30000 字符截断与高度封顶，但思考流此前是 **每帧全量 `setPlainText`（O(n²)）**，长思考会明显卡顿；现已改为 **增量 `insertText`**，成本降到 O(delta)。
3. ~~**会话切换整体重建**~~ **已修复**：`_render_conversation` 此前会 `transcript.clear()` 再逐条重放整段历史，开销随上下文体量线性增长；`SessionController.bind()` 还会顺带解析 `file-history/checkpoints.json`（每个检查点都存一份完整对话，最多 100 份），`list_sessions` 每次刷新又完整加载一遍每个会话。现在改为四层：首屏只渲染最近 48 条 / 60000 字符（更早的按同一预算分页，顶部「加载更早消息」按钮），单条超长正文、思考、工具参数与工具输出先给预览 + 展开按钮，检查点推迟到第一次真正需要时才解析，列表页只流式扫描元数据并按文件指纹缓存；判定是否要把整份读取移到工作线程时，改看两项实测成本——档案解析量（约 6–14 ms/MiB，阈值 4 MiB）与首屏落屏工作量（与分页同口径，阈值即一页 60000 字符），任一超标才起线程，迟到的结果由代次 + 状态快照判旧丢弃。分页预算与「落屏成本」估算收敛到 `history_window.py`，桌面端与终端端 `tui/app.py::_resume_session` 共用同一套常量与 `history_window_start`，不会一端分页另一端全量重放。侧栏点击、`/resume` 和「恢复项目上次会话」三条入口共用 `_request_session_open`。重放与实时路径仍共用 `add_commentary` / `add_reasoning` / `tool_event`（新增的 `preview_limit` 默认不限长，实时路径行为不变）。回归见 `tests/test_session_switch_performance.py` 与 `tests/test_tui_session_switch_performance.py`。

### P3
1. `_notice` / `_command_output` 每条提示都新建一个 `literal=True` 的 assistant 消息，提示密集时会堆积大量 widget。
2. ~~`DesktopCommandUI.extension(name, arguments)` 仍是字符串分派；`/teams`、`/worktree` 在桌面端为占位提示（`_UNSUPPORTED`）。~~ **已修复**：`_UNSUPPORTED` 已删除，`/mcp` 支持 `accepts_arguments`（add / remove / list），`/teams` 打开非模态团队窗口，`/worktree` 走 `WorktreeAdapter` 全生命周期。字符串分派本身保留——命令表面已经收敛，改成注册表收益不足以抵消改动面。
3. `_show_compact` 文案、`_turn_stage` 文案散落在 `_drain` 各分支，缺少集中定义。
4. **主题化只覆盖了"绘制代码"与"控件样式表"两条路径**：`desktop_theme.color()` / `css()` 在浅色档是恒等映射（保证既有外观零变化），深色档靠 `_EXPLICIT` 覆盖表 + 规则回退。新增颜色必须走这两个入口，直接写字面量的 `QColor(...)` 或 `setStyleSheet("...")` 不会跟随主题。

---

## 8. 关键符号索引

| 关注点 | 位置 |
| --- | --- |
| 事件生产 | `desktop_loop.py` `TurnRunner._run_turn` / `_run_compact` |
| 事件消费总入口 | `desktop_glass.py` `SilverDesktopApp._drain` |
| 历史重放 | `desktop_glass.py` `_render_conversation` |
| 过程区与折叠 | `desktop_chat.py` `ActivityPanel.finish` / `_toggle_history` |
| 工具记录 | `desktop_chat.py` `ToolRecord.update_event` |
| 变更卡 | `desktop_chat.py` `TurnSummaryCard` + `desktop_glass.py` `_show_turn_changes` |
| Provider 超时/关闭 | `desktop_runtime.py` `DesktopProvider` |
| 权限询问闭环 | `desktop_loop.py` `_ask_permission` + `desktop_glass.py` `_show_permission` |
| 主题切换 | `desktop_theme.py` `set_theme` / `refresh_widgets` + `desktop_glass.py` `apply_theme` |
| MCP 增删 | `desktop_glass.py` `_mcp_command` / `_verify_mcp_connection` |
| 团队窗口 | `desktop_glass.py` `_show_teams` + `desktop_loop.py` `TeamRuntime` 装配 |
| Worktree | `worktree_adapter.py` `WorktreeAdapter` + `desktop_glass.py` `_setup_worktree` |
- **只读失败折成计数**：`ToolRecord._aggregated` 的行默认 `setVisible(False)`，由 `ActivityPanel._refresh_aggregate_row()` 在 `_process_layout` 索引 1 处挂一行 `ActivityDisclosure`（「另有 N 项未成功 ›」），点开走 `set_revealed(True)` 露出原记录；被同参重试救回来的（`_recovered_failure`）不计入。验收记录旁注（`add_notice`）从 `insertWidget(0)` 改到过程区末尾——它是结尾那句事实，不是标题。
