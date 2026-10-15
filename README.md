# CodePulse
## 桌面客户端

会话业务由桌面与终端共用的 `SessionController` 管理，统一写入 JSONL；旧 JSON 历史仍可读取并在续聊时迁移，保留原文件。项目后台资源分别持有，桌面异步事件按项目、会话和回合过滤。职责划分与存储规则见 [会话与项目运行时](docs/session-architecture.md)。

打开历史会话的耗时不随上下文变长而增长：首屏只渲染最近一批消息（约 48 条 / 60000 字符），更早的用对话顶部的**加载更早消息**（桌面）或 `Ctrl+O` / 点击顶部提示行（终端）按同一预算分页；单条超长的正文、思考、工具参数与工具输出先给预览，点**查看全文**或展开该条工具记录再铺开；检查点文件推迟到第一次真正需要时才解析；左侧「最近」只流式扫描各会话的元数据并按文件指纹缓存。判定"要不要为这个会话起后台线程"时同时看两项实测成本——档案解析量（约 6–14 ms/MiB）与首屏落屏工作量，档案 ≥ 4 MiB 或首屏工作量超过一页预算即移到工作线程，等待期间界面不卡、也不会被迟到的旧结果覆盖。侧栏点击、`/resume` 与「切回项目时恢复上次会话」三条入口走同一条路径，桌面端回归见 `tests/test_session_switch_performance.py`，终端端回归见 `tests/test_tui_session_switch_performance.py`。

Windows 桌面上的 **CodePulse 客户端** 快捷方式会打开银白色液态玻璃风格界面；也可双击项目目录中的 `start_codepulse_desktop.bat`，或运行 `.venv/Scripts/pythonw.exe -c "from codepulse.desktop_glass import main; main()"`。整窗、侧栏、输入框与文件面板使用半透明材质和圆润高光，Windows 原生背景模糊会透出窗口后方的颜色，文字保持清晰。在左下角“设置”的“外观”中可选择本地图片作为固定底层背景，选择后可拖动、缩放图片；图片会复制到本机 `.codepulse/desktop-backgrounds`，也可恢复原来的透明效果。界面随系统 DPI 缩放，窗口位置与大小会被记住。
客户端支持流式对话、模型切换、新建与恢复会话、项目文件预览、更换工作目录、停止生成，以及工具执行时的权限确认。模型连接配置沿用 `.codepulse/config.yaml`。团队与 Worktree 仍使用终端版。

左侧“项目”旁的 **＋** 会追加项目文件夹，已有项目仍保留在列表中；再次添加同一路径不会重复。点击项目名称可切换，最近会话、当前对话及未发送草稿按项目分别恢复。项目列表和最近打开的会话会在重开客户端后保留，历史仍存放在各项目自己的 `.codepulse/sessions` 中。切换前若当前对话无法保存，会停留在原项目并显示原因。

桌面端同样加载 **Skill**：内置 `commit`、`review`、`test` 与用户级 `~/.codepulse/skills/`、项目级 `.codepulse/skills/` 一起扫描，自动注册成斜杠命令（`/help` 与补全里带 `[skill]` 标记），`/skill` 列出目录与已激活项。`inline` Skill 把 SOP 正文作为本轮提示发送；`fork` Skill 在隔离对话里跑完只回流结果，执行期间输入框锁定。`load_skill` 与 `install_skill` 工具随每轮请求一起提供给模型，Skill 自己声明的 `tool.json` 工具也会注册。

输入框直接支持斜杠命令，与终端版共用 `codepulse.command` 的注册表：**/help** 列出全部命令，**/status** 查看模式、用量、工具、记忆、模型与目录，**/session** 查看会话标识与存档路径，**/clear** 保留旧存档并开新会话，**/resume [id]** 恢复历史会话，**/permission [mode …| reload]** 查看或切换权限，**/plan** 与 **/do** 进入规划并开始实施，**/compact** 手动压缩上下文，**/memory** 查看或重建记忆，**/hooks** 列出已加载的生命周期 Hook，**/rewind** 列出或恢复代码与对话检查点，**/mcp** 查看已配置的工具服务与连接状态，**/settings** 打开设置面板，**/skill** 列出 Skill，**/agents** 列出子 Agent 角色，**/tasks** 与 **/task** 查看或取消后台任务。**/teams** 与 **/worktree** 会说明它们只在终端版可用。输入 `/` 时状态栏给出候选命令，**Tab** 补全；**↑/↓** 在输入区内回忆发送过的提示词。未知命令与非法参数只报错，不会当作提问发给模型。

