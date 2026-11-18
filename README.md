# CodePulse

一个跑在自己电脑上的 Agent 工作台。你给它一个目标，它读文件、查资料、改代码、跑命令、
交付成果——每一步的授权边界都写在明面上。

两端：桌面工作台与终端客户端。共用运行时、配置与权限规则，会话记录分开存放。

## 为什么是现在这个样子

同类工具大多把重点放在"能做什么"。CodePulse 反复打磨的是另一半：**这一步谁批准、
以什么身份执行、出问题能追到哪一层**。所以这里有三个不太一样的选择：

- **授权分三层**（规则 → 本轮任务范围 → 档位），并且范围层优先于档位层。完全访问只
  放宽确认次数，不放宽"这一轮该干什么"。
- **桌面端只摆两档**（默认 / 完全访问），终端四档循环。需要一个要看说明才敢用的档位，
  就不该做成常驻开关。
- **降级必须说出口**。读不懂的旧配置不会静默变成默认值，界面会讲清原因和改回去的位置。

取舍的理由与命名约定在 [设计语言](docs/design-language.md)。

## 快速开始

```bash
uv pip install -e . --python .venv/Scripts/python.exe   # 安装依赖（已装过可跳过）
# 编辑 .codepulse/config.yaml，写上 provider 与模型名（详见「模型配置」）
.venv/Scripts/python -m codepulse                       # 启动
```

桌面端双击 `start_codepulse_desktop.bat`。启动后直接说要做什么，例如「把这份 PDF
整理成摘要」「分析销售表并生成汇总文件」「修复这个项目的问题」；日常任务用默认工作区
即可，不要求是 Git 仓库。能力范围见 [通用 Agent](docs/general-agent.md)。

## 两端形态

- **终端 TUI**：跑在 Windows Terminal / CMD / PowerShell / PyCharm 内置终端里，深色
  主调；工具调用挂在竖向时间线上原地更新，单色终端下靠 `✓ / ✗ / ⊘` 也能读懂状态。
  Shift+Tab 循环四档权限。
- **桌面客户端**：三栏工作台，白色 / 黑色双主题；会话、项目、附件、右侧预览、变更汇总
  与一键撤销齐全。权限是一个开关加一张授权卡片，橙色只留给「完全访问」这一档。

两端共用配置、权限与工具运行时，**会话记录按客户端分开保存**。界面细节、快捷键与命令
清单见 [使用手册](docs/usage.md)。

## 模型配置

图片识别需选择支持视觉输入的模型；图片与视频生成需连接对应的生成服务。具体能力与接入
条件见 [能力说明](docs/general-agent.md)。

内置 Anthropic、OpenAI、DeepSeek、Moonshot、通义千问、智谱、硅基流动、OpenRouter、
Gemini、Ollama，以及通用的自托管 / OpenAI 兼容端点（vLLM、SGLang、LM Studio 等），
协议、端点、密钥环境变量、上下文窗口与能力均已预置：

```yaml
providers:
  - use: deepseek            # 协议、base_url、DEEPSEEK_API_KEY 全部自动补齐
    model: deepseek-flash
```

- `use:` 写错会列出全部可用项；目录没收录的服务可用完整写法接入（`name` + `protocol` +
  `base_url` + `api_key` + `model`）。
- 能力解析顺序为**显式声明 > 目录预设 > 协议默认**；`temperature`、`top_p`、`timeout`、
  `headers`、`params` 均可配置，细节见 [运行时说明](docs/inference-runtime.md)。
- 桌面端在**设置 → 模型**里选服务商、填 Key、先测后存；保存只替换 `providers` 段，
  其余配置原样保留。

## 工具与授权

需要真实命令运行画面时，Windows 桌面可使用内置 `terminal_screenshot` 执行命令并截取
独立终端，返回图片和实际退出码。用法与限制见 [终端运行截图](docs/terminal-screenshot.md)。

Git 版本管理支持真实的暂存、提交、分支和远端同步：桌面「变更 → Git 工作区」提供操作
入口，Agent 也可调用 16 个结构化 Git 工具。用法见 [Git 版本管理](docs/git-tools.md)。

