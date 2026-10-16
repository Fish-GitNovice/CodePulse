# CodePulse

Claude Code 风格的 AI 编程 Agent：连续工具调用循环、多模型接入、权限引擎与可扩展机制，同一套运行时同时驱动终端 TUI 与桌面客户端。

- **双端运行**：终端 TUI + 银白色液态玻璃风桌面客户端，共享会话、配置、权限与工具运行时
- **连续 Agent Loop**：请求工具 → 执行 → 带结果续答；同轮只读工具并发，默认上限 25 轮
- **多模型接入**：内置 provider 目录两行配置即可用，能力声明与参数控制面补齐细节
- **可扩展机制**：Skill / Hook / SubAgent / Agent Teams / MCP
- **上下文管理**：工具结果自动落盘 + 九部分摘要压缩 + 检查点回退（`/rewind`）
- **安全边界**：四种权限模式、分层规则文件、危险命令黑名单、项目路径限制

## 快速开始

```bash
# 1. 安装依赖（已装过可跳过）
uv pip install -e . --python .venv/Scripts/python.exe

# 2. 配置：编辑 .codepulse/config.yaml，写 `use: <内置 provider>` + 模型名
# 3. 启动（Git Bash）
.venv/Scripts/python -m codepulse
```

也可以先激活虚拟环境再运行：`source .venv/Scripts/activate && codepulse`。
Windows 桌面版：双击 `start_codepulse_desktop.bat`，或点桌面上的 **CodePulse 客户端** 快捷方式。

## 桌面客户端

- **启动**：`start_codepulse_desktop.bat`、桌面上的 **CodePulse 客户端** 快捷方式，或 `.venv/Scripts/pythonw.exe -c "from codepulse.desktop_glass import main; main()"`。
- **外观**：银白色液态玻璃界面，Windows 原生背景模糊会透出窗口后方颜色；「设置 → 外观」可选择本地图片作为壁纸（拖动、缩放，图片复制到本机 `.codepulse/desktop-backgrounds`，也可恢复透明），玻璃与用户气泡的不透明度、正文字号与字体可即时预览（默认玻璃 40%、气泡 50%，透明度只作用于背景）；随系统 DPI 缩放，窗口位置与大小会记住。
- **对话**：流式回复、Markdown 渲染（代码块用 Consolas），模型输出的单个换行保留；等待模型时显示经过秒数，75 秒无数据自动结束等待并提示。
- **模型与权限下拉**：输入框底部用玻璃菜单切换当前模型和权限三档——**请求批准**（写入与命令按规则询问）、**帮我批准**（自动允许写入、命令仍需确认）、**完全访问权限**（全部自动，不再对项目外路径与 MCP 工具逐个确认）；三档均接入权限引擎，生成期间锁定。
- **上下文圆环**：模型名左侧显示当前上下文占窗口比例（超过自动压缩阈值的 80% 变琥珀色、达到阈值变红），悬停显示单行气泡，例如 `44.0% · 132.1K / 300.0K 上下文已使用`，小三角对准圆环，移开自动关闭。
- **会话**：新建 / 恢复 / 停止生成 / 更换工作目录；右侧「最近」可搜索，右键重命名、导出 Markdown 或 JSON、删除；与终端共用 `SessionController`，统一写入 JSONL，旧 JSON 历史在续聊时迁移且保留原文件。
- **项目**：左侧「项目」旁 **＋** 追加文件夹（重复路径不会重复添加），点击名称切换；最近会话与未发送草稿按项目分别恢复，重开客户端后保留，历史存放在各项目自己的 `.codepulse/sessions`；切换前无法保存时会留在原项目并显示原因。
- **附件**：**＋** 菜单含文件、目标、计划与反馈；文本单文件 ≤ 96 KB、最多 4 个、总量 ≤ 192 KB；图片 ≤ 4 张、源文件 ≤ 20 MB 与 4000 万像素、最长边自动缩至 2048 像素、转换后 ≤ 5 MB（动画取第一帧）；支持拖入与 **Ctrl+V** 粘贴截图，随会话保存，恢复 / 编辑 / 重试仍可用，并以真实视觉输入发送（模型需支持图片）。目标按工作文件夹保存在本机；计划模式限制为只读调查与制定方案；反馈作为当前会话消息发送给模型。
- **置顶摘要卡**：右上角**切换置顶摘要**展开白色摘要卡，显示文件增删行数、子 Agent 状态与来源附件；点击变更查看相对最早保留检查点的差异，点击子 Agent 看任务详情，来源可预览 / 添加 / 查看全部；置顶状态会记住，宽窗靠右、窄窗浮在右上角。
- **过程与变更**：工具记录含计时、状态、命令输出与退出码、编辑行数增减（`+3 -1`），回复结束自动折叠；改过文件的回合补一张变更汇总卡（`已编辑 N 个文件 +A -D`，以本轮开始前的检查点为基准），支持查看统一 diff 与一键撤销（同 `/rewind`，先确认）。
- **失败恢复**：请求失败后提供**重试**与**继续任务**，主动停止后提供**继续任务**；保留原问题、附件与已完成工具结果，可先切换模型再恢复；无法确认结果的步骤会先核对文件状态；未发送的草稿与附件保留。
- **设置中心**：`/settings` 或空输入框按 **←** 打开（常规 / 外观 / 工具），保存与取消常驻可见；模型、工具权限、启用的内置工具、最大工具轮数、用量与耗时显示等偏好写入 `.codepulse/settings.yaml`，桌面与终端共用、立即生效并作用于每一轮请求（API key 仍只从 `config.yaml` 或环境变量读取）。
- **共享运行时**：CODEPULSE.md 指令、记忆索引、Hook、文件检查点、Skill、子 Agent、MCP 全部可用；每轮消息前创建检查点，`/rewind` 可回滚项目代码；团队与 Worktree 仅终端版。
- **性能**：打开历史会话首屏只渲染最近一批消息（约 48 条 / 60000 字符），更早的用对话顶部的**加载更早消息**（终端 `Ctrl+O` / 点击顶部提示行）分页；单条超长正文、思考与工具输出先给预览，展开再看全文；档案 ≥ 4 MiB 或首屏工作量超预算时转到工作线程，界面不卡。职责划分与存储规则见 [会话与项目运行时](docs/session-architecture.md)。