**右侧面板**把已经接好的能力显性化，顶部标签可在七个视图间切换：**文件**（项目树，生成目录自动隐藏）、**任务**（后台子 Agent 的状态、工具次数、耗时与最近活动，可停止或查看详情）、**技能**（Skill 目录、来源、inline/fork 与已激活项）、**角色**（子 Agent 角色，一键把委派提示填进输入框）、**服务**（MCP 服务器与连接状态）、**钩子**（按事件列出 Hook 与加载来源）、**回滚**（检查点列表，可就地回滚）。标题栏的 **项目文件** 按钮开关这个面板，⟳ 重新读取当前视图。

模型名左侧的**上下文圆环**表示当前上下文占窗口的比例（超过自动压缩阈值的 80% 变琥珀色、达到阈值变红）。悬停时显示紧凑的深灰色单行气泡，例如 `44.0% · 132.1K / 300.0K 上下文已使用`，小三角对准圆环；移开鼠标、隐藏输入框或调整窗口时自动关闭，不会同时显示系统的黄色提示框。上下文窗口大小取自 provider 配置（`context_window`），未配置时按模型与协议推断，每轮还会用真实 provider 的值校正。左下角 **设置** 按钮（也可用 **/settings**）打开主区域中的设置页面，按常规、外观、工具分类，保存与取消始终可见。模型、工具权限、启用的内置工具、最大工具轮数、是否显示用量与耗时等偏好保存到 `.codepulse/settings.yaml` 并立即生效；桌面端与终端版共用偏好文件，工具开关会真正作用于每一轮请求。再次按设置、右上角 × 或取消可返回对话。

桌面端与终端版共用同一套运行时装配：项目与用户 **CODEPULSE.md** 指令、长期记忆索引、生命周期 **Hook**、会话运行时与文件检查点都由桌面端加载，`/rewind` 因此可以回滚项目内的代码改动。每轮用户消息前创建检查点，运行时的会话标识与保存的会话文件一致，压缩归档与工具结果落盘都在同一会话目录下。回复生成时状态栏显示本次会话的输入、输出与缓存用量，自动或手动压缩上下文都会在对话里留下记录。

**子 Agent 与后台任务**同样可用：模型通过 `Agent` 工具把子任务交给内置的 `Explore` / `Plan` / `general-purpose` 或项目级 `.codepulse/agents/*.md` 角色；`run_in_background` 的任务在常驻工作循环里继续跑，完成后结果以 `<task-notification>` 注入下一轮请求，界面也会提示。`TaskList` / `TaskGet` / `TaskStop` / `SendMessage` 四个工具与 **/agents**、**/tasks**、**/task info|cancel** 命令对应。子 Agent 与后台任务都只活在内存里，退出客户端即结束。

输入框左下角的 **+** 包含文件、目标、计划和反馈。文件支持 UTF-8 文本与图片，图片也可拖入输入框或用 **Ctrl+V** 粘贴截图；发送前可点击缩略图预览或移除。文本文件单个上限 96 KB，最多 4 个，总量上限 192 KB。图片最多 4 张，源文件最多 20 MB、4000 万像素，最长边自动缩至 2048 像素，转换后每张最多 5 MB；动画取第一帧。图片与文本附件随会话保存，恢复、编辑旧消息和重试时仍可使用。图片按模型协议发送为真正的视觉输入，所选模型需支持图片。目标按工作文件夹保存在本机并用于后续对话；计划模式限制为只读调查与制定方案；反馈作为当前会话消息发送给模型。

**设置 → 外观 → 阅读与玻璃效果** 可即时预览玻璃层不透明度、用户气泡不透明度、正文大小、字体和滚动条宽度，取消恢复原值，保存写入 `.codepulse/settings.yaml`。默认玻璃层 40%、用户气泡 50%，透明度只作用于背景，文字保持不透明；也可一键恢复默认外观。

请求失败后，回复下方提供 **重试** 与 **继续任务**；主动停止后提供 **继续任务**。可先切换模型再恢复，原问题、图片、文件上下文和已完成的工具结果继续保留，不会重新发送整个原问题。中断后无法确认结果的步骤会要求模型核对当前文件状态再决定是否重做；部分成功的工具结果不会被整批取消记录覆盖。输入框内尚未发送的草稿与附件保留。
在左侧“最近”中右键任意会话，可以重命名、导出为 Markdown 或 JSON，或直接删除。重命名会保留在之后的聊天记录中；列表上方的搜索框按标题或会话标识实时过滤。
桌面端也会加载用户与项目配置中的 MCP 工具，包括本项目的天气查询与网页抓取服务。CodePulse 自带且启动配置完全匹配的天气与网页工具直接连接；其他项目工具首次连接仍需确认并记住配置，配置变化会重新确认。每次工具调用遵循输入框所选的权限模式，连接失败会在对话中显示原因。