常用可开关工具：`read`、`read_image`、`generate_image`、`generate_video`、`write`、
`edit`、`run`、`terminal_screenshot`、`find`、`search`、`web_search`、`web_fetch`、
`get_weather`，另有结构化澄清工具 `ask_user`。模型按「请求工具 → 执行 → 带结果续答」
循环，同轮只读工具并发，写入与命令按序执行。`web_search` 与 `get_weather` 开箱即用，
无需密钥。

四档权限（终端可循环，桌面对外只暴露第一与第四档）：

| 档位 | 读取 / 搜索 | 写入 / 编辑 | 命令 |
| --- | --- | --- | --- |
| default 默认权限 | 允许 | 确认 | 确认 |
| acceptEdits 帮我批准 | 允许 | 允许 | 确认 |
| plan 规划 | 允许 | 拒绝普通文件（规划文件例外） | 拒绝 |
| bypassPermissions 完全访问 | 允许 | 允许 | 允许 |

任意层 deny 优先于 allow；规则文件三层叠加，项目级的放行规则需用户确认后才生效。
**这是应用内的边界检查，没有操作系统级沙箱**——获准运行的脚本与子进程仍具备当前用户
的系统权限。规则语法、命令链放行与命令超时见 [权限模式](docs/permission-modes.md)。

## 上下文与记忆

- **压缩**：工具结果超过 50,000 字节先落盘、只发预览；接近窗口上限时生成九部分摘要，
  保留最近文件快照与工具配对，摘要前的完整历史归档到 `compactions/`。
- **记忆**：按 `CODEPULSE.md`（项目根 → `.codepulse/` → 用户目录）加载约定，支持
  `@include`；长期笔记由后台模型提取，系统提示只注入索引。
- **回退**：每轮消息前创建检查点，`/rewind` 可恢复代码、对话或两者。

## 扩展机制

- **Skill**：`SKILL.md` + YAML frontmatter，内置 / 用户级 / 项目级三层扫描，自动注册为
  斜杠命令；支持 `inline` 与隔离运行的 `fork`。
- **Hook**：`.codepulse/hooks.yaml` 写「事件 + 条件 + 动作」，11 个事件覆盖会话、轮次、
  消息、工具、上下文与通知。
- **SubAgent**：主 Agent 通过 `Agent` 工具委派，子 Agent 有独立对话与权限边界，结果
  回流不污染主对话。
- **Agent Teams**：长期队员、共享任务依赖、点对点邮箱与广播、计划审批，并行改代码可接
  Worktree 隔离。
- **MCP**：本地 stdio 与远程 Streamable HTTP，工具以 `mcp__<server>__<tool>` 注册并
  沿用统一权限入口。桌面「添加 › 连接器」就地管理：搜索、启用/停用、改配置、删除，
  停用项留在配置里但不进入任何连接路径。

## 测试

```bash
.venv/Scripts/python scripts/run_regressions.py --group core      # 纯逻辑测试
.venv/Scripts/python scripts/run_regressions.py --group desktop   # Qt 测试
```

桌面 UI 测试必须与其余测试分开跑：同一进程里多次建窗 / 销毁会触发 PySide6 内存损坏。
分组由 `scripts/run_regressions.py` 按测试模块是否 `import PySide6` 自动判定，每个模块
单独进程。`smoke_tui.py` 会真实调用 provider，消耗 token。

本机已知的环境相关失败（与代码无关）：`test_permission.py::test_path_sandbox_resolves_symlink_and_new_children`、
`test_worktree.py::test_setup_symlinks_large_dirs`、`test_team.py::test_mailbox_concurrent_send_and_consume`。

### 质量门禁

除回归用例外，还有两道按「只许不变差」判定的门禁，CI 里由 `gates` 作业执行：

```bash
.venv/Scripts/python scripts/check_types.py       # mypy --strict，四个核心包
.venv/Scripts/python scripts/check_coverage.py    # 覆盖率基线，只要求不下降
```

