# 终端界面改版：深色布局 / 工具清单 / 流式动画开关

> 2026-10-17。目标形态来自用户提供的两张界面稿，功能要求来自终端体验升级需求。
>
> **项目是 Python + Textual，不是 TypeScript**，因此全部改动落在现有
> `src/codepulse/tui/` 上，没有引入任何新框架，也没有使用 HTML / Electron。
>
> 修订记录：第一轮按初稿落地（固定顶栏、深色配色、工具行原地更新）；
> 第二轮按精细稿收敛——工具行改固定列清单、成功工具不再铺结果行、
> Markdown 标题保留 `#` 前缀、代码块改圆角边框、挡位收进状态栏；
> 第三轮以设计源 `codepulse-terminal-demo.html` 为准对齐——调色板逐值换成
> 设计源 CSS 变量、工具行挂上竖向 thread 线、输入提示符改回品牌蓝、
> 挡位徽标改"琥珀 bolt + 蓝色模式名"、移除状态栏左侧的设置按钮。

## 一、现在的界面长什么样

```text
>_ CodePulse  (v0.1.0)          Ctrl+K 帮助  |  Ctrl+T 团队  |  Ctrl+G 挡位  |  Ctrl+C 停止
─────────────────────────────────────────────────────────────────────────────────────
  工作目录 D:\work\CodePulse

◉ 分析当前项目的代码结构，并给出详细说明

⠹ Thinking...  12s
  │  ⌕ search          src/**/*.py          ✓ 2.3s
  │  ▤ read            package.json         ✓ 0.8s
  │  ▸ find            src/                 ✓ 1.1s
  │  ⌕ search          PermissionEngine     ⠹ 0.6s  ....
我已经分析了当前项目的代码结构，下面是详细说明：

## 项目概述

这是一个基于 Python 的终端 AI Agent 项目……

╭──────────────────────────────────────────────────────────── text ─╮
│ codepulse/                                                        │
│ ├── src/            # 源代码目录                                   │
│ └── tools/          # 内置工具                                     │
╰───────────────────────────────────────────────────────────────────╯
─────────────────────────────────────────────────────────────────────────────────────
╭─────────────────────────────────────────────────────────────────────╮
│ ❯ 输入问题，按 Enter 发送…                                          │
╰─────────────────────────────────────────────────────────────────────╯
● gpt-5.6-sol  |  请求批准  |  ctx 4% (4.7K/128K)  |  4640/15 tokens
                                    ⚡ 均匀  |  Shift+Tab 权限
```

### 1. 布局：固定 chrome + 滚动内容

- 顶栏 `#topbar` 固定：左侧 `>_ CodePulse (v0.1.0)`，右侧只留 `Ctrl+T 团队 | Ctrl+G 挡位` 两个开关，独立底色，**不参与滚动**。
- 品牌头从转录流移出。转录流顶部只留一行灰色「工作目录」。
- 输入区圆角描边（聚焦时描边转品牌蓝），状态栏与顶栏同色——上下 chrome 夹住内容区。
- 去掉了输入框上方的常驻命令提示行（帮助入口收在 `Ctrl+K` 总览与 `/help` 命令里，
  chrome 不铺提示），省下的一行留给转录流。

### 2. 视觉：深色主题 + 品牌蓝

取值与设计源 `codepulse-terminal-demo.html` 的 CSS 变量一一对应（第三轮起）：

| 用途 | 取值 | 设计源变量 |
| --- | --- | --- |
| 主背景 | `#090e16` | `--bg` |
| chrome 行（顶栏 / 状态栏） | `#0d1420` | `--panel` |
| 代码块内部 | `#111b2b` | `.codebox` 渐变起点 |
| 正文 | `#e4eaf4` | `--fg` |
| 品牌蓝（logo / 思考环 / 工具图标 / Markdown 标题 / 输入提示符 / 挡位名） | `#319cff` | `--blue` |
| 次要灰 / 更弱灰 | `#8290a6` / `#6d7f94` | `--muted` / `.result-foot` |
| 结构线（thread 竖线 / 代码块边框 / 输入框描边） | `#344354` / `#293443` | `--line` 系 |
| 成功 / 警告与 bolt / 失败 | `#42d67c` / `#f8ca34` / `#ff6e75` | `--green` / `.bolt` / `--red` |

- **Markdown 标题保留 `#` 前缀**：`## 项目概述` 渲染成蓝色的 `##` + 加粗的标题文字。
  终端没有字号，层级只能靠符号表达；把 `#` 留在屏幕上比"靠颜色深浅区分 h1/h2"更可靠，
  单色终端下也不会退化。