聊天中用户消息在右侧，CodePulse 回复在左侧，使用思源黑体风格的无衬线字体。回复按 Markdown 渲染：加粗、列表、引用、行内代码与代码块都会成形，代码块使用 Consolas 等宽字体；模型输出的单个换行保留为真正的换行，不会被折成空格。命令输出、状态提示与错误保持等宽字面文本，不参与 Markdown 解析。等待模型时显示经过秒数；接口连续 75 秒未返回数据时结束等待并提示错误，避免无期限停在“正在思考”。

输入框底部使用玻璃下拉菜单选择已配置的模型和工具权限：**请求批准**按规则询问写入与命令，**帮我批准**自动允许写入但命令仍需确认，**完全访问权限**自动执行写入与命令、不再对项目外路径和 MCP 工具逐个确认。三种模式均接入权限引擎，硬性禁止规则始终生效；生成期间锁定选择。

回复生成时展示处理计时、当前状态和工具记录。命令记录可查看 Shell 命令、实际输出与退出码；文件操作可查看参数和结果；编辑类工具的行尾直接标出本次编辑片段的行数增减（`+3 -1`，绿/红）。回复结束后过程自动折叠，只显示耗时摘要与最终答复；点击耗时可重新查看记录，恢复的历史会话也默认折叠。

这一轮改过文件时，答复下方会补一张**变更汇总卡**：`已编辑 N 个文件 +A -D`，数字以**本轮开始前的检查点**为基准计算，和实际落盘一致。卡上有两个动作：**查看变更** 打开统一 diff 视图（`a/… b/…` 逐行 `+/-`），**撤销** 回滚到本轮开始前的检查点（与 `/rewind` 同一套逻辑，先弹确认）。没有文件改动的回合不会出现这张卡。

## 快速开始

```bash
# 1. 安装依赖（已装过可跳过）
uv pip install -e . --python .venv/Scripts/python.exe

# 2. 配置：编辑 .codepulse/config.yaml，写 `use: <内置 provider>` + 模型名即可

# 3. 启动（Git Bash）
.venv/Scripts/python -m codepulse
```

也可以先激活虚拟环境再运行：`source .venv/Scripts/activate && codepulse`。

## 模型配置：内置目录 + 能力声明

模型接入层从"手填五行"变成"写两行"。内置 provider 目录（`provider_catalog.py`）收录了
Anthropic、OpenAI、DeepSeek、Moonshot、通义千问、智谱、硅基流动、OpenRouter、Gemini、Ollama，
每个都预置了**协议 / 端点 / 密钥环境变量名 / 上下文窗口 / 能力**：

```yaml
providers:
  - use: deepseek            # 协议、base_url、DEEPSEEK_API_KEY 全部自动补齐
    model: deepseek-chat
```

`use:` 写错时会列出全部可用项；目录没收录的服务仍可用完整写法接入（`name` + `protocol` +
`base_url` + `api_key` + `model`），老配置逐字不改照常工作。

**能力声明**（`capabilities`）解决"模型到底支不支持图片/工具"这个此前只能靠用户猜的问题。
解析优先级是 **显式声明 > 目录预设 > 协议默认**；显式声明是替换而非叠加。上层可以直接问
`provider.supports("vision")`。声明里没有 `thinking` 的协议即使配了 `thinking: true` 也会
被忽略并打一行告警，而不是把无效参数发给 API 等它报错。

**参数控制面**补齐了此前完全缺失的一层：`temperature` / `top_p` / `timeout` / `max_retries` /
`headers`（支持 `${ENV}`）/ `params`（请求体透传，目录和协议没预料到的参数走这里）。
思考/推理轮次会自动略过 `temperature` 与 `top_p`——两家 API 都拒绝两者同时出现。

### 桌面端：在界面上接入模型

不想手写 YAML 时，**设置 → 模型**（空输入框按 **←**，或 `/settings`）提供可视化接入：
选服务商 → 填 Key → **先测后存**。改动全部先落在草稿里，点「保存」才写回配置文件，
点「取消」整份丢弃。

**可配置项**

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

**支持的服务商**：Anthropic、OpenAI、DeepSeek、Moonshot Kimi、阿里云百炼 / 通义千问、
智谱 GLM、硅基流动、OpenRouter、Gemini、Ollama（本地，免 Key）。目录之外的自建网关、
中转站走「自定义」条目接入。

**从填配置到跑通模型**

1. **打开** 设置 → 模型。顶部「当前使用的模型」下拉 = 对话默认模型；
   下方列出已接入的每条（显示名 · 模型名 · 协议 · 端点 · 能力），当前那条带「使用中」徽标。
2. **添加** 点「＋ 添加模型」→ 在列表里选服务商（条目上直接标了协议和是否要 Key），
   或选最后一条「自定义」。
3. **填参数** 选中内置服务商后，协议 / 端点 / 模型候选 / 能力都已预填好，
   通常只差一个 Key；点「▸ 高级选项」可展开数值与能力开关。
