# CodePulse 终端界面与核心功能的接口边界

> 本文保留早期接口分析和设计背景。桌面与终端现已接入共用的 `SessionController`，
> 当前实现、存储迁移和事件隔离说明见 [会话与项目运行时](session-architecture.md)。

本文按当前代码梳理 CodePulse 的运行边界，供以后增加桌面界面时使用。文中的“现有接口”可以直接在代码中找到；“建议接口”是下一阶段可实施的设计，当前尚未实现。

## 一次普通请求怎样运行

```mermaid
flowchart LR
    Input[Textual InputArea] --> Submit[CodePulseApp._submit]
    Submit -->|普通消息| History[Conversation.add_user]
    Submit -->|斜杠命令| Commands[dispatch_slash / CommandUI]
    History --> Consumer[tui.stream.consume_stream]
    Consumer --> Agent[Agent.run]
    Agent --> Provider[Provider.stream]
    Agent --> Permission[PermissionEngine / PermissionPrompt]
    Permission -->|允许后| Registry[Registry.execute]
    Agent -->|Event 流| Consumer
    Consumer --> View[Transcript / status bar]
    History --> Writer[sessions.Writer]
    Agent --> Writer
```

1. [`InputArea.Submitted`](../src/codepulse/tui/app.py) 到达 [`CodePulseApp._submit`](../src/codepulse/tui/app.py)。界面先检查忙碌状态、派发 `UserPromptSubmit` Hook，并区分普通输入和 `/` 命令。
2. 普通输入走 `_send_user_message`：创建检查点、`Conversation.add_user`、显示用户消息，再启动 `consume_stream` 后台任务。`Conversation.on_append` 同时把消息写进 `sessions.Writer`。
3. [`consume_stream`](../src/codepulse/tui/stream.py) 组装系统提示并创建 `Agent`。[`Agent.run`](../src/codepulse/agent/__init__.py) 每轮准备 `Request`，调用模型、执行工具，并产生与 Textual 无关的 `Event`。
4. `consume_stream` 将 `Event` 的文本、工具状态、用量、压缩信息、错误和结束状态映射到 `Transcript` 与状态栏。Agent 负责保存 assistant 和工具结果；界面不应再写一份回复历史。
5. 本轮结束时，界面停止计时、清理临时显示状态、刷新状态栏并 flush 会话文件。取消和关闭需要先结束运行中的任务，再关闭 Hook、MCP、记忆、团队和会话资源。

斜杠命令另走 [`dispatch_slash`](../src/codepulse/tui/commands.py)。[`command/`](../src/codepulse/command/command.py) 已用 `Command`、`Registry` 和 `UI` Protocol 将命令规则与 Textual 实现分开；[`CommandUI`](../src/codepulse/tui/commands.py) 是当前的适配器。`/do` 一类命令会回到普通消息发送路径；本地查询命令只更新界面。

## 已有、可复用的核心接口

| 边界 | 当前入口 | 输入 → 输出 | 桌面界面能否直接复用 |
| --- | --- | --- | --- |
| 模型协议 | [`Provider.stream(Request)`](../src/codepulse/llm/__init__.py) | 历史、工具、系统提示 → `StreamEvent` | 可以；三个 Provider 不依赖 Textual |
| Agent 循环 | [`Agent.run(conversation, mode)`](../src/codepulse/agent/__init__.py) | 会话和模式 → 异步 `Event` 流 | 可以；需提供权限询问回调和运行依赖 |
| 对话状态 | [`Conversation`](../src/codepulse/conversation.py) | 追加消息、读取历史、估算用量、替换历史 | 可以；同一会话只由一个控制器协调写入 |
| 工具系统 | [`Registry`](../src/codepulse/tool/__init__.py) | 工具定义、启停、执行 → `Result` | 可以；工具仍经 Agent 的权限路径调用 |
| 权限 | [`PermissionEngine.check`](../src/codepulse/permission/engine.py)、`PermissionPrompt` | 工具请求 → allow / deny / ask；ask 再获取人工决定 | 判定可复用；确认框由新界面实现 |
| 会话存储 | [`sessions.Writer`](../src/codepulse/sessions.py)、`load_session` | `Message` ↔ JSONL | 可以；当前创建、恢复与关闭流程仍在 App 中 |
| 上下文 | [`ContextManager`](../src/codepulse/compact/manager.py) | 历史和工具定义 → 本次请求副本或压缩后历史 | 已由 Agent 接入，可复用 |
| 外部工具 | [`MCPManager`](../src/codepulse/mcp/manager.py) | Server 配置 → 已发现的工具；关闭连接 | 可复用；启动与关闭时机仍由 App 管理 |
| 命令元数据 | [`command.Registry`](../src/codepulse/command/registry.py)、[`UI` Protocol](../src/codepulse/command/ui.py) | 命令名、参数、执行类别 → handler | 规则可复用；新界面需要自己的 UI 适配器 |

