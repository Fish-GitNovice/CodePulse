# 流式输出全景图（终端 + 桌面）

> 目的：把「模型一字一字吐出来 → 用户屏幕上看到字」这条链路上的每一个环节列全，
> 包括文件、类、关键参数与节拍。排查「流式观感差」时按本文自上而下逐层定位。
> 实时链路的验收测试与断言见文末索引；设计决策见
> [codex-stream-rendering.md](codex-stream-rendering.md) 与 [terminal-streaming.md](terminal-streaming.md)。

## 0. 一分钟总览

项目里有**两条独立的渲染管线**，共享最前面的「模型协议层 + Agent 循环 + 会话/落盘」，
从 Agent 事件之后再分岔：终端 TUI 走 Rich/Textual，桌面走 PySide6/Qt。

```text
[网络]                    Anthropic SSE / OpenAI SSE（协议层 llm/*）
   │
   ├─ agent.Agent.run()   ReAct 循环：text/thinking/tool/iteration/usage/notice/compact 事件
   │     └─ session.controller.run()   产流 + 落盘（两端共用）
   │           ├─ 终端 TUI：tui/stream.py → tui/typewriter.py → Rich Markdown
   │           └─ 桌面：desktop_loop.TurnRunner（worker 线程 + 共享事件循环）
   │                     └─ queue.Queue(ModelEvent)
   │                          │  ← 40ms 定时泵（desktop_glass._drain_timer）
   │                     desktop_conversations._drain（GUI 线程）
   │                          └─ desktop_stream.StreamRenderer
   │                                ├─ StreamAdapter        原生语义 → 规范事件
   │                                ├─ stream_contract.reduce  纯函数 State/Block
   │                                ├─ render/batcher.FrameBatcher  10ms 窗口 → ≤60Hz 帧
   │                                ├─ render/typewriter.advance   打字机追赶
   │                                ├─ stream_markdown        稳定边界 / 围栏 / UTF-8
   │                                └─ MarkdownStream         冻结稳定区 + 纯文本尾
   │                                      └─ QTextDocument（ChatTextBrowser 富文本）
   │
   └─ 备用传输（未设为默认后端）：transport/codex_client.py（Codex app-server stdio）
         └─ stream/adapt.adapt → 同一 StreamRenderer（transcript.bind_codex）
```

## 1. 分层清单

### 1.1 协议层 `src/codepulse/llm/`

| 文件 | 职责 |
| --- | --- |
| `llm/__init__.py` | 协议无关事件族：`TextDelta` / `ThinkingDelta` / `ThinkingComplete` / `ToolCallStart` / `ToolCallDelta` / `ToolCallComplete` / `StreamEnd`；`Request` / `System`；`Provider` 协议；`stream_request` 兼容入口；`new_provider` 工厂 |
| `llm/anthropic_provider.py` | Messages API 流式状态机：两层分发（事件类型 × block 类型）、thinking 双通道（边 yield 边累积签名）、tool_use JSON 分片累积、错误分类（限流 / 上游 / 网络 / 超长） |
| `llm/openai_compat_provider.py` | Chat Completions 流（中转站通用） |
| `llm/openai_provider.py` | Responses 协议流（含 reasoning items） |
| `llm/tools.py` | `complete_tool_call`：工具参数 JSON 合流与解析 |
| `llm/errors.py` | 业务异常族；Agent 的重试判断依赖它（`RateLimitError` / `NetworkError` / `UpstreamError` / `PromptTooLongError`） |
| `llm/serialization.py` `llm/validator.py` | 消息构造、上下文窗口推断 |

**观察点**：这里决定 delta 的粒度。不同协议/中转站的切块大小差异极大（1 字符 ~ 整段），
下游所有节流参数都建立在这个前提上。

### 1.2 Agent 循环 `src/codepulse/agent/__init__.py`

- `Agent.run()`：有界 ReAct 循环。每个可观察状态变成一个 `Event`
  （`text` / `thinking` / `tool` / `iteration` / `done` / `usage` / `notice` / `compact` /
  `reset_text` / `err`），由 `async for` 交给界面。
- `Agent._stream_once()`：provider 事件 → `Event`；收尾校验 `stop_reason` 是否与工具调用一致。
- **重试预算**：`STREAM_MAX_RETRIES = 5`，退避 `2^n` 秒、上限 `STREAM_RETRY_MAX_DELAY = 30`。
  仅在「**尚未吐出任何事件**」时重试；一旦已显示半截文本就直接报错。重试前发 `notice(retry)`，
  提示「第 N/5 次」。5 次对齐成熟客户端的流式重试预算（Codex `stream_max_retries` 默认 5），
  退避 2/4/8/16/30 秒，整轮最多等 60 秒，期间用户可「停止等待」。
