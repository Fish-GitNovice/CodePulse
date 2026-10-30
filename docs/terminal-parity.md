# 桌面端 ↔ 终端版功能同步审计

> 2026-10-16 审计并补齐。背景：用户反馈「桌面端有性能挡位，终端里看不到」。
> 审计方法是逐项比对桌面端（`desktop_*.py`）暴露的运行时能力与终端版（`tui/`）
> 的可视化落点，不只比对底层是否有实现，更比对**用户能不能看见、能不能操作**。

## 一、结论

底层运行时（Agent Loop / 权限引擎 / 压缩 / 检查点 / Skill / Hook / SubAgent /
MCP / 会话运行时）两端完全共享，这部分没有缺口。缺口全部集中在**终端的呈现层**：
桌面端把某些状态画了出来，终端里既看不到也没有操作入口。

> **会话记录是例外**：两端共用 `SessionController` 与 JSONL 格式，但**存储按客户端
> 分域**（终端 `<项目>/.codepulse/sessions/`，桌面端 `.../sessions/desktop/`），
> 一端的对话不出现在另一端的列表里。见 [会话与项目运行时](session-architecture.md)。

本次补齐 4 项（均已实现可视化 + 回归测试）：

| # | 缺口 | 桌面端形态 | 终端版补齐后的形态 |
| --- | --- | --- | --- |
| 1 | **性能挡位（能力模式）** | composer 内「能力模式」下拉 + 顶栏 ⚡ Spark | 输入框下方常驻 `⚡ 性能挡位 ●快速 · ○均匀 · ○极致`；**Ctrl+G** 打开纯键盘选择器（↑/↓ / 数字直选 / Enter / Esc）；`/capability [fast\|balanced\|thorough\|next\|prev]` |
| 2 | **上下文窗口占用** | 模型名左侧 `ContextRing` 圆环 + 悬停气泡 | 状态栏 `ctx 44% (132.1K/300.0K)`；阈值 80% 琥珀、达阈值变红，与圆环变色规则一致 |
| 3 | **编辑行数增减 `+A -D`** | `ToolRecord` 的行数统计 | 工具结果元信息行追加彩色 `+3 -1`（与耗时 / 退出码同行） |
| 4 | **回合变更汇总卡** | `TurnSummaryCard`「已编辑 N 个文件」+ 撤销 / 查看变更 | 回合结束输出 `✎ 已编辑 N 个文件 +A -D` + 逐文件明细 + `/rewind` 撤销提示 |

## 二、逐项比对清单

### 2.1 两端共享、已确认同步

| 能力 | 桌面端入口 | 终端版入口 |
| --- | --- | --- |
| 多模型接入 / provider 目录 | 模型下拉 + 设置页 | 设置页（← / `/settings`）；`/model` 输入框上方面板（↑/↓ + 打字过滤 + Enter，当前模型带 ✓ 标识） |
| 权限四档 | composer 下拉 + `/permission` | `Shift+Tab` 循环切换 + 输入框下方一行回显条（四档位置 + 当前项，几秒自动消失，不接管按键）；`/permission` 列四档说明，`/permission mode <名称>` 直切 |
| Agent 循环上限 / 工具开关 | 设置页 | 设置页 |
| 显示用量 / 耗时 / 思考过程 | 设置页 | 设置页 |
| 主题（system / dark / light） | 设置·外观 | 设置·外观 |
| 会话新建 / 搜索 / 删除 / 恢复 | 侧栏「最近」 | `/resume`（列表内搜索 + 删除） |
| `/rewind` 检查点回退 | 变更卡 + `/rewind` | `/rewind`（OptionList 选择） |
| 上下文压缩（自动 + `/compact`） | 过程提示 | 过程提示 |
| 记忆 / Skill / Hook / SubAgent / MCP / 团队 | 对应命令与面板 | 对应命令与 Ctrl+T 窗口 |
| 加载更早消息分页 | 「加载更早消息」 | `Ctrl+O` / 顶部提示行 |
| 工具耗时 / 退出码 / 错误诊断 | 工具记录（参数 + 结果内容 + `+A -D`） | 工具行（状态 + 耗时）+ 结果行：成功 `⎿` 摘要、失败一行原因；`+A -D` 与退出码在末尾元信息行。实时与历史回放同一条路径，旧工具名（`read_file` / `bash` / `grep`）回放时归一 |

### 2.2 桌面端独有、属"界面形态差异"而非缺口

- **壁纸 / 玻璃不透明度 / 字体 / 滚动条宽度**：窗口外观，终端没有对应概念
  （终端主题沿用宿主，`tui/view.py` 顶部注释已写明约定）。
- **附件（文件 / 目标 / 反馈）**：依赖拖拽与粘贴板；终端无等价输入通道。**图片是
  例外**：剪贴板里的位图按 **Ctrl+P** / **/paste** 落盘为
  `.codepulse/attachments/pasted-*.png`，输入框里只插路径，模型在声明视觉能力时用 `read_image`
  工具读图；终端的 Ctrl+V 由宿主处理且只送文本，送不出位图。