## 模型配置

内置 provider 目录收录 Anthropic、OpenAI、DeepSeek、Moonshot、通义千问、智谱、硅基流动、OpenRouter、Gemini、Ollama，预置**协议 / 端点 / 密钥环境变量 / 上下文窗口 / 能力**，两行即可接入：

```yaml
providers:
  - use: deepseek            # 协议、base_url、DEEPSEEK_API_KEY 全部自动补齐
    model: deepseek-chat
```

- `use:` 写错时会列出全部可用项；目录没收录的服务仍可用完整写法接入（`name` + `protocol` + `base_url` + `api_key` + `model`），老配置照常工作。
- **能力声明** `capabilities`：解析优先级为**显式声明 > 目录预设 > 协议默认**；声明里没有 `thinking` 的协议即使配置了也会被忽略并告警，而不是等 API 报错。
- **参数控制面**：`temperature` / `top_p` / `timeout` / `max_retries` / `headers`（支持 `${ENV}`）/ `params`（请求体透传）；思考轮次会自动略过 temperature 与 top_p。

**桌面端可视化接入**：**设置 → 模型**（空输入框按 **←**）选服务商 → 填 Key → **先测后存**。改动先落草稿，保存时**原子替换且只替换 `providers` 段**，MCP 与功能开关等其他配置原样保留；「测试连接」会真发一次最小请求（关闭思考、输出预算压到 32 token），失败按认证 / 限流 / 上游 / 网络 / 超时等给原因。设置页底部会显示将写入的完整路径。

<details>
<summary>可配置项与操作步骤</summary>