`Agent.Event` 已包含 `text`、`tool`、`commit`、`done`、`err`、`iteration`、token/cache 用量、`compact` 和 `notice`。这就是界面显示 AI 工作进度的现成数据通道。`Provider.StreamEvent` 是模型协议内部事件；新界面一般消费 Agent 的事件，不需要自己解析模型 SDK。

## 目前仍与终端界面绑定的职责

[`CodePulseApp`](../src/codepulse/tui/app.py) 不只是视图，它也是运行时的组合根。构造函数和 `on_mount` 创建或连接工具、权限、MCP、记忆、Hook、子 Agent、任务、团队和 Worktree；`_submit` 与 `_send_user_message` 决定什么时候修改对话历史；`_resume_session`、`_reset_session_state` 和 `_close_and_exit` 管理资源生命周期。这些工作若在桌面窗口里再写一次，容易出现终端版与桌面版行为分叉。

[`consume_stream(app)`](../src/codepulse/tui/stream.py) 通过整个 `app` 对象读取依赖并调用界面方法，例如 `append_reply`、`show_tool`、`finish_with_success`。因此它虽然是独立文件，却不是无界面控制器。`permission_prompt` 也直接创建 `InlinePermission` 并操作 Textual 焦点；新界面只能复用 `PermissionRequest` 与 Agent 的回调位置，不能复用该确认条。

会话持久化同样跨两层：`Conversation` 负责发出 `on_append` / `on_replace` 回调，`CodePulseApp` 负责创建 `Writer`、恢复、清空与关闭。终端显示状态（输入草稿、动画帧、当前工具行、滚动位置）属于界面；会话 ID、历史、当前模型、权限模式、累计用量和后台资源生命周期应由一个可复用的会话控制器协调。

`CommandUI` 已经证明“核心命令 + 界面适配器”可行，但其 `extension(name, arguments)` 仍是字符串分派，且接口包含较多 Textual 应用状态。新增桌面界面时可以先实现同一 `UI` Protocol；长期可把会话操作从该协议中收窄为明确方法。

## 建议的下一层接口（尚未实现）

下一步适合抽出一个应用层 `SessionController`，放在 `src/codepulse/` 下、`tui/` 外。它持有 `Conversation`、Provider、Registry、PermissionEngine、`SessionRuntime`、Writer 与可选的 MCP/记忆/Hook 资源。终端和桌面界面只保留各自的输入控件、显示组件、窗口状态和确认交互。

```python
# 设计草案，不是当前仓库已经提供的 API。
class SessionController:
    async def start(self) -> None: ...
    async def submit(self, text: str) -> AsyncIterator[Event]: ...
    async def cancel(self) -> None: ...
    async def close(self) -> None: ...
    def snapshot(self) -> SessionSnapshot: ...
    def list_sessions(self) -> list[SessionMeta]: ...
    def resume(self, session_id: str) -> SessionSnapshot: ...

    # 权限询问由调用方注入：终端显示 InlinePermission，桌面版显示对话框。
    permission_prompt: PermissionPrompt
```

实际实现时，`submit` 需先执行当前 `_submit` 中的 Hook、忙碌检查、历史追加和检查点逻辑，再把 `Agent.Event` 原样传给界面。控制器负责终态与会话保存；界面负责把事件画成文字、工具行或状态栏。不要让新界面直接同时调用 `Conversation.add_user` 和 `Agent.run`，否则两个界面很容易在历史、持久化和取消语义上出现差异。

`SessionSnapshot` 只需暴露界面真正需要的只读状态，例如会话 ID、模型、权限模式、忙碌标记和用量。工具调用细节继续通过事件流传递。权限确认保持异步回调；多个并发只读工具可能同时请求确认，控制器或适配器需要串行展示，避免焦点和答复错配。

## 建议的拆分顺序与验收点

1. **先抽运行时创建和关闭。** 把 `cli.main` 与 `CodePulseApp.__init__/on_mount` 中与 Textual 无关的依赖组装移入工厂或控制器。终端版仍通过原入口启动；用假 Provider 验证初始化、MCP 注册、会话关闭和取消时的清理顺序。
2. **再抽普通消息提交。** 将 Hook、检查点、`Conversation.add_user`、Agent 构造、权限回调和事件转发放进控制器。终端 `consume_stream` 退化为事件渲染器。验证一条 user 只入历史一次、一条 assistant 只保存一次、工具调用与结果始终成对。
3. **最后抽会话和命令操作。** 将恢复、清空、手动压缩、模型/模式切换等操作收敛到控制器；保留 `CommandUI` 作为终端适配器。测试新会话 ID、JSONL 恢复、压缩后继续对话、忙碌时拒绝重复提交和关闭时释放后台资源。

完成第二步后，桌面界面便可以使用同一 `SessionController` 提交消息、渲染 `Event`，并用自己的对话框回答权限请求。此时无需重写模型适配器、Agent Loop、工具或会话格式。