- 工具执行：`_execute()` 只读连续批次 `asyncio.gather` 并发、写/命令串行；审批请求串行化
  （`approval_lock`），避免同时弹多个授权框。
- `run()` 的 `for iteration in range(1, max_iterations + 2)`：多出的最后一轮是**不带工具的收尾轮**
  （`final_round`），保证最后一批工具结果被模型消费后落盘。
- 超长上下文：`compact/`（溢写落盘 + 九部分摘要）产生 `notice` / `compact` 事件，
  桌面端在 drain 里显示为提示行。

### 1.3 桌面宿主与线程边界

| 文件 | 职责 |
| --- | --- |
| `desktop_loop.py` `TurnRunner` | worker 线程 + 共享事件循环（`worker_loop()`）。`_run_turn()` 构造 provider / 权限 / MCP / Agent，然后 `async for event in controller.run(agent): messages.put(ModelEvent(event))`；`Finished` 收尾并保存会话 |
| `desktop_runtime.py` `DesktopProvider` | 包一层 provider：**首事件 300 秒 / 后续空闲 120 秒看门狗**（`MODEL_FIRST_EVENT_TIMEOUT = 300.0`、`MODEL_IDLE_TIMEOUT = 120.0`；首包覆盖建连、图片上传与排队，之后连续无事件即报错收尾）；OpenAI 系客户端默认改写为 `timeout=600, max_retries=0`（HTTP 只做兜底，重试统一交给 Agent 层，避免 SDK 静默重试让界面卡在"思考"）；附件上下文注入 |
| `desktop_events.py` | 跨线程事件的唯一通道。`EventQueue` / `EventScope`（project + session + generation + turn 四元组，过期事件直接丢）；消息类型：`ModelEvent` / `Stage` / `PermissionNeeded` / `Finished` / `Failure` / `Cancelled` / `CommandOutput` / `Usage` … |
| `session/controller.py` | 两端共用：`SessionController.run()` 产流（同时驱动落盘）、`prepare_turn()` 生成 `turn_id`、取消与保存 |
| `desktop_conversations.py` `_drain()` | GUI 线程的**事件泵**：每 40ms 把队列抽干（`while get_nowait`），按类型分发到 `w._append` / `transcript.reasoning` / `transcript.tool_event` / `stream.finish` 等；整段 drain 期间 `transcript._stream_batch = True`（抑制逐条 flush，交给帧合并） |

### 1.4 事件契约与归约（流式的"内核"）

| 文件 | 职责 |
| --- | --- |
| `stream/canonical.py` | **10 种规范事件**（唯一公开契约）：`text.delta` `thought.delta` `tool.start` `tool.update` `plan.set` `phase` `usage` `title` `error` `turn.end` |
| `stream_contract.py` | `Block` / `State` + 纯函数 `reduce()`：不可变、按**交付身份**去重（同一事件对象重放幂等；两份内容相同的独立 delta 如"哈"+"哈"都保留）；兼容旧五事件回放 |
| `stream/reduce.py` | 公开导出别名 |
| `stream/adapt.py` | 纯函数：Codex app-server 通知 → 规范事件（工具 kind / 状态 / 标题 / 输出快照去重 / plan / usage / title） |
| `desktop_stream.py` `StreamAdapter` | 把**原生** Agent 语义映射进同一契约：text/thinking 通道号（工具或提示出现即关闭通道，换新 blockId）、工具三阶段、notice（meta/error/command 三种 tag）、`UTF8Stream` 增量解码 |
| `transport/codex_client.py` | 备用传输：QProcess + JSONL JSON-RPC、请求超时、审批回答、EOF 冲刷（`resolve_codex` 支持 npm 安装的 codex） |

### 1.5 渲染引擎（桌面）