| 分组 | 字段 | 说明 |
| --- | --- | --- |
| 必填 | 模型名 | 下拉给候选，也可直接敲；以服务方模型列表为准 |
| 必填 | API Key | 支持 `sk-…` 直填或 `${ENV_VAR}` 从环境变量读；可点「显示」核对 |
| 必填（自定义接入） | 协议 | `openai-compat`（中转站通用）/ `openai`（Responses）/ `anthropic`（Messages） |
| 必填（自定义接入） | 接口地址 | 中转站一般要带 `/v1`；内置目录已预填 |
| 选填 | 显示名 | 只影响界面显示；留空用服务商名 |
| 高级 | 上下文窗口 | 留 0 按模型目录推断；中转站有限制时手填 |
| 高级 | 单轮输出上限 | 留 0 用默认 4096 |
| 高级 | 请求超时 / 采样温度 | 温度不勾「自定义」则用服务端默认 |
| 高级 | 开启扩展思考 | 协议不支持时自动忽略并打告警 |
| 高级 | 模型能力 | 默认「自动检测」（展示推断结果）；取消勾选可逐项钉死 |

1. **添加**：点「＋ 添加模型」，在列表里选服务商（条目上标了协议和是否要 Key），或选最后一条「自定义」。
2. **填参数**：内置服务商通常只差一个 Key；点「▸ 高级选项」展开数值与能力开关。
3. **测试连接**：真发一次最小请求，连接与 Key / 模型名 / 端点错误在这一步就能发现。
4. **保存 / 切换**：点「确定」才写盘；点「使用」或用输入框下方的模型下拉切换，圆环与上下文窗口立即对齐。
5. **改 / 删**：「编辑」带现有值打开表单，「删除」至少保留一条。

</details>

## 操作

- **Enter** 发送，**Alt+Enter** 换行；**/exit** 或 **Ctrl+C** 退出；配置多条 provider 时启动会出现方向键选择列表。
- 输入 `/` 显示命令补全（**↑/↓** 选择，**Enter/Tab** 执行，**Esc** 关闭并保留输入）；**↑/↓** 在输入区内回忆发送过的提示词。
- **/help** 命令清单；**/status** 模式、用量、工具、记忆、模型与目录；**/session** 会话 ID 与存档路径。
- **/clear** 开新会话（保留旧存档）；**/resume [id]** 恢复历史会话（别名 **/r**、**/history**、**/sessions**），列表支持搜索。
- **/review** 用隔离的审查 Skill 执行代码审查并回流结果；**/skill** 列出可用 Skill（内置 `commit`、`review`、`test` 自动注册为命令）。
- **/hooks** 按事件分组列出已加载的 Hook 与来源；**/agents** 列出子 Agent 角色；**/tasks** 列出后台任务，**/task info|cancel <id>** 查看或取消。
- **/mcp** 查看已连接的 MCP Server 与工具数量；**/memory** 列出记忆文件，**/memory list|rebuild** 查看或重建索引。
- **/compact** 手动生成上下文摘要（**Esc** 可取消）；**/rewind** 选择检查点，恢复代码、对话或两者。
- **/plan** 进入规划；**/do** 恢复默认权限并开始实施；**Shift+Tab** 循环切换权限模式；**/permission [mode …| reload]** 查看、切换或重载规则。
- 权限确认使用 **↑/↓、Enter** 或数字 **1/2/3**；**Esc** 拒绝当前操作，**Ctrl+C** 取消本轮。
- **/teams**（别名 **/team**）或 **Ctrl+T** 打开团队窗口（状态、工具调用、用量、Worktree 与退出）；**/worktree** 仅在终端版可用。
- **/settings** 或空输入框按 **←** 打开设置中心；偏好保存到 `.codepulse/settings.yaml`，只含 provider、界面与工具偏好，API key 仍只从 `config.yaml` 或环境变量读取。

## 工具与权限