4. **先测后存** 点「测试连接」——它真发一次最小请求（关思考、压到 32 token 输出预算），
   成功显示「✓ 连接正常」，失败按原因给人话：认证失败 / 限流 / 上游不可用 / 网络不通 /
   超时 / 超上下文窗口。**Key 填错、模型名拼错、端点少个 `/v1` 在这一步就能发现**，
   而不是等第一次对话才炸。
5. **保存** 点「保存」回到列表。此时还只是草稿；点设置窗的「确定」才真正写盘，
   状态栏会显示 `模型配置已写入 <路径>`。写入是**原子替换且只替换 providers 段**，
   同文件里的 MCP、功能开关等其余配置原样保留。
6. **切换** 在列表里对任意一条点「使用」，或直接用输入框下方的模型下拉；
   skill 执行器、上下文窗口和圆环会立即对齐到新模型。
7. **改 / 删** 「编辑」会带着现有值（含高级项）打开表单，「删除」至少保留一条。

设置页底部会显示这次保存将写入的**完整路径**——项目自带配置就写项目文件，
只有全局默认就写全局文件，两份都没有才新建 `.codepulse/config.yaml`。

## 操作

- **Enter** 发送，**Alt+Enter** 换行
- **/exit** 或 **Ctrl+C** 退出
- 配置多条 provider 时，启动会出现方向键选择列表
- 输入 **/settings** 或在空输入框按 **←** 打开 CodePulse 设置中心：模型、对话、外观、工具权限
- **Shift+Tab** 循环切换权限模式；**/permission** 查看模式，**/permission reload** 重新读取规则
- **/permission mode default|acceptEdits|plan|bypassPermissions** 指定权限模式
- **/plan** 进入规划；**/do** 恢复默认权限并开始实施
- 权限确认使用 **↑/↓、Enter** 或数字 **1/2/3**；**Esc** 拒绝当前操作，**Ctrl+C** 取消本轮
- **/help** 查看注册表生成的命令清单；设置中心的帮助页也使用同一清单
- 输入 **/** 显示命令补全，**↑/↓** 选择，**Enter/Tab** 执行，**Esc** 关闭并保留输入
- **/status** 查看模式、累计对话用量、可用工具、记忆文件、模型与目录
- **/session** 查看当前会话 ID 和存档路径
- **/clear** 清空界面并开启新会话，保留旧存档，可用 **/resume** 恢复
- **/review** 通过隔离的审查 Skill 执行代码审查并回流结果
- **/skill** 列出当前可用的 Skill；内置 `commit`、`review`、`test` 会自动注册为命令
- **/hooks** 按事件分组列出已加载的生命周期 Hook 与加载来源文件
- **/agents** 列出可用的子 Agent 角色（内置 Explore / Plan / general-purpose + 项目级自定义）
- **/teams**（别名 **/team**）或 **Ctrl+T** 打开团队窗口：状态、工具调用、用量、Worktree 与退出操作
- **/tasks** 列出后台子 Agent 任务；**/task info <id>** 看结果，**/task cancel <id>** 取消
- **/mcp** 查看已连接的 MCP Server 和已注册工具数量
- **/compact** 手动生成上下文摘要，**Esc** 可取消；界面显示前后 token 估算
- **/resume [id]** 选择或恢复历史会话，别名 **/r**；列表支持搜索
- **/memory** 只列项目/用户记忆文件名；**/memory list** 查看索引，**/memory rebuild** 重建索引
- **/rewind** 选择检查点，恢复代码、对话或两者

设置会保存到 `.codepulse/settings.yaml`。它只保存 CodePulse 的 provider、界面和工具偏好，
API key 仍然只从 `config.yaml` 或环境变量读取；首次配置多个 provider 时仍会显示选择列表。

## Agent Teams

团队支持长期队员、共享任务依赖、点对点邮箱和广播、计划审批、空闲续派与会话恢复。
Windows 通常使用 `in-process` 后端；终端环境支持 `tmux` 和 `iterm2` 独立窗格后端，启动失败会报错。
并行代码修改可通过 `isolation: worktree` 接入 Worktree 隔离，Lead 负责审阅和合并分支。

启动后可以输入：“创建团队 demo，使用 in-process 后端，派 alice 阅读 README.md 并总结；收到结果后汇总给我。”
协调模式需要配置 `features.coordinatorMode: true`，并设置环境变量 `CODEPULSE_COORDINATOR_MODE=1`。
详细配置、续派与审批

## 工具系统