| 文件 | 职责 |
| --- | --- |
| `desktop_stream.py` `StreamRenderer` | 消费规范事件：`apply()` → `reduce()`；`FrameBatcher` 调度；打字机（仅生成中 `animate=True`）；**收尾 250ms settle**（`finish_timer`）；**600ms 合成 `model_requesting`**（`requesting` 定时器：只有 `preparing` 而迟迟无 delta 时补一档阶段）；错误/取消写标记行（`已中断 · 内容保留` / `错误 [code]：msg`）；每次 flush 结束后按 `pending()` 决定是否续帧 |
| `render/batcher.py` `FrameBatcher` | 10ms 合并窗口 → 再安排距上一帧 ≥ 1/60s 的帧回调；`animate=True` 进入打字机路径 |
| `render/typewriter.py` | `advance(shown, total) = shown + max(1, ceil(backlog / 8))`。追赶式、无固定每字延迟；backlog 越大步长越大 |
| `stream_markdown.py` | `UTF8Stream`（`codecs` 增量解码，EOF `final=True`）；`stable_cut`（冻结已完成的段落/列表/表格/围栏，保留有歧义的尾块）；`fence_tail`（尾段围栏的 language/body/closed）；`splitStable` |
| `desktop_stream.py` `MarkdownStream` | 冻结 + 增量：稳定区一次性导入富文本（`_rich`）；**未闭合尾段以纯文本增量追加**（不重复解析）；代码围栏用等宽字体原样显示、闭合时仅改色不移动几何；`done=True` 时整段导入 |
| `desktop_stream.py` `ReasoningMarkdown` | 思考流的小宿主：固定 13px、灰色、不做语法高亮 |

### 1.6 桌面控件与视觉组件

| 文件/类 | 职责 |
| --- | --- |
| `desktop_chat.py` `ChatTranscript` | 消息滚动区：贴底跟随（`follow_bottom`，用户上翻暂停）、边缘渐隐、批次恢复 `restore_batch`、`start_message` / `append_text` / `reasoning` / `tool_event` / `start_activity` / `activity` / `set_busy` |
| `desktop_chat.py` `ChatMessage` | 单条消息容器（正文 `body`、过程区 `activity`、footer、图片）。`append()` 把 assistant 文本导入 `stream`；`_render_text` → `_append_markdown` → `MarkdownStream.render`；`_style_markdown` / `_markdown_fragment` / `_highlight_code_blocks` / `_refresh_code_overlays`；`_defer_document_work()` 合并样式风暴（否则一次 append 触发几百次整文档重排） |
| `desktop_chat.py` `ChatTextBrowser` | 整列宽圆角代码卡与右上角复制图标的 paint；不绘制流式光标（按需求移除） |
| `desktop_chat.py` `ActivityPanel` | 过程区：思考块（`ThoughtBlock`）、工具记录（`ToolRecord`）、叙述 run、阶段条（`PhaseBar`）、耗时。`tool_event` → `_render_tool_event`；`begin_waiting` / `response_started` / `set_phase` / `waiting` / `finish`（**finish 会驱动 `stream.finish`，最终把 Markdown 定稿**） |
| `desktop_chat.py` `ToolRecord` | 工具卡：标题 / kind / 状态点 / 计时 / `+A -D` / 输出折叠 |
| `desktop_chat.py` `MessageSurface` `UserBubble` `TurnSummaryCard` | 用户消息容器（无底框，只留内边距）/ 变更汇总卡（diff、撤销） |
| `desktop_thinking.py` `ThinkingLabel` | 扫光等待指示：16ms 重绘、光带 1.8s 循环、淡出 0.18s；只画字，不碰文档 |
| `stream_widgets.py` `ThoughtBlock` / `PlanCard` / `PhaseBar` | 可折叠思考入口 / 计划卡 / 阶段+耗时条（2.2s 扫光，阶段文案见 `LABELS`） |

### 1.7 历史恢复（与实时共用管线）

- `desktop_session_loader.py`：后台线程读档（有界、可替换的 pending 请求）。
- `desktop_session_cache.py`：非活动会话页缓存（保留逻辑状态，回收重控件）。
- `desktop_conversations._iter_build_conversation()`：重建消息列表；助手正文走**同一个
  `StreamRenderer` 管线**（`assistant_row.append()`），只是 `live()` 为假 → 不做打字机动画、
  flush 即时。回合结束时 `activity.finish(elapsed_seconds=…)` 触发 `stream.finish()` 定稿 Markdown。
- 首屏默认最近 **48 条 / 每条正文预览 12 000 字符**（`history_window.py`：
  `INITIAL_HISTORY_RECORDS` / `HISTORY_PAGE_RECORDS` / `ASSISTANT_PREVIEW_CHARS`），
  更长内容用「查看全文」展开；桌面历史消息在接近顶部时自动增补，不再显示加载按钮。

### 1.8 终端 TUI 的对应物（独立渲染）

| 文件 | 职责 |
| --- | --- |
| `tui/stream.py` `consume_stream` / `tick` | 直接在后台 asyncio task 里消费 `SessionController` 事件，无队列/线程桥 |
| `tui/typewriter.py` `TypingReply` / `TypingText` | 打字机：**36 字符/秒**，追赶上限 **4 秒**（`BURST_SECONDS`），`▍` 光标 500ms 闪烁，组合字符/emoji/CRLF 边界保护；工具摘要 180 字符/秒、1 秒追赶 |
| `tui/transcript.py` / `tui/view.py` | `Transcript` 30Hz 单定时器；Rich Markdown 在封口后一次性重建并缓存 |
| `tui/app.py` `_apply_stream_animation` | 偏好 `stream_animation` 开关 → 终端：`instant = not stream_animation` |