默认注册 7 个工具：`read_file`、`read_image`、`write_file`、`edit_file`、`bash`、`glob`、`grep`。模型按「请求工具 → 执行 → 带结果续答」循环，同轮只读工具并发、写入和命令按序，直到模型结束、用户取消或达到工具轮上限（默认 25 轮，可在设置中调整）。工具结果统一带 `is_error` / `code` / `content`，文件与搜索有大小和数量上限，命令有超时和退出码。`read_image` 支持 PNG / JPEG / WebP / GIF，单张 ≤ 5 MiB。

| 模式 | 读取 / 搜索 | 写入 / 编辑 | 命令 |
| --- | --- | --- | --- |
| default | 允许 | 确认 | 确认 |
| acceptEdits | 允许 | 允许 | 确认 |
| plan | 允许 | 拒绝普通文件（规划文件例外） | 拒绝 |
| bypassPermissions | 允许 | 允许 | 允许 |

以上决策受危险命令黑名单、项目路径边界与 deny 规则约束。

- **规则文件**：`~/.codepulse/permissions.yaml`、`.codepulse/permissions.yaml`、`.codepulse/permissions.local.yaml`；默认模式按用户 → 项目 → 本地覆盖，`settings.yaml` 的 `permission_mode` 偏好优先；任意层 deny 优先于 allow。规则改动后 `/permission reload` 或重启生效。
- **匹配语法**：`Tool` 或 `Tool(pattern)`——Read/Write/Edit 匹配路径（`*` 不跨目录、`**` 可跨目录），Bash 匹配命令字符串，Glob/Grep 匹配搜索模式；还可写 `Bash(=git status)` 整串精确、`Bash(~^npm (install|test)$)` 正则、`Bash(!~^rm)` 反向（前缀写错只跳过该条并告警）。Read 的 deny 不会自动覆盖 Grep / Bash，需分别配置。手工规则支持通配符，确认面板生成的规则带 `match: exact`。
- **确认面板**：**本次允许**不留下授权；**始终允许**只保存精确命令或文件路径，不自动扩大成通配符。请求批准 / 帮我批准模式下，参数受限的只读命令（如 `git status`）可直接放行，运行测试、删除分支、重定向等仍需确认；`git diff` 只有带 `--no-ext-diff --no-textconv` 才自动允许。
- 路径检查覆盖符号链接、Windows 目录联接和新文件的父目录，搜索会跳过越界链接。这是应用内的文件边界与命令检查：**没有实现操作系统级进程沙箱**，获准运行的脚本与子进程仍具有当前用户的系统权限。

示例（`.codepulse/permissions.yaml`）：

```yaml
defaultMode: default
rules:
  - rule: Read(**/.env)
    effect: deny
  - rule: Write(src/**/*.py)
    effect: allow
  - rule: Bash(npm run build)
    effect: allow
```

## 上下文与记忆

**上下文压缩**分两层：

- 每轮发送前把超过 50,000 UTF-8 字节的工具结果保存到会话目录，只发送稳定预览；同一回合未替换结果超过 200,000 字节时继续从最大项开始落盘。落盘失败保留原文并允许下次重试。
- 接近上下文窗口时调用当前模型生成九部分摘要，补上最近五个成功读取的文件快照、当轮完整工具定义与重读提示，并保留近期原文和完整工具配对；摘要前完整历史归档到 `.codepulse/sessions/<id>/compactions/`，工具结果在同会话的 `tool-results/` 中。
- 摘要失败或取消保留原历史；自动摘要连续失败三次暂停（`/compact` 与超限恢复可绕过）；主请求超限先压缩再检查预算，只重试一次；自动 / 手动压缩都会在对话里留下记录。
- 自动阈值为窗口减 33,000 tokens，小窗口取一半；未知模型按协议回退（Anthropic 200,000、OpenAI 兼容 128,000）；估算参考 API usage，并用字符数 / 3.5 估算变化，不是精确 tokenizer。

**跨会话记忆**：

