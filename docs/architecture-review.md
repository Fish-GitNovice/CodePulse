# CodePulse 底层架构审查

审查口径与 `docs/project-review.md` **不同**：那份是缺陷清单（崩溃/数据一致性/工程化），
这份只看**结构**——分层、依赖方向、抽象契约、所有权的归属和生命周期。
所有结论都尽量给 `file:line` 或可复现的统计；数字由 AST 遍历当前工作树得出，不是估的。

## 一、分层现状

```
                        ┌─────────────── UI 适配器（13,267 行，49.6%）───────────────┐
                        │  desktop_*.py  10,198 行 / 17 文件                        │
                        │  tui/           3,069 行 / 13 文件                        │
                        └───────────┬───────────────────────────┬──────────────────┘
                                    │ SessionController         │ CommandUI
                                    ▼                           ▼
   ┌──────────────────── 能力包（11,911 行 / 118 文件）─────────────────────┐
   │ agent 1446 · llm 1254 · team 1093 · hook 1004 · tool 960 ·               │
   │ worktree 930 · permission 913 · skills 750 · command 627 ·               │
   │ compact 489 · memory 476 · task 461 · mcp 441 · session 412 ·            │
   │ subagent 349 · prompt 316                                                │
   └──────────────────────────────┬──────────────────────────────────────────┘
                                  ▼
   ┌──────────── 根级核心（≈1,580 行）────────────┐
   │ sessions 595 · config 373 · conversation 158 · preferences 133 ·         │
   │ filehistory 117 · cli 64 · history / instructions …                      │
   └──────────────────────────────────────────────┘
```

**依赖方向基本是对的**：用 AST 解析全部 import 后，非 UI 层导入 UI 层只有**一处**：

- `cli.py:14` → `codepulse.tui.app`。这本身合理（cli 是 TUI 的组合根），
  但它意味着**终端有两个入口、你没有一个统一的入口**：
  `cli.main()` 只起 TUI，桌面走 `start_codepulse_desktop.bat` 里的
  `pythonw -c "from codepulse.desktop_glass import main; main()"`。
  没有 `--desktop` 之类的分派，两条启动路径各写各的组装。

**包间没有环**（除上面那一处），这是好事。反过来看：UI 层占了一半代码量，
而根级核心只有 1,580 行——**复杂度集中在视图层，不在领域层**。

---

## 二、立得住的四件事

### 1. 模型协议层是干净的一层 —— `llm/`

`llm/__init__.py:239` 的 `Provider` Protocol、`:194` 的 `Request`、`:107-183` 的
`StreamEvent` 事件族，加上 `:259` 的 `new_provider()` 按 `cfg.protocol` 懒加载具体适配器。
三个适配器（anthropic / openai / openai-compat）**不 import 任何 UI**。
fan-in 26，是全仓被依赖最多的模块。这一层可以直接拿去复用，不需要动。

### 2. 工具契约把校验收敛到了一处 —— `tool/base.py`

`Tool` Protocol（`:40`）+ `BaseTool`（`:50`）。参数解析、必填检查、未知参数拒绝、
空值检查、异常 → 结构化 `Result` 全部在 `BaseTool.execute`（`:70-96`）里做完，
具体工具只需要写 `_execute`。`Result`（`:23`）用 `code` 区分
`invalid_arguments` / `path_outside_project` / `execution_error`，
`to_content()`（`:32`）保证三个协议下失败标记都不丢。沙箱实例可以注入（`:58`），
这是后面"工具层与权限引擎共用同一个 sandbox"能修好的前提。

### 3. 命令层是唯一真正落地的「核心 + 适配器」

`command/ui.py:70` 的 `UI` Protocol（约 32 个方法）把命令逻辑和 UI 实现隔开，
两端各自实现 `CommandUI` / `DesktopCommandUI`。`command/` 包 627 行、
`desktop_commands.py` 300 行、`tui/commands.py` 196 行——
新增一条斜杠命令只写一遍规则。**这是全仓分层最成功的地方，其他部分应该照它抄。**

### 4. 会话所有权是明确的 —— `session/controller.py`

`SessionController`（`:23`）持有 identity / 持久化 / 取消，且带真实不变量：