当前版本支持“请求工具、执行工具、带结果续答”的连续 Agent Loop。
默认注册七个工具：`read_file`、`read_image`、`write_file`、`edit_file`、`bash`、`glob`、`grep`。
可直接输入“读取 assets/screenshot.png，识别其中的文字并总结”；`read_image` 支持 PNG、JPEG、WebP、GIF，单张最多 5 MiB，所选模型需支持图片输入。
同一轮中的连续只读工具可以并发，写入和命令按顺序执行。工具结果回传给模型后继续下一轮，
直到模型结束、用户取消或达到循环上限（默认 25 轮，可在设置中调整）。

工具结果统一带有 `is_error`、`code`、`content` 字段；文件和搜索输出有大小/数量上限，
命令有超时和退出码。工具执行经过权限系统：危险命令硬拒绝，文件路径限制在项目目录，
写入和命令按权限模式确认；确认面板支持本次允许、始终允许（写入项目本地规则）和拒绝。
权限规则可放在 `~/.codepulse/permissions.yaml`、`.codepulse/permissions.yaml` 或
`.codepulse/permissions.local.yaml`。任意层的 deny 都优先于 allow；本次允许不留下授权，
始终允许只保存精确命令或文件路径，不自动扩大成通配符规则。

## 权限系统

| 模式 | 读取 / 搜索 | 写入 / 编辑 | 命令 |
| --- | --- | --- | --- |
| default | 允许 | 确认 | 确认 |
| acceptEdits | 允许 | 允许 | 确认 |
| plan | 允许 | 拒绝普通文件，仅规划文件例外 | 拒绝 |
| bypassPermissions | 允许 | 允许 | 允许 |

以上决策仍受危险命令黑名单、项目路径边界及 deny 规则约束。请求批准和帮我批准模式中，
少量参数受限的只读命令（如 `git status`）可直接允许；运行测试、删除分支、重定向等需要确认。
`git diff` 只有同时带 `--no-ext-diff --no-textconv` 时才可自动允许，避免仓库配置触发外部程序。
规划模式只向模型提供只读工具，执行入口也会阻止越权调用。`.codepulse/plans/` 的写入例外
只处理模型意外提交的工具调用，不会额外向模型暴露写工具。

项目共享配置示例：`.codepulse/permissions.yaml`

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

规则支持 `Tool` 和 `Tool(pattern)`。Read/Write/Edit 匹配路径，`*` 不跨目录、`**` 可跨目录；
Bash 匹配命令字符串，Glob/Grep 匹配搜索模式。Read 的 deny 不会自动变成 Grep 或 Bash 的 deny，
需要分别配置相应工具。手工规则支持通配符，确认面板生成的规则带 `match: exact`。
默认模式按用户、项目、本地配置覆盖，已有 `settings.yaml` 的 `permission_mode` 偏好优先。
规则修改后输入 `/permission reload` 重新读取，或重启 CodePulse。

规则串支持显式匹配类型前缀（Hook 条件用的是同一套匹配实现）：
`Bash(=git status)` 整串精确、`Bash(~^npm (install|test)$)` 正则、`Bash(!~^rm)` 反向，
不带前缀仍是 glob。写错的前缀规则只打一行 stderr 并跳过这一条，其余规则照常加载。

文件路径检查包含符号链接、Windows 目录联接和新文件的父目录；搜索会跳过越界链接。
这是应用内的文件边界与命令检查，**没有实现操作系统级进程沙箱**：获准运行的脚本、子进程
仍具有当前用户的系统权限，命令黑名单也不能识别所有混淆命令。



## MCP 开放工具生态

CodePulse 可以通过 MCP 接入外部工具 Server，不需要为每个 GitHub、数据库或企业服务改动 Agent 代码。启动时从用户级 `~/.codepulse/config.yaml` 和项目级 `.codepulse.yaml` 读取 `mcp_servers`，项目级同名 Server 完整覆盖用户级配置；支持本地 stdio 和远程 Streamable HTTP。

```yaml
mcp_servers:
  local_docs:
    type: stdio
    command: python
    args: ["-m", "my_docs_mcp"]
    env:
      DOCS_TOKEN: "${DOCS_TOKEN}"
```

发现的工具以 `mcp__<server>__<tool>` 注册，并沿用权限入口。只读提示工具默认允许，其他工具仍会询问；Server 连接失败只影响自身，调用错误会作为结构化结果回灌模型。HTTP 与 stdio 单条响应限制为 8MB。当前范围只覆盖工具能力，不含 resources、prompts、sampling、roots、自动重连或热加载。

阅读与验证步骤见 ，配置示例见 [mcp-servers.example.yaml](docs/mcp/mcp-servers.example.yaml)。

## 上下文管理

长对话使用两层处理：每轮发送前把超过 50,000 UTF-8 字节的工具结果保存到会话目录，
只发送稳定预览；同一回合未替换结果超过 200,000 字节时继续从最大项开始落盘。
第一层不修改原始对话，不调用模型，落盘失败保留原文并允许下次重试。