- **右侧工作区（文件树 / diff 页）**：桌面专属面板；终端读文件走 `read` 工具。
- **项目侧栏（多项目切换）**：终端以进程 cwd 为项目边界，`worktree` 已覆盖
  隔离副本场景。
- **顶栏 Spark 脉动**：能力模式的视觉节奏；终端无顶栏动效，挡位状态改由
  输入框内的挡位条呈现。

### 2.3 终端版独有

`/worktree` 手动管理、`tmux` / `iterm2` 团队窗格后端——README 已标注，属预期。

## 三、本次实现细节

### 3.1 单一事实来源：`codepulse/capability.py`（新增）

能力模式的三档定义、显示名、说明、提示词约束（`CAPABILITY_DIRECTIVES`）、
token 预算（`CAPABILITY_TOKEN_BUDGET`）与脉动周期全部收敛到这个**无 GUI 依赖**
的模块；`desktop_loop` 改为从这里导入（保留同名导出，`tests/test_capability_mode.py`
的历史导入路径不变）。两端各写一份的漂移风险就此消除。

`codepulse/editstat.py`（新增）同理：`EDIT_TOOLS` / `edit_stats` 原在
`desktop_chat.py`（PySide6 模块）里，终端为了一个纯函数不该把 Qt 拖进进程，
故抽成独立模块，`desktop_chat` 改为导入并保留原符号。

### 3.2 性能挡位的完整闭环（`tui/`）

- **状态**：`self.capability_mode`，取自 `preferences.capability_mode`（应用级偏好，
  与权限模式同级；`Preferences` 早已有该字段并随 `settings.yaml` 落盘）。
- **可视化**：composer 内 `#capability-bar` 常驻一行（三档并列、当前档 `●` 高亮）；
  `#capability-menu` 是 Ctrl+G 弹出的键盘选择器（与斜杠补全菜单同一交互范式，
  状态在 `tui/complete.CapabilityMenu`，按键路由留在 `InputArea`）。
- **生效**（与桌面端同口径）：
  - 软约束——`agent_system_prompt()` 把 `CAPABILITY_DIRECTIVES[mode]` 拼进
    instructions（`tui/app.py`，与 `desktop_loop._agent_system_prompt` 一致）；
  - 硬约束——`_apply_capability_budget()` 改写 `provider._max_output_tokens`：
    快速 1024 / 极致 8192，均匀档恢复 `_setup_provider` 时记下的出厂值。
- **持久化**：`_set_capability_mode()` 用 `dataclasses.replace` 只改本字段后落盘。
- **顺带修复的隐患**：`_set_permission_mode()` 与 `_apply_settings()` 此前手工重建
  `Preferences`，漏掉 `capability_mode` 会把用户选的挡位悄悄打回默认档——
  两处均改为 `dataclasses.replace`。

### 3.3 上下文占用

`_update_context_meter()` 只在 token 事件（`tui/stream.py`）、工具结束、回合收尾、
压缩与换会话时重算（`estimate_tokens()` 要遍历历史，不能每帧跑）；缓存结果由
`_refresh_statusbar()` 渲染。`refresh_streaming_view` 每帧只做廉价渲染。

### 3.4 行数增减与回合变更

`finish_tool()` 对 `write` / `edit` 调用 `edit_stats()`：数字进工具结果
元信息行，路径进 `self._turn_edits`；`_end_turn()` 统一输出变更汇总块（成功 /
失败 / 取消都覆盖，因为三条路径都走 `_end_turn`），随后清空。

## 四、回归

- 新增 `tests/test_tui_capability.py`（7 例）：默认档与输入框可见性、Ctrl+G 全键盘
  闭环、数字直选与 Esc 取消、均匀档恢复出厂预算、提示词注入、权限/设置改动保留
  挡位、`/capability` 命令。
- 新增 `tests/test_tui_model_switch.py`（5 例）：`/model` 面板列出全部已配置模型并
  标出当前项、打字过滤 + Enter 切换（含偏好落盘）、Esc 不切换、有历史时先确认再清空、
  `/model <名称>` 直切与未知名称报错。
- 新增 `tests/test_tui_visualizations.py`（5 例）：阈值变色、工具行 `+A -D`、
  变更汇总块、编辑工具记账、非编辑工具不记账。
- `tests/test_command_framework.py` 的命令计数 21 → 22（新增 `/capability`，
  注册在终端版 `tui/commands.py`；桌面端已有下拉入口，不重复注册）；`/model`
  加入后为 23。
- 行数增减只对**成功落盘**的编辑记账（失败的编辑不进工具行也不进变更汇总）；
  桌面端以检查点比对兜底，终端用即时数字，因此这里必须更保守。
- 界面截图：`docs/images/terminal-capability-bar.svg`（输入框内挡位条 + 状态栏 ctx）、
  `docs/images/terminal-capability-picker.svg`（Ctrl+G 键盘选择器）、
  `docs/images/terminal-model-picker.png`（`/model` 模型面板）、
  `docs/images/terminal-permission-strip.png`（Shift+Tab 权限回显条）。