- `conversation` 的 setter 在 `running` 时直接抛（`:45`）；
- `bind()` 在回复生成期间不允许切项目（`:59`）；
- 每次绑定生成一个 `generation`（`:64`），配合 `desktop_events` 的
  `turn_id` 过滤过期事件——这是对"异步边界"的正面处理，不是绕过。

`SessionHost`（`:164`）把属性转发到控制器，两端共用一份状态，**没有第二份会话状态**。
`docs/session-architecture.md` 描述的和代码是一致的。

---

## 三、五个结构性缺口

### A. `SilverDesktopApp` 是上帝对象 —— 最该先动手的一条

| 指标 | 数值 |
| --- | --- |
| `desktop_glass.py` 文件行数 | **4,615** |
| `SilverDesktopApp` 类行数 / 方法数 | **3,137 / 183** |
| `SilverDesktopApp._build`（`desktop_glass.py:1593`） | **366 行** |
| `desktop_panels.py:764 build`（设置页） | **461 行** |
| 类内 `getattr(self, "...", default)` | **60 处** |

同一个类同时扮演：QWidget、组合根、会话宿主、`TurnRunner` 宿主、
手写布局引擎（`_layout_stage` `:2204`）、动画时钟、菜单工厂、事件泵。
作为对比，TUI 的 `CodePulseApp` 是 1,418 行 / 81 方法——也不小，但不到一半。

**文件内部其实已经有现成的切缝**：`LiquidPanel` / `LiquidButton` / `GlassChoicePopup` /
`GlassAddPopup` / `GlassSelector` / `GlassDialog` 这些控件类占据 `:347-1440`，
自成一段且几乎不碰 `SilverDesktopApp`。按这段边界拆文件是**纯搬家、零行为变化**。

### B. 两套组合根已经分叉，而且契约是散文不是类型

- **TUI**：`cli.main()` 组装一次，`CodePulseApp.__init__` 再建
  `PermissionEngine`（`tui/app.py:377`）、`MemoryManager`（`:434`）、
  `AgentTool`（`:454`）、`TeamRuntime`（`:463`）、`Executor`（`:1103`）……
- **桌面**：`SilverDesktopApp.__init__`（`desktop_glass.py:1467`，124 行）建
  `SessionController` / `ProjectRegistry` / `CommandUI` / `Conversation` /
  `DesktopConversationView` / `ReferenceChrome`；而**工具、权限、MCP、provider
  是在 `desktop_loop._run_turn` 里每轮现建的**。

结果就是同一份配置，两端的权限引擎生命周期不同：TUI 启动期一次，桌面**每轮一次**。
`TurnRunner` 的模块 docstring（`desktop_loop.py:11-24`）列了 24 个"宿主必须准备好"的属性，
但没有任何类型或 Protocol 约束它——**47 处 `getattr(self, "...", default)`** 就是它的实现方式。
漏设一个属性不会在构造期报错，只会在某轮请求中途炸，而且报错点离原因很远。

### C. 每轮重建运行时对象（含 MCP 重新拉起子进程）

`desktop_loop.py:176-206` 的 `work()` 里，每轮请求依次：

```
:183  registry = new_default_registry(self.project)
:199  permission = PermissionEngine(self.project, mode=..., sandbox=registry.sandbox)
:203  mcp = DesktopMCP(...)            ← 内部 new 一个 MCPManager
:206  await mcp.connect()              ← 无条件 connect_all()
:216  provider = DesktopProvider(new_provider(provider_cfg), provider_cfg)
```

`DesktopMCP.__init__`（`desktop_mcp.py:32`）每次都新建 `MCPManager`，
`:62` 的 `connect()` 每次都 `await self.manager.connect_all()`——
**每个用户回合都重新拉起一遍 MCP 子进程**。这既解释了"连 MCP 动辄几十秒"的体验，
也是为什么 token 预算要靠改私有字段下发（见下条）：没有地方放"每会话一份的运行时"。

`session/backends.py:38` 的 `release_resources` 只在"有后台任务在跑"时**不关**连接，
但下一轮仍会新建一套，所以那不是复用，只是延迟释放。

### D. 抽象泄漏：用私有属性改写代替构造参数

- `desktop_runtime.py`（`DesktopProvider.__init__`）：`provider._client = client.with_options(timeout=600.0, max_retries=0)`
- `desktop_loop.py:226`：`underlying._max_output_tokens = token_budget`
- `desktop_runtime.py:28`：`DesktopProvider.__getattr__` 把一切未知属性透传给内层 provider