两者的基线文件（`scripts/type-baseline.json`、`scripts/coverage-baseline.json`）记录的
是**当前存量**，门禁只在数字变差时失败，因此不会因为"历史欠账"在第一天就红。类型门禁
只覆盖 `agent/`、`tool/`、`permission/`、`compact/` 四个包：桌面端 Qt 属性在运行时拼装，
strict 只会产出噪音。存量确实变少时跑一次 `--update` 收紧基线；变多时先修问题，不要把
基线放宽。

覆盖率门禁按 `scripts/run_regressions.py` 的分组只取非 Qt 那一半，逐模块
`coverage run --parallel-mode` 后合并——套件依赖进程隔离，单进程跑不了。容差 0.05 个
百分点。每个模块有 300 秒超时，超时会点名是哪个模块挂住。

## 项目结构

运行代码在 `src/codepulse/`，离线测试在 `tests/`，设计与审计文档在 `docs/`。命令框架
`codepulse.command` 不依赖 Textual，本地查询、界面动作、提示词三类命令共用同一注册中心。

桌面端在 `src/codepulse/desktop/`，按职责分成 `shell` / `chat` / `settings` /
`workspace` / `theme` / `automation` 六组，组合根是 `desktop_glass.py`。分组规则与目录
锚点见 [桌面端模块布局](docs/desktop-layout.md)。

## 出处与边界

授权分层、档位概念、上下文压缩、Skill / Hook / 子 Agent 这些机制都不是本项目首创。
[审计报告](docs/audit-2026-10-22/report.md) 里逐条记了参考过哪些实现、借鉴了哪一部分、
CodePulse 的落点在哪、以及哪些边界对方同样没有解决（例如 shell 与外部 MCP 的修改不进
检查点）。

边界同样写在明面上：路径检查不是操作系统沙箱；会话正文与工具输出是明文落盘，项目放在
同步盘就会同步出去；凭据只做输出侧屏蔽，不做加载期硬失败。完整清单见
[安全基线与能力边界](docs/security-baseline.md)。

## 文档

- [设计语言与命名约定](docs/design-language.md)：授权三层、四档语义、为什么桌面只有两档、命名与文案约定。
- [使用手册](docs/usage.md)：终端与桌面两端的界面行为、快捷键与命令清单。
- [权限模式](docs/permission-modes.md)：模式对比、规则文件、匹配语法与授权卡片。
- [安全基线与能力边界](docs/security-baseline.md)：凭据的四道出口、明文落盘范围、四道信任门与"确认框才是最后一道门"。
- [安全链路（维护者）](docs/security-chain.md)：四条链路的范围、联动接口、依赖关系与验收命令。
- [运行时说明](docs/inference-runtime.md)：请求预算、工具并发、前缀复用与分阶段性能记录。
- [上下文压缩策略](docs/context-compaction-strategy.md)：九部分摘要的取舍与归档格式。
- [浏览器与定时调度](docs/automation.md)：Playwright 控制、一次性 / 间隔 / cron 任务与后台运行。
- [课程作业与文档校验](docs/homework-documents.md)：文档读取、整页渲染引擎安装与成果验收。
- [通用 Agent](docs/general-agent.md)：能力范围与验收说明。
- [网站设计与视觉验收](docs/frontend-quality.md)：前端 Skill、分区域截图与独立视觉模型审查。
- [会话与项目运行时](docs/session-architecture.md)：会话与项目的职责划分、存储规则与切换路径。
- [桌面主题与外观设置](docs/theme-settings.md)：偏好来源、预览 / 保存 / 恢复与失败回滚。
- [Git 版本管理](docs/git-tools.md)：桌面操作、Agent 工具、凭据与真实仓库验证。
- [终端界面改版](docs/terminal-ui-redesign.md) / [桌面端重设计](docs/desktop-redesign-2026-10.md)：两端设计动因与取舍。
- [连接另一台电脑生成图片](docs/comfyui-image-generation.md) / [生成视频](docs/comfyui-video-generation.md)：沿用 ComfyUI 地址，自动读取工作流。
- [桌面端模块布局](docs/desktop-layout.md)：分组判据、绝对导入约定与目录锚点。
- [终端界面与核心功能的接口边界](docs/ui-core-boundary.md)、[桌面端 UI 组件审计](docs/ui-component-audit.md)、[双端功能同步审计](docs/terminal-parity.md)。