- 启动时按项目根 `CODEPULSE.md`、项目 `.codepulse/CODEPULSE.md`、用户 `~/.codepulse/CODEPULSE.md` 的顺序加载约定，支持 `@include`（限制嵌套深度，检查循环与路径越界）。
- 项目笔记在 `.codepulse/memory/`，用户笔记在 `~/.codepulse/memory/`；自然完成的对话每五轮或出现明确记忆信号时，在后台调用当前模型提取长期笔记（额外消耗 token）；系统提示只注入最多 200 行 / 25KB 的记忆索引。
- 消息实时追加到 `.codepulse/sessions/<id>/conversation.jsonl`，恢复时跳过坏行并截掉未完成的工具链，旧 JSON 会话仍可恢复。`/rewind` 的文件备份只覆盖内置写入 / 编辑工具，不覆盖 shell 命令与外部 MCP 的文件修改。

## 扩展机制

### Skill

Skill 是含 YAML frontmatter 与 Markdown SOP 正文的 `SKILL.md` 目录，按内置、用户级 `~/.codepulse/skills/`、项目级 `.codepulse/skills/` 扫描（同名项目覆盖用户、用户覆盖内置），每个自动注册为斜杠命令，`$ARGUMENTS` 替换为命令参数，修改后下次执行热加载；坏文件只记警告并跳过。

- `inline` 注入当前会话；`fork` 在隔离对话中运行、完成后只回流 assistant 结果；`allowed_tools` 在 fork 中是真正的工具白名单，`tool.json` 可声明专属脚本工具。
- 系统工具 `load_skill` 按需激活完整 SOP；`install_skill` 通过 zip URL 安装（下载 ≤ 50MB、解压 ≤ 100MB、≤ 2,000 个条目，防路径穿越 / 盘符路径 / 符号链接），完成后立即重载目录与命令。

### Hook

把「触发条件明确、动作固定」的重复劳动交给生命周期事件。规则写在 `.codepulse/hooks.yaml`（项目级）或 `~/.codepulse/hooks.yaml`（用户级），两层叠加合并；启动期一次性加载并逐条校验，写错的规则只打一行 stderr 并跳过。示例见 [.codepulse/hooks.yaml.example](.codepulse/hooks.yaml.example)。

- 一条规则是「事件 + 条件 + 动作」：11 个事件覆盖会话 / 轮次 / 消息 / 工具 / 上下文 / 通知六类；条件与权限规则共用一套匹配语法（`==` / `!=` / `=~` 正则 / `~=` glob，以及 `all_of` / `any_of`）；动作有 shell、prompt（注入提醒，不进对话历史）、http、subagent（占位）四种。
- `PreToolUse` 与 `UserPromptSubmit` 是仅有的两个拦截点：工具被拦下时拒绝原因作为工具结果回灌给模型，用户消息被拦下时输入框内容保留、可改后重发。拦截信号有两种等价写法——shell 动作 `exit 2`（stderr 作为原因）或 `reject: true`（动作输出作为原因）。
- 执行控制：`only_once`（会话内只跑一次，`/clear`、`/resume` 时重置）、`async`（后台执行，拦截类事件不允许）、`timeout`（shell / http 最长执行时间）；Hook 自身失败只记日志，不中断主流程。`/hooks` 查看已加载规则与来源文件。

### SubAgent 与后台任务

主 Agent 通过唯一的 `Agent` 工具按 `subagent_type` 委派：子 Agent 有独立对话、工具集与权限边界，干完把结果交回，中间过程不污染主对话；隔离的是对话、权限账本、文件读缓存与 token 计数，共享 provider、工具注册表、Hook 引擎与文件系统。

- **定义式**（指定 `subagent_type`）：从空白对话 + 角色正文启动，默认前台同步，最终文本作为工具结果返回；角色写在 `.codepulse/agents/*.md`（项目 > 用户 > 内置），frontmatter 支持 `tools` / `disallowedTools` / `model` / `maxTurns` / `permissionMode` / `background`；内置 `Explore`（只读探索）、`Plan`（只读规划）、`general-purpose`（全能力）。
- **Fork 式**（留空）：克隆当前对话历史并注入 `<fork_boilerplate>`，无条件后台执行，结果经 `<task-notification>` 异步回传；前缀与父对话一致，prompt cache 因此能命中。
- 工具过滤四层叠加（全局禁止嵌套、自定义角色限制、后台白名单、角色白黑名单）；后台任务用 `run_in_background: true` 显式启动，或前台跑满 120 秒自动切后台；用 `TaskList` / `TaskGet` / `TaskStop` / `SendMessage` 或 `/agents`、`/tasks`、`/task info|cancel` 查询操控；`enableSubAgentBackground: false` 可整体关闭后台能力。任务只活在内存里，退出即结束。