`DesktopProvider` 是想做装饰器，但既没定义自己的完整接口（靠 `__getattr__`），
又要伸手改内层的私有字段。**正确的形状是 provider 接受 `timeout` / `max_output_tokens`
作为构造参数**，能力模式在构造时传进去——而不是先建好再改。

### E. 兼容层还留在核心路径上

- `llm/__init__.py:217 stream_request()` 里 `inspect.signature(stream).parameters`
  取首参、和字符串 `"conversation"` 比（`:231`）——**用运行时内省做类型分发**。
  你自己的 `project-review.md` 第 14 条已经认定这是死代码（所有 provider 首参恒为 `request`）。
- `llm/__init__.py:204 normalize_request()` 的 `request: Request | "Conversation"` 重载。
- `session/controller.py:164 SessionHost`：40 行纯属性转发壳，只为向后兼容存在。

这些不是"历史包袱放在角落"，它们就在每次请求的必经之路上。

### F. `Agent` 的构造面太宽，扩展点靠后门

`Agent.__init__`（`agent/__init__.py:157`）有 **24 个参数**
（3 个位置 + 21 个关键字：`permission_engine` / `permission_prompt` / `context_runtime` /
`file_history` / `active_skills` / `hook_engine` / `approval_upgrader` / `tool_filter` …）。
`Agent.run`（`:477`）单函数 **213 行**。

扩展方式是 `tool_filter` 和 `agent_factory` 两个回调后门（`desktop_loop.py:248`、`:259`）——
说明缺的是正式扩展点，而不是缺参数。

---

## 四、建议顺序

按"收益 / 风险"排，前两条是纯结构改动、零行为变化：

1. **拆 `desktop_glass.py`**（4,615 → 约 4 个文件）。
   `:347-1440` 的控件类搬去 `desktop_controls.py`；所有 `*_menu` 方法（`:2064-2203`）
   搬去 `desktop_menus.py`；宿主与布局留在原处。**只改 import，不动逻辑**。
   这是后面一切的前提——4,615 行的文件里做任何重构都无法安全回归。

2. **把 `TurnRunner` 的宿主契约变成真接口**。定义 `TurnHost` Protocol 承载那 24 个属性，
   把 47 处 `getattr(self, ..., default)` 降到只留真正可选的几个；
   更好的做法是让 `TurnRunner` 接收一个显式的 `TurnDeps` dataclass，宿主自己填。
   收益：属性漏设变成构造期错误，而不是运行到一半的 `AttributeError`。

3. **把 registry / permission / provider / MCP 的创建从 `_run_turn` 移到
   `session.backends.ProjectBackend`**（那里本来就是"按项目持资源"的位置）。
   `_run_turn` 只负责取用和收尾。顺带解决每轮重连 MCP、以及两端权限引擎生命周期不一致。

4. **删掉 E 里的三处兼容层**。`normalize_request` / 签名嗅探 / `SessionHost`。
   你的 review 已经判过死刑，这次是执行。

5. **收敛 `Agent` 的构造面**：拆成 `AgentOptions`（模型、迭代上限、工具过滤、预算）+
   `AgentRuntime`（permission / context / file_history / hooks / skills）。
   24 个参数 → 3 个。同时把 `:477 run()` 的 213 行按
   "准备请求 / 流式一轮 / 执行工具 / 收尾落盘"拆成四个私有方法——
   这四段的边界在代码里本来就有空行和注释标出来了。

6. **最后再看两端的组合根能不能合并**。第 3 条做完之后，TUI 和桌面剩下的差异
   应该只有"启动期建什么"这一件事，届时再抽一个共享的组装函数，
   而不是现在就动 `CodePulseApp`（1,418 行，改动面太大）。

---

## 五、没有验证的部分

- 没有端到端跑过应用，也没有做性能剖析；"每轮重建 MCP"是从
  `desktop_mcp.py:32/62` 与 `desktop_loop.py:203/206` 的调用链读出来的，
  实测的启动耗时没有量。
- 类/函数行数、`getattr` 计数、包依赖图由 AST 遍历当前工作树得出；
  行号对应当前未提交状态，改动后会漂。
- `docs/project-review.md` 里标"已修"的 35 条我没有逐条复核，本报告默认它们已生效。