- **代码块是圆角边框 + 右上角语言名**，而不是整块铺底色。桌面端是浅色卡片；
  终端里铺满底色会和正文抢注意力，细边框圈定范围、内部只比主背景亮一点点，长时间阅读更稳。
- 这两处靠 `CodePulseMarkdown`（继承 `rich.markdown.Markdown`）只替换 `heading_open` /
  `fence` / `code_block` 三个元素实现，其余元素沿用 Rich 默认 + 主题覆盖，
  没有为了两个样式把整套渲染重写一遍。

### 3. 工具调用：挂在 thread 线上的清单

- **竖向 thread 线**（第三轮加入，对应设计稿 `.work-timeline{border-left:1px solid #344354;
  padding-left:44px}`）：每条工具行以 `  │  ` 起头——`│` 画在 marker 列（结构灰
  `#344354`），图标统一缩进到第 6 列，形成"条目挂在时间线上"的观感。回复正文与
  用户消息对齐在更浅的一列，比工具行浅——与设计稿一致（`.reply` 的缩进浅于
  `.tool-main`）。SVG 预览里 4 条工具行的 `│` 全部对齐在同一 x、等行距。
- 每行三列固定布局：`图标+工具名` → `参数摘要` → `状态+耗时`。
  状态列在**短摘要时左对齐到固定列**（像一张清单），摘要过长时顺延；
  摘要按窗口宽度截断，整行永远只有一行，不会换行把清单撑乱。
- 状态覆盖五个阶段（全部来自真实事件，不伪造）：

  | 状态 | 标记 | 来源 |
  | --- | --- | --- |
  | pending | `○` 灰 | `Phase.REQUESTED`（模型刚请求、参数还在流式解析） |
  | running | `⠋` 蓝 + `....` | `Phase.START`（执行中，旋转帧随动画时钟推进） |
  | ok | `✓` 绿 | `Phase.END` 且 `result.is_error == False` |
  | error | `✗` 红 | `Phase.END` 且 `result.is_error == True` |
  | cancelled | `⊘` 琥珀 | 回合结束仍未收到 END（用户取消 / 出错中断） |

- **成功的工具不再铺结果行**。工具行本身就是"做了什么、花了多久"的全部信息，
  输出是给模型看的；此前一个工具会在屏幕上留三处痕迹（静态块 + 动态区 + 结果块），
  现在全程只占一行。**失败一定显示结果**——静默失败比刷屏更糟。
- 每个工具用 `tool_id` 作唯一标识，`app._tool_widgets` 记 widget 引用，`widget.update()` 原地刷新。
- 工具类型图标是纯 Unicode 几何符号（`▤ ▣ ✎ ❯ ▸ ⌕`），宽度稳定，不依赖 emoji 字体。

### 4. 状态行：一行活的反馈

`⠹ Thinking... 12s` —— 卡在工具执行上时标签换成 `Running...`，正文已经在输出时换成
`Writing...` 并且整行转灰（那时读者看的是正文，状态行不该再抢色）。

多轮工具循环时补一句 `第 2 轮`。本轮 token 不再塞进这里——它已经在状态栏常驻，
思考行上再重复一遍只会让这行变成数字瀑布，反而看不出"还在动"。

### 5. 状态栏：按实际宽度选档

左侧 `● 模型 | 权限档 | ctx 占用 | 用量`，右侧 `⚡ 挡位 | Shift+Tab 权限`——权限键位只在这里出现一处。
挡位徽标按设计稿 `.speed-control` 上色：bolt 琥珀（`#f8ca34`）+ 模式名品牌蓝加粗。
第三轮起**不再放设置入口**（设计稿 status-left 只有 led + 模型名）——设置由命令面板承担。

降级**逐档试**：全量 → 去掉用量 → 去掉权限段；右侧的挡位与权限键位不随宽度丢。
此前写死"窄于 100 列降级"的问题是模型名长度完全不受控，阈值一写死就会溢出。
顶栏只放固定短文案，不再按宽度降级。

### 6. 流式动画开关

偏好 `stream_animation`（默认开），入口在「设置 → 对话行为 → 流式动画」。
关闭后模型输出"收到即显示"，不做逐字揭示。关掉的只是**视觉节奏**——
完整文本始终先落进状态，不会因为动画设置丢 token。

## 二、修改文件清单