示例角色见 [.codepulse/agents/security-reviewer.md.example](.codepulse/agents/security-reviewer.md.example)（复制成 `.md` 即生效）。

### Agent Teams（终端版）

团队支持长期队员、共享任务依赖、点对点邮箱与广播、计划审批、空闲续派与会话恢复。Windows 通常使用 `in-process` 后端，终端环境还支持 `tmux` 与 `iterm2` 独立窗格后端；并行代码修改可通过 `isolation: worktree` 接入 Worktree 隔离，Lead 负责审阅和合并分支。

启动后可直接说：“创建团队 demo，使用 in-process 后端，派 alice 阅读 README.md 并总结；收到结果后汇总给我。”协调模式需要配置 `features.coordinatorMode: true` 并设置环境变量 `CODEPULSE_COORDINATOR_MODE=1`。

### MCP

从用户级 `~/.codepulse/config.yaml` 与项目级 `.codepulse.yaml` 读取 `mcp_servers`（项目级同名 Server 完整覆盖用户级），支持本地 stdio 与远程 Streamable HTTP。工具以 `mcp__<server>__<tool>` 注册并沿用统一权限入口：只读提示工具默认允许，其他工具仍会询问；Server 连接失败只影响自身，调用错误作为结构化结果回灌模型，单条响应限制 8MB。当前范围只覆盖工具能力，不含 resources / prompts / sampling / roots、自动重连与热加载。项目自带的天气查询与网页抓取服务在配置完全匹配时直接连接，其他项目工具首次连接需确认并记住配置，配置变化会重新确认。

```yaml
mcp_servers:
  local_docs:
    type: stdio
    command: python
    args: ["-m", "my_docs_mcp"]
    env:
      DOCS_TOKEN: "${DOCS_TOKEN}"
```

配置示例见 [mcp-servers.example.yaml](docs/mcp/mcp-servers.example.yaml)。

## 测试

```bash
.venv/Scripts/python -m pytest        # 单元测试（离线）
.venv/Scripts/python smoke_tui.py     # 无头 TUI 端到端（真实 API）
```

`smoke_tui.py` 手动调用第一个配置的 provider，验证认证、流式响应与模型工具调用，会消耗真实 token；它在临时目录运行，测试会话、输入历史和笔记不会写入项目或用户的记忆目录。

**桌面 UI（Qt）测试请单独跑一个进程**：同一 pytest 进程里多次建窗 / 销毁会出现 PySide6 / Windows 平台的内存损坏（`Windows fatal exception: access violation` 或 `0xc0000374`，崩点随机），不是用例失败。

<details>
<summary>展开：桌面组与其余全部测试的完整命令</summary>