接近上下文窗口时，第二层调用当前模型生成九部分摘要，补上最近五个成功读取的文件快照、
当轮完整工具定义与重读提示，并保留近期原文和完整工具配对。摘要前的完整历史归档到
`.codepulse/sessions/<id>/compactions/`；工具结果在同一会话的 `tool-results/` 中。
摘要失败或取消保留原历史，自动摘要连续失败三次后暂停；`/compact` 和超限恢复可绕过熔断。
主请求超限会先压缩，再检查预算，只重试一次。

provider 的 `context_window` 可显式配置。自动阈值为窗口减去 33,000 tokens；小窗口使用窗口一半。
未知模型按协议回退：Anthropic 200,000、OpenAI/兼容接口 128,000，已有模型映射与显式配置优先。
估算参考 API usage，并用字符数 / 3.5 估算变化，不是精确 tokenizer。摘要会额外消耗一次模型调用，
短对话手动摘要可能增加上下文量。

## 项目结构

当前运行代码在 `src/codepulse/`，离线测试在 `tests/`，设计与审计文档在 `docs/`。

## 命令框架

`codepulse.command` 提供不依赖 Textual 的命令元数据、注册表、解析器和 UI 协议。
命令分为本地查询、界面动作和提示词三类；注册时检测名字与别名冲突。
名字匹配大小写不敏感，未知命令与非法参数只显示错误，不会作为问题发送给模型。
帮助和补全共用注册表，隐藏命令仍可分发，但不会显示在帮助与候选中。

核心命令之外，保留已有 `/settings`、`/mcp`、`/rewind` 扩展，共 19 条主命令。
`/history`、`/sessions` 是 `/resume` 的别名；`/config`、`/r`、`/?` 继续可用。
已有 MCP、记忆管理、权限切换和恢复 ID 参数继续支持，其余命令不接受参数。
模型忙碌时仍可运行不带参数的 `/help`、`/status`、`/memory`、`/permission`、`/session`；
修改状态或调用模型的命令会提示等待。

## Skill 可复用技能包

Skill 是一个目录中的 `SKILL.md`，由 YAML frontmatter 和 Markdown SOP 正文组成。
系统按内置、用户级 `~/.codepulse/skills/`、项目级 `.codepulse/skills/` 扫描，同名时项目覆盖用户、用户覆盖内置；单个坏文件只记录 stderr 警告并跳过。

每个 Skill 自动注册为 Slash Command，因此 `/commit`、`/review`、`/test` 与 `/help`、补全菜单共用同一注册中心。`$ARGUMENTS` 会替换为命令参数；修改项目 Skill 后下次执行会热加载最新正文。

`inline` Skill 注入当前会话；`fork` Skill 在隔离 Conversation 中运行，完成后只回流 assistant 结果。`allowed_tools` 在 fork 中是真正的工具白名单，`tool.json` 可以声明无需 shell 的专属脚本工具。

系统 `load_skill` 工具可按需激活完整 SOP；`install_skill` 通过 zip URL 安装 Skill，限制下载 50MB、解压 100MB、2,000 个条目，并防止路径穿越、盘符路径和符号链接，完成后立即重载目录与命令。



## Hook 生命周期钩子与自动化

Hook 在 Agent 的生命周期事件上挂载自动化动作，把「触发条件明确、动作固定」的重复劳动交给机器。
规则写在 `.codepulse/hooks.yaml`（项目级）或 `~/.codepulse/hooks.yaml`（用户级），两层叠加合并；
启动期一次性加载并逐条校验，写错的规则只打一行 stderr 并跳过，不影响启动。示例见
[.codepulse/hooks.yaml.example](.codepulse/hooks.yaml.example)。

一条规则是「事件 + 条件 + 动作」：事件覆盖会话、轮次、消息、工具、上下文与通知六类共 11 个；
条件用与权限规则同一套匹配语法（`==` / `!=` / `=~` 正则 / `~=` glob，以及 `all_of` / `any_of`）；
动作有 shell、prompt（注入提醒，不进对话历史）、http、subagent（占位）四种。

`PreToolUse` 与 `UserPromptSubmit` 是唯一能拦截的两个事件：工具被拦下时拒绝原因会作为工具结果
回灌给模型，模型据此换一种做法；用户消息被拦下时输入框内容保留，改完可以直接重发。拦截信号
有两种等价写法——shell 动作 `exit 2`（stderr 作为原因）或 `reject: true`（动作输出作为原因）。

执行控制有 `only_once`（会话内只跑一次，`/clear`、`/resume` 时重置）、`async`（后台执行，
拦截类事件不允许）、`timeout`（shell / http 最长执行时间）。Hook 自身失败只记日志，绝不中断
Agent 主流程。输入 `/hooks` 可查看已加载的规则与来源文件。



## SubAgent 子 Agent 与任务分发