> `stream_animation`（「设置 → 对话行为 → 流式显示动效」）**两端都生效**：
> 终端改 `Transcript.instant`，桌面经 `ChatMessage.apply_appearance` 落到
> `row.stream_animation`，`StreamRenderer.flush` 逐字揭示（`advance`）时才读它。
> 帧批处理（`FrameBatcher`）不受影响——那是每帧最多提交一次的性能约束，不是动效。
> 关掉动效时 `StreamRenderer.finish` 也不再等"追赶完"，直接落屏。

## 2. 一条 delta 的逐跳路径（桌面）

以模型正文增量 `'你好'` 为例：

1. **协议层** `anthropic_provider.stream()` → `yield TextDelta('你好')`
2. **Agent** `_stream_once()` → `yield Event(text='你好')`（同时累积进 `_Response`）
3. **会话层** `SessionController.run()` 透传（并保证落盘收尾）
4. **worker 线程** `TurnRunner._run_turn()` → `messages.put(ModelEvent(event))`（无阻塞队列）
5. **GUI 事件泵** `_drain()`（最多等 40ms 一轮）取出 → `w._append('你好')`
6. **转交流式引擎** `ChatTranscript.append_text` → `ChatMessage.append`
   → `StreamRenderer.text()` → `StreamAdapter.delta('text', …)` → 规范 `text.delta`
7. **归约** `reduce(State, event)` → 新 `State`（blocks 里的 text 块 `buf += '你好'`）
8. **帧合批** `FrameBatcher`：10ms 窗口 → 距上帧 ≥16.7ms 时 `flush(animate=True)`
9. **打字机** `advance(shown, total)`：`shown += max(1, ceil(backlog/8))`（生成中才有）
10. **Markdown** `ChatMessage._render_text` → `MarkdownStream.render`
    - `stable_cut` 冻结已完成段落 → 一次性导入富文本
    - 未闭合尾段 → `cursor.insertText` 纯文本增量追加
    - 围栏内 → 等宽纯文本 + 「输入中」角标，闭合后才高亮
11. **Qt 绘制** `QTextDocument` 内容变化 → `_fit_body`（高度）→ `changed` → `_schedule_scroll`
    （贴底时跟随滚动）→ 下一次系统重绘

端到端额外延迟 ≈ 40ms（drain 相位）+ ≤10ms 窗口 + ≤16.7ms 帧 **+ 打字机追赶时间**。
打字机是按比例追赶：backlog 为 C 时每帧显示 `C/8`，即显示落后量约按 `(7/8)^n` 收敛，
长回复的稳定滞后在几百毫秒~1 秒量级（取决于到达速率）。

## 3. 时间参数总表

| 参数 | 值 | 位置 | 说明 |
| --- | --- | --- | --- |
| GUI 事件泵周期 | 40ms | `desktop_glass.py`（`_drain_timer.start(40)`） | 每轮抽干队列；也是本轮所有 UI 更新的最小节拍 |
| 帧合并窗口 | 10ms | `render/batcher.py` | 窗口内多次 `apply` 合并为一次 commit |
| 帧间隔上限 | 60Hz（≥16.7ms） | `render/batcher.py` | 相对上一帧的时间兜底 |
| 打字机步长 | `backlog/8`，至少 1 字 | `render/typewriter.py` | 无固定每字延迟 |
| 回复收尾 settle | 250ms | `desktop_stream.py`（`finish_timer`） | 积压播完后的静置，再进 idle |
| 合成"等待模型响应" | 600ms | `desktop_stream.py`（`requesting`） | 只有 preparing 且无任何 delta 时补一档 phase |
| 首事件看门狗 | 300s | `desktop_runtime.py`（`MODEL_FIRST_EVENT_TIMEOUT`） | 含建连、图片上传与排队；超过即报错收尾 |
| 后续空闲看门狗 | 120s | `desktop_runtime.py`（`MODEL_IDLE_TIMEOUT`） | 已收到可显示事件后，连续 120s 无事件 → 报错收尾 |
| OpenAI 系 HTTP 超时 | 600s / 重试 0 | `desktop_runtime.py` | HTTP 只做兜底；重试统一走 Agent 层 |
| Agent 自动重试 | 5 次，退避 2^n ≤30s | `agent/__init__.py` | 只在未吐事件前重试；整轮共用一份预算 |
| 工具轮上限 | 25（+1 收尾轮） | `agent/__init__.py` | 可在设置调整 |
| ThinkingLabel 重绘 | 16ms / 1.8s 循环 | `desktop_thinking.py` | paint-only |
| PhaseBar 扫光 | 2.2s | `stream_widgets.py` | paint-only |
| 历史首屏 | 48 条 / 12 000 字预览 | `history_window.py` | 恢复走同一渲染管线 |
| TUI 打字机 | 36 字/秒、4s 追赶、30Hz | `tui/typewriter.py` | 与桌面口径不同 |