| 文件 | 改动 |
| --- | --- |
| `src/codepulse/tui/view.py` | 配色重定（`#3b9dfb` / `#f0f6fc` / `#111823`）；新增 `CodePulseMarkdown` / `_HashHeading` / `_BorderedCode` / `status_line` / `_clip_to`；`topbar_view` 加 `(vX.Y.Z)` 与 `compact`；`user_block` 改 `◉`；`assistant_block` 去掉 `•` 改空档对齐；`tool_line` 改 Text 固定列；`status_bar` 改竖线分隔 + `⚡` 徽标 + 宽度选档；删除 `capability_bar` |
| `src/codepulse/tui/app.py` | CSS 深色 + 顶栏 + 圆角输入框；删 `#capability-bar` / `#command-hint`；占位文案改中文、提示符改 `❯`；工具行传 `width`；`finish_tool` 只在失败时写结果行；新增 `Ctrl+K` 帮助与 `action_show_help`；`on_resize` 同步顶栏降级 |
| `src/codepulse/tui/transcript.py` | 回放状态复用 `status_line`，文案统一为 `Writing...` |
| `src/codepulse/tui/typewriter.py` | 流式块去掉 `•` 标记；`instant` 支持 |
| `src/codepulse/tui/settings.py` | `SettingsResult` 加 `stream_animation`；设置页「对话行为」加开关 |
| `src/codepulse/preferences.py` | 新增 `stream_animation` 字段（解析 / 校验 / 保存） |
| `src/codepulse/desktop_panels.py` | 保存设置时原样带回 `stream_animation` |
| `scripts/preview_tui.py` | **新增**：无头渲染 + 导出 SVG 的界面预览脚本 |
| `README.md` | 「终端界面」章节重写；「操作」补 `Ctrl+K`、挡位徽标、失败才补结果行 |
| `tests/test_tui_streaming.py` | 4 处：块数量、`stream_meta` 签名、状态行文案 |
| `tests/test_tui_typewriter.py` | 5 处：`Thinking` / `Writing` 文案、块数量、失败结果用例 |
| `tests/test_tui_capability.py` | 2 处：档位改读状态栏徽标 |
| **第三轮** `src/codepulse/tui/view.py` | 调色板逐值对齐设计源（`ACCENT=#319cff`、`TEXT=#e4eaf4`、`DIM=#8290a6`、`FAINT=#6d7f94`、`GREEN=#42d67c`、`AMBER=#f8ca34`、`RED=#ff6e75`、`LINE=#344354`、`CODE_SURFACE=#111b2b`）；`tool_line` 加 `│` thread 前缀；`status_bar` 挡位徽标改琥珀 bolt + 蓝模式名；顶栏文案 `Ctrl+C 停止`；代码块边框/语言名改 `LINE`/`DIM` |
| **第三轮** `src/codepulse/tui/app.py` | 主背景 `#090e16`、chrome `#0d1420`、输入框底 `#0b111b`、描边 `#293443`；`#glyph` 提示符改回品牌蓝 `#319cff`；删除 `#settings-button`（widget + CSS + 点击处理）；弹屏（history / settings / rewind）同步换色 |
| **第三轮** `tests/test_tui_streaming.py` | 琥珀断言 `#e3b341` → `#f8ca34` |

## 三、核心实现要点

**工具行原地更新的数据流**：`Phase.REQUESTED` 时挂一行 pending 并记住 widget；
`Phase.START` 时把同一行换成 running；`Phase.END` 时定格为 ok/error + 实际耗时。
`refresh_streaming_view` 每帧调 `_refresh_running_tools` 推进旋转帧与已耗时，
所以"执行中"是活的，而不是一次性的。

**动态区与工具行职责分离**：`#streaming` 区只交代"整体在做什么"（Thinking / Running /
Writing），工具的具体状态归工具行自己。这样两处不会互相重复。

**Markdown 主题注入**：`App.console.push_theme(MARKDOWN_THEME)` 覆盖
`markdown.h1..h6` / `code` / `code_block` / `item.bullet` 等样式名，
不改动 Rich 本身，也不影响桌面端。

**预览闭环**：本环境起不了交互式 TUI，改完靠 `scripts/preview_tui.py` 无头渲染 → SVG →
无头 Edge 截图 → 读图对比。脚本对导出的 SVG 打了两处**预览专用**补丁（不进程序输出）：

1. 补 CJK 字体回退栈——导出的 SVG 只声明 `Fira Code`，无头浏览器里没有中文字形会全变方块。
2. 给每段文本补 `lengthAdjust="spacingAndGlyphs"`——Rich 只写 `textLength`，浏览器默认只调
   字距不压字形，而 CJK 字形宽 1em（20px）远大于单元格（12.2px），中文会互相叠在一起。