主 Agent 可以把子任务委派给独立的子 Agent：每个子 Agent 有自己的对话上下文、工具集和权限边界，
干完把结果交回来，中间过程不污染主对话。模型看到的始终只有一个 `Agent` 工具，靠 `subagent_type`
参数分流：

- **定义式**（指定 `subagent_type`）：从空白对话 + 角色正文启动，默认前台同步执行，跑完把最终
  文本当工具结果返回。角色写在 `.codepulse/agents/*.md`（项目级 > 用户级 > 内置），frontmatter
  支持 `tools` / `disallowedTools` / `model` / `maxTurns` / `permissionMode` / `background`。
  内置 `Explore`（只读探索）、`Plan`（只读规划）、`general-purpose`（全能力）。
- **Fork 式**（留空）：克隆当前对话历史并注入 `<fork_boilerplate>`，无条件后台执行，结果通过
  `<task-notification>` 异步回传。前缀与父对话一致，prompt cache 因此能命中。

子 Agent 隔离对话、权限账本、文件读缓存与 token 计数，共享 provider、工具注册表、Hook 引擎与
文件系统。工具过滤四层叠加：全局禁止 `Agent`（杜绝无限嵌套）、自定义角色额外限制、后台白名单、
角色定义的白黑名单。后台任务用 `run_in_background: true` 显式启动，或前台跑满 120 秒自动切后台；
主 Agent 用 `TaskList` / `TaskGet` / `TaskStop` / `SendMessage` 查询与操控，用户可敲 `/agents`、
`/tasks`、`/task info|cancel`。`enableSubAgentBackground: false` 可整体关掉后台能力。

示例角色见 [.codepulse/agents/security-reviewer.md.example](.codepulse/agents/security-reviewer.md.example)
（复制成 `.md` 即生效）。

## 跨会话记忆

启动时按项目根 `CODEPULSE.md`、项目 `.codepulse/CODEPULSE.md`、用户 `~/.codepulse/CODEPULSE.md` 的顺序
加载约定，支持 `@include`，限制嵌套深度并检查循环和路径越界。
用户消息、助手消息和工具结果实时追加到 `.codepulse/sessions/<id>/conversation.jsonl`；
恢复时跳过坏行并截掉未完成的工具链，旧 JSON 会话仍可恢复。

项目笔记保存在 `.codepulse/memory/`，用户笔记保存在 `~/.codepulse/memory/`。
自然完成的对话每五轮或出现明确记忆信号时，在后台调用当前模型提取长期笔记，额外消耗 token。
系统提示只注入最多 200 行、25KB 的记忆索引。`/rewind` 的文件备份覆盖项目内内置写入/编辑工具，
不覆盖 shell 命令或外部 MCP 的文件修改。

## 测试

```bash
.venv/Scripts/python -m pytest        # 单元测试
.venv/Scripts/python smoke_tui.py     # 无头 TUI 端到端（真实 API）
```

`smoke_tui.py` 手动调用第一个配置的 provider，会消耗真实 API token。
它在临时目录运行，测试会话、输入历史和笔记不会写入项目或用户的记忆目录。
离线测试验证程序逻辑；真实 API 冒烟验证认证、流式响应和模型工具调用。

**桌面 UI 测试请单独跑一个进程**：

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

> 注意：非桌面那一组跑完时，pytest 会批量清理 `%TEMP%\pytest-of-*` 下的临时目录；
> 如果环境里装了拦截批量删除的钩子，可能在**打印汇总行之前**被打断（退出码 1，但用例已跑完）。
> 想拿到失败清单可加 `-v --tb=line`，逐条结果会在清理前输出；或用 `--basetemp` 指定一个干净目录。

两边都绿；把两者塞进**同一个 pytest 进程**时，Qt 会在多次建窗/销毁后出现内存损坏
（表现为 `Windows fatal exception: access violation` 或 `0xc0000374`，崩点随机），
这是 PySide6/Windows 平台的既有问题，不是用例本身失败——所以按上面的方式分进程跑。

本机已知的环境相关失败（与代码无关，可忽略）：
`test_permission.py::test_path_sandbox_resolves_symlink_and_new_children`、
`test_worktree.py::test_setup_symlinks_large_dirs`（Windows 未开开发者模式时无法建符号链接）、
`test_team.py::test_mailbox_concurrent_send_and_consume`（文件锁）。

## 文档

