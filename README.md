<div align="center">

# CodePulse

**面向研究、创作、文档处理、本机任务与软件开发的通用 AI Agent 工作台**

Desktop Workbench & Terminal TUI · 显式授权链 · 文件检查点 · MCP & 多 Agent 协作

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-2EA44F)](LICENSE)
[![Desktop: PySide6](https://img.shields.io/badge/Desktop-PySide6-41CD52)](#双端工作台)
[![Terminal: Textual](https://img.shields.io/badge/Terminal-Textual-1F2937)](#双端工作台)
[![MCP Ready](https://img.shields.io/badge/Protocol-MCP-111827)](#扩展与协作)

[核心能力](#核心能力) · [双端工作台](#双端工作台) · [快速开始](#快速开始) · [授权与安全边界](#授权与安全边界) · [扩展与协作](#扩展与协作) · [文档导航](#文档导航)

</div>

---

## CodePulse 是什么

CodePulse 是一个运行在本地电脑上的通用 Agent 工作台。你只需要给出目标，它会在明确的权限边界内自主读取材料、检索信息、编写脚本、修改代码或执行本机命令，并交付可验证的成果。

与单纯面向代码仓库的终端助手不同，CodePulse 的默认工作区可以是任何本地目录（不要求是 Git 仓库）：既能处理日常文档与数据任务，也保留完整的软件工程、版本管理与多 Agent 协作链路。

### 核心能力

| 场景方向 | 实际能力与工具链 | 适用说明 |
| --- | --- | --- |
| **文档与研究** | 解析 PDF / Word（`.docx`）/ Excel（`.xlsx` `.xlsm` `.xls`），可选扫描件本地 OCR 与免密钥 `web_search` / `web_fetch` | 保留来源与日期，提取文本受上限约束 |
| **创作与数据分析** | 表格公式核算、`validate_file` 格式校验、Python 数据处理脚本、图片识别与外部图/视频生成服务接入 | 图片识别需选用声明了视觉能力的模型 |
| **软件开发** | 代码调查、多文件精确编辑、16 个结构化 Git 工具、内置 `terminal_screenshot` 捕获真实终端画面 | 每轮消息自动创建检查点，支持 `/rewind` 回滚 |
| **自动化与调度** | 基于可选 Playwright 的 `browser` / `browser_snapshot` 网页操作，以及支持单次 / Cron 的持久化后台定时任务 | 关窗后可继续按计划运行并发送系统通知 |

---

## 双端工作台

桌面端与终端 TUI 共用同一套工具运行时、模型配置、记忆文件与权限规则引擎，但**会话存档按客户端分域存放**，互不干扰。

<table>
<tr>
<td width="50%" valign="top">

### 桌面客户端（PySide6）

- **三栏工作台**：左侧管理项目、会话与草稿，中间专注对话，右侧按需展开代码/文件/图片预览与实时 diff（`Ctrl+B`）。
- **轻量交互组件**：`ask_user` 提问卡在输入框上方原地生长不挤占排版；长驻命令自动收拢为后台任务胶囊。
- **即改即存与主题**：白色 / 黑色双主题与壁纸毛玻璃层，所有设置项实时生效，异常时保留原值并说明原因。
- **克制的权限入口**：仅提供「默认权限 / 完全访问」两档开关，橙色警示仅留给「完全访问」。

</td>
<td width="50%" valign="top">

### 终端 TUI（Textual）

- **单行原地更新时间线**：工具调用挂在竖向 thread 线上原地刷新状态与耗时，失败结果自动折叠展示，单色终端亦可凭借字符标记读懂状态：

```text
⠹ Thinking...  12s
  │  ⌕ search        src/**/*.py        ✓ 2.3s
  │  ▤ read          package.json       ✓ 0.8s
  │  ▸ find          src/               ✓ 1.1s
  │  ⌕ search        PermissionEngine   ⠹ 0.6s  ....
```

- **全键盘操作流**：`Shift+Tab` 循环四档权限，`Ctrl+G` 切换三档输出深度，`Ctrl+P` / `/paste` 直接粘贴剪贴板截图。

</td>
</tr>
</table>

---

## 快速开始

### 1. 安装依赖

```bash
uv sync --locked
```

在仓库根目录运行，uv 会创建项目虚拟环境，默认包含桌面端和终端端。

只使用终端或无界面模式时，可以用 `uv sync --locked --no-group desktop` 跳过 Qt。后续同步或使用 `uv run` 时也要保留 `--no-group desktop`。要恢复桌面端，重新运行 `uv sync --locked` 即可。

通过 pip 从源码安装时，`pip install ".[desktop]"` 包含桌面端，`pip install .` 只安装核心和终端依赖。测试、发布和完整安装扩展都会带上桌面依赖。

基础安装和标准桌面安装包不保证包含浏览器、Chromium 或 OCR。源码版可一次安装两项扩展，日后执行 `uv sync` 时需保留对应的扩展参数。

```bash
uv sync --locked --extra browser --extra ocr
uv run --no-sync python -m playwright install chromium
```

设置的工具页显示本机依赖检查结果。浏览器首次启动时还会检查 Chromium 是否可用。

会话历史默认不过期。桌面未发送草稿在本次运行期间随会话保留，关闭应用前请另存重要草稿。启用自动检查点后，只有快照成功且文件已纳入跟踪时才能恢复对应内容。外部服务操作和任意终端命令的副作用无法通过回滚撤销。

终端会话可在项目根目录执行 `codepulse sessions archive --days 90` 预览。确认其他终端已退出后，加 `--apply` 移入本项目的 `.codepulse/sessions/.expired/`。用 `codepulse sessions restore 会话ID` 恢复。带检查点、自定义标题或近期活动的会话会保留。

### 2. 配置模型

已预置 **Anthropic、OpenAI、DeepSeek、Moonshot、通义千问、智谱、硅基流动、OpenRouter、Gemini、Ollama** 及常见自托管兼容端点（vLLM、SGLang、LM Studio 等）的协议与上下文参数。

在 `.codepulse/config.yaml` 中写入最少两行即可使用（或启动桌面端后在 **设置 → 模型** 中填写并测试连接）：

```yaml
providers:
  - use: deepseek            # 自动补齐协议、base_url 与环境变量 DEEPSEEK_API_KEY
    model: deepseek-flash
```

### 3. 启动工作台

- **桌面端**：双击根目录下的 [`start_codepulse_desktop.bat`](start_codepulse_desktop.bat)
- **终端端**：

```bash
.venv/Scripts/python -m codepulse
```

---

## 授权与安全边界

CodePulse 的设计重心不止在于“Agent 能做什么”，更在于**这一步由谁批准、以什么身份执行、出问题能追溯到哪一层**。

### 三层判定链

每一次工具调用均按固定顺序经过三层过滤，且**任务范围层优先于权限档位层**——例如在「把 PDF 整理成摘要」的任务中，即使切换到「完全访问」，也不会放宽对无关源码目录的修改权限：

```mermaid
flowchart LR
    A["工具调用请求"] --> B["1. 规则层<br/>allow / deny 显式匹配"]
    B --> C["2. 本轮任务范围<br/>依本轮意图收敛可触及边界"]
    C --> D["3. 权限档位<br/>决定是否向用户弹窗确认"]
    D --> E["执行 / 拒绝"]
```

### 四档权限模式

| 档位 | 读取 / 搜索 | 写入 / 编辑 | 命令执行 | 可用端 |
| --- | :---: | :---: | :---: | :---: |
| `default` 默认权限 | 自动允许 | 需确认 | 需确认 | 桌面 / 终端 / 定时任务 |
| `acceptEdits` 帮我批准 / 允许编辑 | 自动允许 | 自动允许 | 需确认（项目测试/构建等任务自动允许） | 终端 / 定时任务 |
| `plan` 规划模式 | 自动允许 | 仅允许 `.codepulse/plans/` | 拒绝 | 桌面 / 终端 |
| `bypassPermissions` 完全访问 | 自动允许 | 自动允许 | 自动允许 | 桌面 / 终端 / 定时任务 |

> 桌面对话仅提供 `default` 与 `bypassPermissions`（及规划模式开关），历史配置或 `/permission mode acceptEdits` 会安全降级为 `default` 并明确提示；定时任务与终端保留 `acceptEdits`，用于在无需开放任意命令的前提下自动完成项目内文件编辑与构建检查。

> [!IMPORTANT]
> **必须知晓的真实边界**：
> 1. **命令与文件权限**　内置文件工具在应用层检查路径。启用系统命令沙箱时，`run` 会在 Windows 上限制进程树、资源和剪贴板访问，仍可按当前账号权限读写文件和联网。Linux 使用 bubblewrap，macOS 使用 sandbox-exec，限制可见路径和网络。启用后若无法建立所需限制，命令会报错退出。需要执行不可信代码时，请使用独立的隔离环境。
> 2. **规则与配置可信度**：任意层 `deny` 优先于 `allow`；仓库随附的项目级规则与端点变更需用户确认后才会生效；旧配置无法解析时会显式说明降级原因与修改位置，绝不静默回退。
> 3. **本地明文落盘**：会话正文与工具输出以明文保存在本地工作区（放在网盘同步目录时将随目录同步）；凭据仅在模型请求、子进程与输出侧做屏蔽处理。
>
> **项目模型**　首次打开项目或连接配置变化时，未经确认的项目模型只在「设置 → 模型」中显示名称和型号。请核对并保存该连接的服务、协议、地址和凭据后再使用。仅改型号或保存另一条连接不会启用它。项目中的图片服务、视频服务另行确认。
>
> **设置页凭据**　网页设置面板更换模型连接的主机、端口、网络协议或模型协议后，需要重新填写密钥。MCP 服务的请求头和环境变量只显示字段名和遮盖符号。保留遮盖符号并保持服务地址或命令不变即可沿用原值。项目 MCP 服务的连接或命令发生变化后，需要单独确认信任。
>
> **隔离工作树**　Windows 上的隔离 Worktree 会拒绝直接运行命令。其他平台关闭系统命令沙箱时也会拒绝。隔离任务仍可使用受限文件工具，不能调用 MCP、技能脚本和终端截图工具，也不能交付工作树外的文件。
>
> **Windows 命令沙箱**　启用时前后台命令都必须使用受限令牌，并在执行前加入作业对象。旧的 `CODEPULSE_OS_SANDBOX=job_only` 和 `job-only` 现在也使用这两项保护。普通会话的命令仍可按账号权限访问文件和网络。
>
> 另见 [安全基线与能力边界](docs/security-baseline.md)、[权限模式](docs/permission-modes.md) 和 [桌面安装包签名](docs/release-signing.md)。

---

## 扩展与协作

CodePulse 在核心对话循环之外提供可组合的记忆、压缩与扩展机制：

- **上下文压缩与回退**：超 64,000 字符的工具输出先落盘再返回预览；接近窗口上限时自动生成九部分结构化摘要，并将完整对话归档至 `compactions/`；每轮消息前记录检查点，随时通过 `/rewind` 恢复代码或对话。
- **项目指令和长期记忆**　项目根目录及 `.codepulse/` 下的 `CODEPULSE.md`、`AGENTS.md` 和项目记忆索引经确认后才自动加入系统提示。桌面端和终端都可以用 `/memory review` 查看，`/memory trust` 确认，`/memory revoke` 撤销。展开 `@include` 后的指令或记忆索引发生变化时，对应部分需要重新确认。全局配置单独加载，撤销授权不会清除历史消息。
- **记忆有效期**　默认长期保留。需要限时保留的笔记可在文件头设置带时区的 `expires_at`，例如 `2027-06-01T00:00:00+08:00`。手工编辑后运行 `/memory rebuild`。过期笔记不再参与自动提示和提炼，原文件保留到你运行 `/memory prune` 并确认删除。
- **Skill 工作流**　通过 `SKILL.md` 和 YAML 文件头定义可复用工作流。已授权的项目 Skill 更改正文或配置后需要重新确认。`inline` 技能可通过 `load_skill` 加载。`fork` 技能需通过对应的斜杠命令独立执行，子任务限时 5 分钟，只能使用 `allowed_tools` 列出的工具。省略或留空时不提供工具，需要读取文件时可写 `allowed_tools: [read, search, find]`。
- **事件 Hook**：在 `.codepulse/hooks.yaml` 中编排「事件 + 条件 + 动作」，覆盖会话、轮次、工具、上下文与通知等 11 类生命周期事件。
- **SubAgent 与 Agent Teams**　支持任务委派、点对点邮箱、计划审批与 Git Worktree 隔离。共享任务由负责人分派或转派，队员可认领未分配任务，更新自己的任务。前置任务没有完成时，后续任务不能启动。后续任务已启动时，先将它退回待办才能撤回前置任务的完成状态。
- **MCP 连接器**：原生兼容本地 `stdio` 与远程 `Streamable HTTP`，工具以 `mcp__<server>__<tool>` 接入统一权限控制，桌面端支持就地搜索、启停与配置管理。

---

## 开发者说明

<details>
<summary><b>目录布局、回归测试与 CI 质量门禁</b></summary>

### 目录概览
- `src/codepulse/`：核心运行时与 CLI/TUI；`codepulse.command` 独立于界面框架，统一注册本地查询、界面动作与提示词命令。
- `src/codepulse/desktop/`：按 `shell` / `chat` / `settings` / `workspace` / `theme` / `plugins` / `automation` 七个职责组拆分，组合根为 `desktop_glass.py`（详见 [桌面端模块布局](docs/desktop-layout.md)）。
- `tests/`、`docs/`、`scripts/`：离线测试集、设计与审计文档、质量门禁脚本。

### 运行回归测试

CI 在 Windows 上分别运行核心和桌面回归组。另设 `portable` 任务，在 macOS 和 Linux 上检查压缩归档、模型流式响应、工具调度和文件链接处理。这个任务不覆盖图形桌面、系统密钥库或安装包。

```bash
.venv/Scripts/python scripts/run_regressions.py --group core      # 纯逻辑测试
.venv/Scripts/python scripts/run_regressions.py --group desktop   # Qt 桌面测试（独立进程隔离）
```

> 已知本机环境相关用例（与代码逻辑无关，例如依赖管理员符号链接权限或高并发文件锁时序）：`test_permission.py::test_path_sandbox_resolves_symlink_and_new_children`、`test_worktree.py::test_setup_symlinks_large_dirs`、`test_team.py::test_mailbox_concurrent_send_and_consume`（另可使用 `-m "not env_sensitive"` 跳过标有 `@pytest.mark.env_sensitive` 的环境敏感用例）。`smoke_tui.py` 会真实请求模型并消耗 token。

### 质量门禁（`gates`）

两道门禁基于当前存量基线（`scripts/type-baseline.json`、`scripts/coverage-baseline.json`）执行「只许不变差」检查：

```bash
.venv/Scripts/python scripts/check_types.py       # mypy --strict，检查范围见 pyproject.toml 中的 [tool.mypy].files
.venv/Scripts/python scripts/check_coverage.py    # 非 Qt 模块覆盖率基线检查（容差 0.05%，单模块超时 300s）
```

### 参考出处与局限
关于授权分层、上下文压缩、Skill / Hook 与子 Agent 等机制的外部参考来源、本地落点及未解决边界（如 shell 与外部 MCP 修改不进检查点），统一记录在 [审计报告](docs/audit-2026-10-22/report.md)。

</details>

---

## 文档导航

<details>
<summary><b>查看精选 23 篇设计与使用文档（docs/ 共 67 篇）</b></summary>

| 分类 | 文档 | 说明 |
| --- | --- | --- |
| **入门与设计** | [设计语言与命名约定](docs/design-language.md) | 授权三层、四档语义、双端差异与文案规范 |
| | [使用手册](docs/usage.md) | 桌面端与终端的界面细节、快捷键与命令大全 |
| | [通用 Agent](docs/general-agent.md) | 通用任务能力清单、读取限制与验收标准 |
| | [会话与项目运行时](docs/session-architecture.md) | 会话与项目职责划分、存储分域与加载性能 |
| **安全与权限** | [权限模式](docs/permission-modes.md) | 模式对比、规则语法、命令链放行与授权卡片 |
| | [安全基线与能力边界](docs/security-baseline.md) | 凭据四道出口、明文落盘范围与四道信任门 |
| | [安全链路（维护者）](docs/security-chain.md) | 四条安全链路的联动接口与验收命令 |
| **运行时与能力** | [运行时说明](docs/inference-runtime.md) | 请求预算、工具并发、前缀复用与性能记录 |
| | [上下文压缩策略](docs/context-compaction-strategy.md) | 九部分摘要取舍与归档格式 |
| | [浏览器与定时调度](docs/automation.md) | Playwright 控制、Cron / 间隔调度与后台运行 |
| | [Git 版本管理](docs/git-tools.md) | 桌面 Git 工作区、16 个 Agent 工具与凭据处理 |
| | [终端运行截图](docs/terminal-screenshot.md) | Windows 桌面 `terminal_screenshot` 用法与限制 |
| | [课程作业与文档校验](docs/homework-documents.md) | 文档读取、整页渲染引擎安装与成果验收 |
| | [网站设计与视觉验收](docs/frontend-quality.md) | 前端 Skill、分区域截图与独立视觉审查 |
| | [远端图片生成](docs/comfyui-image-generation.md) / [视频生成](docs/comfyui-video-generation.md) | ComfyUI 地址配置与工作流自动读取 |
| **界面与架构审计** | [桌面主题与外观设置](docs/theme-settings.md) | 偏好来源、预览 / 保存 / 回滚机制 |
| | [终端界面改版](docs/terminal-ui-redesign.md) / [桌面端重设计](docs/desktop-redesign-2026-10.md) | 双端界面演进动因与设计取舍 |
| | [桌面端模块布局](docs/desktop-layout.md) | 七大职责分组、绝对导入约定与目录锚点 |
| | [终端与核心接口边界](docs/ui-core-boundary.md) | UI 层与核心运行时解耦边界 |
| | [桌面端 UI 组件审计](docs/ui-component-audit.md) | 桌面端组件规范与一致性检查 |
| | [双端功能同步审计](docs/terminal-parity.md) | 桌面端与终端功能对齐状态 |
| | [审计报告](docs/audit-2026-10-22/report.md) | 外部实现参考出处与已知能力边界 |

</details>