真实终端里字体本身就是"半角两格宽"，不存在这两个问题。

## 四、测试

```bash
# 终端版完整测试组
.venv/Scripts/python -m pytest tests/test_tui_capability.py tests/test_tui_commands.py \
    tests/test_tui_compact.py tests/test_tui_history.py tests/test_tui_mcp.py \
    tests/test_tui_permission.py tests/test_tui_screens.py tests/test_tui_settings.py \
    tests/test_tui_streaming.py tests/test_tui_typewriter.py tests/test_tui_visualizations.py \
    tests/test_tui_session_switch_performance.py tests/test_preferences.py \
    tests/test_skills.py tests/test_command_framework.py -q
# → 147 passed
```

## 五、尚未解决 / 需要人工验证

**需要人工在真实终端验证**（我无法在此环境启动交互式 TUI，以下均**未执行**）：

1. 在 Windows Terminal / CMD / PowerShell / PyCharm 内置终端里各启动一次，
   确认顶栏、状态栏底色与圆角边框渲染正常（尤其 CMD 的老式渲染）。
2. 中文输入法：输入、候选词、退格、光标移动。
3. 高频流式下的观感：是否仍有闪屏或跳行。
4. 用户上滚后模型继续输出，回到底部是否恢复跟随。
5. `Ctrl+K` / `Ctrl+G` / `Ctrl+T` / `Shift+Tab` / `PageUp` / `PageDown` 在各终端的实际键码。
6. 工具图标 `⌕ ▤ ▸` 与状态字符 `✓ ✗ ⊘ ○` 在目标终端字体下的宽度是否稳定
   （图标列宽固定，若某个字形被渲染成双宽，状态列会右移一格）。

**已知取舍**：

- **弹屏的 Esc 契约**：主应用对 Esc 挂了 `priority=True` 的 `cancel_turn` 绑定，
  有弹屏时它只委派给 `screen.action_cancel`——**每个 ModalScreen 都必须定义
  `action_cancel`**，否则 Esc 会被整体吞掉，用户被困在弹屏里（真实事故：
  团队面板 `TeamsScreen` 漏了这个动作，琥珀色面板关不掉）。test_tui_screens
  里有回归测试钉住这条契约。
- **输入光标不闪烁**：Textual 的 `TextArea` / `Input` 默认 `cursor_blink=True`
  （0.5s 一亮一灭），截屏/录屏时光标时有时无。主输入框与历史搜索框都显式
  关掉，光标常显。
- **成功工具的结果不再显示**。这是按精细稿收敛的结果：工具清单保持干净，输出交给模型。
  代价是"成功命令的 stdout"在界面上看不到。失败一定显示。设计源 HTML 有
  `.tool-details` + 点击展开（`expanded`），终端没有点击目标，第三轮**维持
  "失败才显示"**；若后续要找回，最省事的方向是加一个"展开工具详情"的按键，
  而不是恢复默认铺开。
- **顶栏快捷键文案写的是项目真实绑定**（`Ctrl+T 团队` / `Ctrl+G 挡位`），没有照抄
  设计源的 `Ctrl+T 工具` / `/ 切换命令`——设计稿是演示页，终端里键位必须与
  实际行为一致。帮助（`Ctrl+K`）与退出（`Ctrl+C`）属基础入口，不再常驻提示；
  `Ctrl+C` 的语义不变：`action_quit` 本就先取消进行中的流再退出，再按一次才真正退出。
- 代码块右上角只有语言名，没有设计稿里的"复制"图标——终端里没有点击目标，
  画一个按不动的按钮比不画更容易误导。
- 工具行的摘要列是参数（`src/**/*.py`），不是设计稿里的自然语言描述
  （`扫描项目文件结构`）：`ToolEvent` 里没有模型给工具写的一句话说明，
  硬造一个只能靠猜。
- 流式动画开关只作用于终端版；`stream_animation` 是应用级偏好，
  桌面端设置窗没有 UI 入口，只在保存时原样带回。

**预览脚本**：

```bash
.venv/Scripts/python scripts/preview_tui.py .codepulse/ui-preview/tui.svg 110 34
# SVG → PNG（无头 Edge 截图，含 CJK 字体回退补丁，并裁掉 Textual 自带的
# macOS 样式标题栏）：
.venv/Scripts/python scripts/svg2png.py tui.svg
# 两个脚本都只做渲染，不发任何网络请求
```