- [终端界面与核心功能的接口边界](docs/ui-core-boundary.md)：当前调用链、可复用接口及桌面界面的拆分顺序。
- [桌面端 UI 组件审计](docs/ui-component-audit.md)：77 个组件的「触发 → 数据 → 状态 → 反馈」闭环盘点，含 5 项缺陷与 4 组死代码的修复记录；对应回归测试 `tests/test_ui_audit_fixes.py`。
- 界面完整性守卫 `tests/test_ui_completeness.py`：运行时枚举窗口内全部可交互控件，断言没有一个「画得出来但没接处理器」（`nav_*` 那类死代码），设置窗的「确定时统一收集」控件走精确白名单。
- [桌面主题与外观设置](docs/theme-settings.md)：应用级 `preferences/*` 为已保存偏好的来源，项目里的 `.codepulse/settings.yaml` 只作兼容副本；含预览 / 保存 / 恢复与失败回滚规则。
- 会话隔离守卫 `tests/test_session_switch_flicker.py` + `tests/test_settings_are_app_level.py`：新建 / 切换会话只重置**会话本身**——界面设置、模型、权限、工具开关、主题、透明度全部保持不变（它们存在应用级的 `QSettings` 里，和壁纸、窗口几何同级），且跨项目切换不再闪一下空欢迎页。
- 提示气泡守卫 `tests/test_desktop_tooltip.py`：三个坑，各自都只能靠实测发现。
  (1) **圆角要靠窗口带 alpha**：Qt 给 `QTipLabel` 的 flags 缺 `FramelessWindowHint`，Windows 就不建分层窗口，圆角外那圈像素会按黑色合成——四个黑角。`desktop_tooltip.make_tip_bubble()` 在 `Polish`（早于原生窗口创建）补上这一位。
  (2) **Qt 会主动擦掉我们的样式表**：`QTipLabel` 是进程级单例，`reuseTip()` 里写 `setStyleSheet("/* */")`（实测模板 350 字符 → 被换成 5 字符的空注释）。这条复用路径**不发 `Polish` 也不发 `Show`**，只在 `StyleChange` 上留痕。所以"提示还开着就换到另一行"会从圆角带内边距退化成方角零内边距——同一个操作两种结果。`desktop_tooltip.ensure_tip_style()` 挂在 `Polish` / `Show` / `StyleChange` 三个事件上（`TIP_STYLE_EVENTS`），幂等、可反复调用。
  (3) **Qt 默认按光标摆提示，还会在空间不够时自己翻到另一侧**：同一个「完全访问」胶囊，光标压在左上角弹一处、压在右下角弹另一处，用户拿三张截图说明过。位置必须只跟**锚点几何**有关，所以 `anchored_position(size, anchor, side, …)` 只看锚点矩形，`preferred_side()` 只看控件在窗口里的位置和形状。锚点是应用级事件过滤器在 `QEvent.ToolTip` 上记下来的（过滤器早于接收者自己的 `event()`，提示窗弹出时锚点已经就位）。
  用例分三层：事件集合契约 + 行为（`Resize` 必须真走到定位，光断言常量看不出来）、复用路径（样式 + padding 还在）、真弹窗一路断言到像素。

- **提示定位契约**（`desktop_tooltip.py`，全应用一套，新增控件不用逐个改）：
  - 想固定在哪一侧，给控件或任一**祖先**设动态属性 `codepulseTipSide`（`above`/`below`/`right`/`left`），未声明就按控件几何推：竖长条（高 ≥ 宽×3，例如侧栏分隔条的 4x820 把手）弹左右，其余按在窗口上下半部决定弹上方还是下方。
  - 四个方向的缝一律恰好 `gap` 像素，按**半开区间**算（`left()+width()` 才是外沿）。`QRect.right()`/`bottom()` 是闭区间末列，直接拿它加缝会少 1px，`above` 满、`below` 少一格；居中同理不能用 `QRect.center()`（偶数宽度会偏 1px）。
  - `TIP_PLACE_EVENTS` 比 `TIP_STYLE_EVENTS` 多一个 `Resize` 和一个 `Move`，所以事件闸门必须取**并集** `TIP_EVENTS`——早先用样式集合做闸门会把 `Resize` 整个拦掉。`Move` 是为了纠回 Qt 自己那一次按光标摆放（`QTipLabel::placeTip`）：谁后动手取决于 Qt 内部顺序，不能只靠"我们摆得比它晚"。
- 会话悬停信息卡 `desktop_popup.HoverCard`：会话行的悬停信息**不用原生提示**——它按光标摆放、还会落到行的右下方把下面那条记录整条盖住，内容又铺的是完整项目路径（用户给了图五/图六两张对照）。改成固定贴在行**右侧**、与行顶对齐的白色卡片，标题宽度封顶 300px（长的折行，不把卡片拉长），项目名只显示短名。`SessionList` 只负责报告"悬停的是哪一行、这一行在窗口里的矩形"，摆在哪由卡片自己按锚点算；列表滚动、指针离开、列表重建都会先收起卡片，免得钉在已经挪走的锚点上。
- 材料：`..\CodePulse Agent \：工具系统\`
- 理论概念可对照本仓库 `src/codepulse/` 下的实现