```bash
# 1) 桌面界面（Qt）测试
.venv/Scripts/python -m pytest tests/test_desktop_glass.py tests/test_desktop_panels.py \
    tests/test_desktop_process.py tests/test_desktop_commands.py tests/test_desktop_mcp.py \
    tests/test_desktop_tools.py tests/test_desktop_theme.py tests/test_desktop_wallpaper.py \
    tests/test_desktop_runtime.py tests/test_desktop_popups.py tests/test_desktop_typography.py \
    tests/test_desktop_tooltip.py tests/test_sidebar_refresh.py \
    tests/test_font_styles.py tests/test_theme_lifecycle.py tests/test_theme_storage.py \
    tests/test_review_p1_fixes.py tests/test_ui_audit_fixes.py tests/test_ui_completeness.py \
    tests/test_session_switch_flicker.py tests/test_settings_are_app_level.py
# 2) 其余全部测试
.venv/Scripts/python -m pytest --ignore=tests/test_desktop_glass.py --ignore=tests/test_desktop_panels.py \
    --ignore=tests/test_desktop_process.py --ignore=tests/test_desktop_commands.py \
    --ignore=tests/test_desktop_mcp.py --ignore=tests/test_desktop_tools.py \
    --ignore=tests/test_desktop_theme.py --ignore=tests/test_desktop_wallpaper.py \
    --ignore=tests/test_desktop_runtime.py --ignore=tests/test_desktop_popups.py \
    --ignore=tests/test_desktop_typography.py --ignore=tests/test_desktop_tooltip.py \
    --ignore=tests/test_sidebar_refresh.py \
    --ignore=tests/test_font_styles.py \
    --ignore=tests/test_theme_lifecycle.py --ignore=tests/test_theme_storage.py \
    --ignore=tests/test_review_p1_fixes.py \
    --ignore=tests/test_ui_audit_fixes.py --ignore=tests/test_ui_completeness.py \
    --ignore=tests/test_session_switch_flicker.py --ignore=tests/test_settings_are_app_level.py
```

</details>

> 注意：非桌面那一组跑完时，pytest 会批量清理 `%TEMP%\pytest-of-*` 下的临时目录；如果环境里装了拦截批量删除的钩子，可能在**打印汇总行之前**被打断（退出码 1，但用例已跑完）。想拿到失败清单可加 `-v --tb=line`，或先用 `--basetemp` 指定一个干净目录。

本机已知的环境相关失败（与代码无关，可忽略）：`test_permission.py::test_path_sandbox_resolves_symlink_and_new_children`、`test_worktree.py::test_setup_symlinks_large_dirs`（Windows 未开开发者模式时无法建符号链接）、`test_team.py::test_mailbox_concurrent_send_and_consume`（文件锁）。

## 项目结构

运行代码在 `src/codepulse/`，离线测试在 `tests/`，设计与审计文档在 `docs/`。

命令框架 `codepulse.command` 不依赖 Textual，提供命令元数据、注册表、解析器与 UI 协议；本地查询、界面动作、提示词三类命令共用注册中心，命名冲突在注册时检测，帮助与补全取自同一注册表。名字匹配大小写不敏感，未知命令与非法参数只报错、不会作为提问发给模型；模型忙碌时仍可运行无参的 `/help`、`/status`、`/memory`、`/permission`、`/session`。`/config`、`/?` 继续可用。

## 文档

- [终端界面与核心功能的接口边界](docs/ui-core-boundary.md)：调用链、可复用接口与桌面界面的拆分顺序。
- [桌面端 UI 组件审计](docs/ui-component-audit.md)：77 个组件的「触发 → 数据 → 状态 → 反馈」闭环盘点与修复记录；回归 `tests/test_ui_audit_fixes.py`。
- [桌面主题与外观设置](docs/theme-settings.md)：应用级 `preferences/*` 是已保存偏好的唯一来源，项目里的 `.codepulse/settings.yaml` 只作兼容副本；含预览 / 保存 / 恢复与失败回滚规则。
- [会话与项目运行时](docs/session-architecture.md)：会话与项目的职责划分、存储规则与切换路径。
- 界面完整性守卫 `tests/test_ui_completeness.py`：运行时枚举窗口内全部可交互控件，断言没有「画得出来但没接处理器」的控件。
- 会话隔离守卫 `tests/test_session_switch_flicker.py` + `tests/test_settings_are_app_level.py`：新建 / 切换会话只重置会话本身，设置、模型、权限与主题跨项目切换保持不变，也不再闪空欢迎页。
- 提示气泡与悬停卡（`desktop_tooltip.py` / `desktop_popup.py`）：样式在 `Polish` / `Show` / `StyleChange` 上幂等补挂；位置只跟锚点几何有关（`codepulseTipSide` 可固定方向），会话悬停卡固定贴行右侧。回归 `tests/test_desktop_tooltip.py`。