## 4. 与成熟 agent 观感差异的候选点（基于代码，待验证）

按「用户最能感知」排序，均可独立调整：

1. **打字机方向不同**：桌面是"追赶式"（每帧追 `backlog/8`），长回复稳定落后数百 ms 到 1s。
   想要"即时渲染"可以关掉「流式显示动效」（`stream_animation` 已接到两端）；
   也可以考虑"前 120ms 追赶、之后直达"的混合节奏。
2. **冻结式 Markdown 的两段式呈现**：最新段落先以**纯文本**显示（`**`、`-`、`#` 原样可见），
   段落闭合时才整段"升级"成样式。观感是"字先出来、样式后贴"。要"一开始就是排版好的"，
   就得改成增量解析（成本更高，这是当初冻结策略换来的性能）。
3. **代码块延迟高亮**：围栏期间等宽纯文本 + 「输入中」，闭合后才着色。成熟 agent 常边流边高亮。
4. **节拍叠加**：40ms 泵 + 10ms 合并 + 60Hz 帧，正常但不是"每个 token 立即画"；
   首字路径固定有 ≥40ms 的相位差。可考虑 drain 缩到 16ms 或让流式事件直推渲染器。
5. **长静默直接报错**：首事件 300s、后续空闲 120s 仍会结束等待（成熟 agent 通常一直等或只提示不结束）；
   首包已覆盖图片上传与排队，真正长时间无输出的流仍按失败收尾并交给 Agent 重试。
6. **工具/状态是离散跳变**：pending → in_progress → completed 各一次 flush，无过渡动画。
7. **无流式光标/尾部指示**（此前按需求移除过）：缺少"仍在生成"的持续视觉线索。
8. **工具块会让帧**：`flush()` 里当工具块前有未播完的正文时，本帧跳过工具渲染（`break`）——
   正文优先是对的，但工具状态在小屏高负载时会更晚出现。
9. **历史与实时的"完整度"口径不同**：历史正文超 12 000 字只给预览（对首屏性能必要，
   但与实时显示不是同一观感）。
10. **错误/取消的收尾**：错误行 `错误 [code]：message`、取消行 `已中断 · 内容保留` 是终态。
    网络/限流类失败现在带「继续尝试」入口：`TurnFailureCard.retryRequested` → `_resume_failed_turn`
    只补发最后一个请求（摘掉失败那轮留下的 assistant 占位，不新增用户消息、不跑提示词 Hook、
    不重跑已完成的工具，草稿与未发送附件不动）；次数仍是代码里的固定预算，不做成用户设置。

## 5. 观测与回归工具索引

**测试**（桌面组单独进程跑，见 README 说明）：

- `tests/test_stream_port.py`：规范第 6 节 10 项验收（UTF-8 切片、前缀安全、围栏"输入中"、
  批次幂等、已闭合块拒绝 delta、取消保留、10000 字 p95<1/55s、围栏闭合零位移、历史/实时像素一致），
  JUnit properties 记录事件帧数/提交数/首字耗时/滚动 p95。
- `tests/test_stream_paint.py`：视口像素级换行 / 暂停 / 分隔符断言。
- `tests/test_codex_handoff.py`：adapt/reduce/审批/阶段合成/思考折叠。
- `tests/test_desktop_process.py`：完整桌面事件队列的事件流（含 thinking、notice、工具）。
- `tests/test_desktop_thinking.py`、`tests/test_desktop_runtime.py`、`tests/test_stream_retry.py`、
  `tests/test_message_footer.py`、`tests/test_code_card_layout.py`、`tests/test_message_content_layout.py`。
- TUI 对应：`tests/test_tui_typewriter.py`、`tests/test_tui_streaming.py`。

**文档**：`docs/codex-stream-rendering.md`（当前架构与取舍）、`docs/stream-rendering.md`（早期 PORT-SPEC）、
`docs/terminal-streaming.md`（TUI 打字机）、`docs/desktop-event-interface.md`（事件接口）。
