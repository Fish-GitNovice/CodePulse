# CodePulse

面向日常与专业任务的通用 AI Agent：支持问答学习、资料研究、写作翻译、文档表格、数据分析、创意生成、本机任务和软件开发。通过连续工具调用、多模型接入、权限引擎与可扩展机制推进到实际成果，同一套运行时同时驱动终端 TUI 与桌面客户端。

- **通用任务**：按用户目标选择直接回答、检索、创作或执行；普通聊天与写作不要求代码仓库，也不默认扫描项目。
- **文档与数据**：桌面可添加文档附件；双端的 `read` 都可按路径提取 PDF、DOCX、XLSX/XLSM/XLS，扫描 PDF 自动本地 OCR，保留常见 Word 公式与 Excel 图表数据区域。`read_document_image` 供视觉模型查看 PDF/Word 实际排版页面或指定 Office 内嵌图片；`validate_file` 重新打开成果、检查 Word 基础排版风险，并独立核算预算内的常见表格公式。Word 整页渲染需独立后台引擎，安装及可重复验收见 [课程作业与文档校验](docs/homework-documents.md)。
- **任务工作流**：内置 `research`、`writing`、`documents`、`spreadsheets`、`homework`，保留 `commit`、`review`、`test`；按需加载，也可用同名斜杠命令调用。
- **能力如实呈现**：每次模型请求按实际过滤后的工具清单提供能力说明；工具存在不代表远端服务已配置。图片识别依赖视觉模型，图片/视频生成依赖独立服务；外部应用通过已连接 MCP 扩展。
- **浏览器与定时任务**：内置 Playwright 浏览器控制，以及 APScheduler + SQLite 持久化调度；支持一次性、间隔、cron、提醒与自动执行。独立后台在关闭主窗口后继续运行，点击桌面左侧“新任务”下方的“定时任务”或输入 `/schedules` 查看结果。首次安装 Chromium：`python -m playwright install chromium`。详见 [浏览器与定时调度](docs/automation.md)。

- **双端运行**：终端 TUI + 黑白双主题的原生桌面工作台，共享配置、权限与工具运行时；**会话记录按客户端各自独立**（终端聊过的记录不会出现在桌面端，反之亦然）
- **连续 Agent Loop**：请求工具 → 执行 → 带结果续答；同轮只读工具并发，内部执行护栏为 200 轮，支持中断与继续
- **多模型接入**：内置 provider 目录两行配置即可用，能力声明与参数控制面补齐细节
- **可扩展机制**：Skill / Hook / SubAgent / Agent Teams / MCP
- **上下文管理**：工具结果自动落盘 + 九部分摘要压缩 + 检查点回退（`/rewind`）
- **推理调用优化**：工具限量并发并即时上报、稳定请求前缀、项目连接复用、完整请求预算及分阶段性能记录，见 [运行时说明](docs/inference-runtime.md)。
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

可直接提出任务，例如“把这份 PDF 整理成摘要”“分析销售表并生成汇总文件”“检索资料比较两种方案”“润色这段通知”，或“修复这个项目的问题”。一般任务使用默认工作区即可，项目目录用于组织相关文件，不要求存在 Git 仓库。能力范围与验收说明见 [通用 Agent](docs/general-agent.md)。

## 终端界面

终端版是跑在 Windows Terminal / CMD / PowerShell / PyCharm 内置终端里的 TUI（Python + Textual，不是网页也不是 Electron），深色主调 + 品牌蓝强调：

- **固定顶栏**：左侧 `>_ CodePulse (v0.1.0)`，右侧只挂两个开关（`Ctrl+T 团队 | Ctrl+G 挡位`）。顶栏不参与滚动，任何时候都可见；帮助（`Ctrl+K` 总览与 `/help`）和退出（`Ctrl+C`）不再常驻提示，权限键位也只在状态栏出现一处。`Ctrl+C` 在生成中先停止本轮、再按一次才退出。
- **对话流**：用户消息以 `◉` 起头；模型回复不加标记，正文与用户消息左边界对齐，交给 Markdown 渲染 —— 标题保留 `#` 前缀并用品牌蓝（终端没有字号，层级靠符号比靠深浅更可靠），代码块是圆角边框 + 右上角语言名，列表 / 引用 / 行内代码 / 链接齐全。流式期间未闭合的 Markdown 不会反复跳动（完整文本先落状态，闭合成块后才按 Markdown 渲染）。
- **思考与工具**：等待时是一行 `⠹ Thinking... 12s`（卡在工具执行上则是 `Running...`），标签走品牌蓝、耗时走灰；工具调用挂在一条竖向 thread 线右侧（对应设计稿的 `.work-timeline`），状态在**同一行原地变化**，不会"开始时写一行、运行时又画一遍"：

  ```text
  ⠹ Thinking...  12s
    │  ⌕ search        src/**/*.py        ✓ 2.3s
    │  ▤ read          package.json       ✓ 0.8s
    │  ▸ find          src/               ✓ 1.1s
    │  ⌕ search        PermissionEngine   ⠹ 0.6s  ....
  ```

  状态覆盖五个阶段：`○` 等待（模型刚请求、参数还在解析）→ `⠋` 执行中 → `✓` 成功 / `✗` 失败 / `⊘` 已取消（回合被取消或中断），右侧是实际耗时。**成功的工具不再铺结果行**——工具行本身就是"做了什么、花了多久"的全部信息，输出是给模型看的；失败一定显示结果（静默失败比刷屏更糟），超长自动折叠为首尾两段。
- **底部**：圆角输入框（品牌蓝 `❯` 提示符 + `输入问题，按 Enter 发送…`，聚焦时描边加亮）+ 状态栏。状态栏左侧是 `● 模型 | 权限档 | ctx 占用 | 用量`（不再放设置入口），右侧是 `⚡ 挡位 | Shift+Tab 权限`（权限切换的唯一常驻提示）；挡位徽标是琥珀 `⚡` + 品牌蓝模式名。**降级按实际宽度选档**（先减用量，再减权限段；右侧的挡位与权限键位始终保留），不写死列数阈值——模型名长度不受控，阈值一写死就会溢出。
- **配色降级**：布局不依赖颜色 —— 状态另有 `✓ / ✗ / ⊘` 字符标记，单色终端下信息依然完整；浅色终端可在「设置 → 外观」切到 light。

## 桌面客户端

- **启动**：`start_codepulse_desktop.bat`、桌面上的 **CodePulse 客户端** 快捷方式，或 `.venv/Scripts/pythonw.exe -c "from codepulse.desktop_glass import main; main()"`。每次启动显示未选择会话的首页，保留工作区和历史会话，点击后再进入。
- **工作区**：按提供的 Aether 原型重建三栏界面。左侧常驻新任务、项目、最近会话与设置，中间处理对话，右侧按需展开右侧栏；项目使用独立网格工作区。
- **设置**：回复生成期间也可从侧栏、文件菜单或 **Ctrl+,** 打开设置；回复继续接收，关闭设置即可返回。模型连接、工具开关与权限的修改用于后续对话，当前运行的 Agent 保持原有配置；外观调整即时生效。
- **外观**：白色 / 黑色两套主题，采用原型中的蓝色强调；输入区、菜单、弹窗与文件面板共用语义配色。「设置 → 外观与主题」切换主题，「字体与排版」调整字体、字号、用户气泡与滚动条，并查看真实样张；背景图可单独选择、裁剪和调整遮罩。默认界面使用系统中文无衬线字体；已有字体偏好保留。设计说明见 [桌面端重设计](docs/desktop-redesign-2026-10.md)。
- **对话**：流式回复、Markdown 渲染（代码块用 Consolas），模型输出的单个换行保留；等待模型时显示经过秒数，首包 300 秒、之后连续 120 秒无可显示事件时自动结束等待并提示。
- **必要澄清**：`ask_user` 在输入区显示紧凑的选择卡，优先提供三个编号选项并支持自由说明；提交后在同一会话继续原任务。可收起卡片，通过“回答问题并继续”重新展开，或直接发送普通消息回答。等待期间显示“等待你回答”，历史会话重新打开时可恢复问题。常规可逆的实现选择由 Agent 自行判断，已有语言、界面等要求不重复询问。
- **模型与权限下拉**：桌面输入框提供 **默认权限** 和 **完全访问** 开关。默认直接执行项目内读取、常规只读检查、天气和网页查询；文件修改、其他命令及外部操作按规则请求批准。完全访问减少操作审批；明确拒绝规则、危险命令拦截、工具禁用和角色范围仍然生效。终端另保留帮我批准和规划模式，详见 [权限模式](docs/permission-modes.md)。
- **上下文圆环**：模型名左侧显示当前上下文占窗口比例（超过自动压缩阈值的 80% 变琥珀色、达到阈值变红），悬停显示单行气泡，例如 `44.0% · 132.1K / 300.0K 上下文已使用`，小三角对准圆环，移开自动关闭。
- **模型配置热加载**：直接修改当前工作区或所继承的全局 `config.yaml` 后，模型列表、上下文额度与悬浮提示自动更新，无需重启；生成或 Skill 执行期间延后应用，下一轮请求使用新配置。配置无效时保留上次有效值，对话与未发送草稿不会重置。显式 `context_window` 优先于模型默认值，未知模型默认 200K；填写更大额度不会扩大服务商的实际限制。
- **会话**：新建 / 恢复 / 停止生成 / 更换工作目录；左侧「最近」可搜索，右键重命名、导出 Markdown 或 JSON、删除；与终端共用 `SessionController` 与 JSONL 格式，但**会话存储按客户端分域**——终端写 `<项目>/.codepulse/sessions/<id>/`，桌面端写 `<项目>/.codepulse/sessions/desktop/<id>/`，两端的对话记录互不出现；旧 JSON 历史在续聊时迁移且保留原文件。
- **项目**：左侧「项目」进入项目工作区，通过「添加项目」追加文件夹（重复路径不会重复添加），点击项目卡片开始任务；右键项目卡片可置顶、编辑显示名称、创建 / 切换分区、在资源管理器中打开、归档聊天和移除项目。置顶、名称、分区与归档状态重启后保留；归档聊天可从同一菜单恢复，移除项目只从侧栏移除，文件和聊天历史保留，重新添加文件夹即可找回。最近会话与未发送草稿按项目分别恢复，重开客户端后保留，历史存放在各项目自己的 `.codepulse/sessions/desktop`；切换前无法保存时会留在原项目并显示原因。
- **附件**：**＋** 菜单含文件、目标、计划与反馈；可直接拖入 PDF、Word（`.docx`）、Excel（`.xlsx` / `.xlsm` / `.xls`）、文本和图片。文档在后台读取正文与表格，读取时显示附件进度并暂缓发送；移除附件或切换会话后不会把旧结果加入新会话。文档源文件 ≤ 32 MB，提取文字 ≤ 96 KB；文本单文件 ≤ 96 KB；文档与文本合计最多 4 个、总文字量 ≤ 192 KB，超长文档会明确提示截取。旧版 `.doc` 需另存为 `.docx`；加密 PDF 需先解密；扫描 PDF 自动本地 OCR（最多 20 页、60 秒页间预算），公式与图表可由视觉模型按页核对。图片 ≤ 4 张、源文件 ≤ 20 MB 与 4000 万像素、最长边自动缩至 2048 像素、转换后 ≤ 5 MB（动画取第一帧）；支持拖入与 **Ctrl+V** 粘贴截图，随会话保存，恢复 / 编辑 / 重试仍可用，并以真实视觉输入发送（模型需支持图片）。目标按工作文件夹保存在本机；计划模式限制为只读调查与制定方案；反馈作为当前会话消息发送给模型。
- **过程与变更**：工具记录含计时、状态、命令输出与退出码、编辑行数增减（`+3 -1`），回复结束自动折叠；改过文件的回合补一张变更汇总卡（`已编辑 N 个文件 +A -D`，以本轮开始前的检查点为基准），支持查看统一 diff 与一键撤销（同 `/rewind`，先确认）。
- **内嵌右侧工作区**：顶部「右侧栏」或 **Ctrl+B** 展开 / 收起，与聊天并排并可拖动分界线调整宽度。成功创建或修改文件时自动展开，普通问答不会触发。面板可复制内容、另存文件、查看图片和代码；项目目录可按需显示，支持展开、按相对路径搜索和多标签只读预览；默认打开文件预览区，点击图片后居中显示，并按项目记住上次预览文件、恢复目录展开与选中位置；**＋** 可打开本地文件，预览不会自动添加为聊天附件。图片支持适应 / 原始尺寸、按钮或 **Ctrl+滚轮** 缩放、同目录上一张 / 下一张与另存为；**变更**页显示当前会话相对最早保留检查点的真实文本差异。工作区跟随应用主题自动切换明暗，记住宽度、开关与目录显示偏好；窄窗自动收起目录，设置页打开时暂时隐藏工作区。文本预览最多显示前 2 MB，搜索跳过依赖与缓存目录并限制为 500 个结果。
- **设置中心**：左下角「设置」、`Ctrl+,` 或 `/settings` 打开偏好工作区，使用纵向分类：工作方式 / Agent 与模型 / 外观与主题 / 工具能力 / 字体与排版 / 快捷键与偏好。所有设置项**即改即存**：外观与背景即时预览并写入本机配置，模型接入、权限与工具开关改动后立刻生效；没有「保存 / 放弃」这一步。保存失败时页面保持原样，并在页脚显示原因。模型连接测试在后台运行，结果在页面内显示。
- **共享运行时**：CODEPULSE.md 指令、记忆索引、Hook、文件检查点、Skill、子 Agent、MCP、团队与 Worktree 全部可用；每轮消息前创建检查点，`/rewind` 可回滚项目代码。
- **性能**：打开历史会话首屏只渲染最近一批消息（约 48 条 / 60000 字符），更早的用对话顶部的**加载更早消息**（终端 `Ctrl+O` / 点击顶部提示行）分页；单条超长正文、思考与工具输出先给预览，展开再看全文；档案 ≥ 4 MiB 或首屏工作量超预算时转到工作线程，界面不卡。职责划分与存储规则见 [会话与项目运行时](docs/session-architecture.md)。

## 模型配置

内置 provider 目录收录 Anthropic、OpenAI、DeepSeek、Moonshot、通义千问、智谱、硅基流动、OpenRouter、Gemini、Ollama，以及通用的**自托管 / OpenAI 兼容端点**（vLLM、SGLang、DeepInfer、LM Studio 等），预置**协议 / 端点 / 密钥环境变量 / 上下文窗口 / 能力**，两行即可接入：

```yaml
providers:
  - use: deepseek            # 协议、base_url、DEEPSEEK_API_KEY 全部自动补齐
    model: deepseek-flash
```

- `use:` 写错时会列出全部可用项；目录没收录的服务仍可用完整写法接入（`name` + `protocol` + `base_url` + `api_key` + `model`），老配置照常工作。
- **能力声明** `capabilities`：解析优先级为**显式声明 > 目录预设 > 协议默认**；声明里没有 `thinking` 的协议即使配置了也会被忽略并告警，而不是等 API 报错。
- **参数控制面**：`temperature` / `top_p` / `timeout` / `max_retries` / `headers`（支持 `${ENV}`）/ `params`（请求体透传）；思考模式支持“使用模型默认 / 开启 / 关闭”，按模型分别处理采样参数。DeepSeek 思考模式下省略 temperature、保留有效的 top_p；详细规则见 [运行时说明](docs/inference-runtime.md)。
- **输出预算**：`max_output_tokens` 显式写了就照用；没配时按模型推导——DeepSeek V4 思考默认开启，按官方档位取 8192（不思考）/ 65536（思考）/ 131072（max effort），其余模型仍是 4096。推导值不落盘，换模型自动跟着变。

**桌面端可视化接入**：**设置 → 模型**（空输入框按 **←**）选服务商 → 填 Key → **先测后存**。改动先落草稿，保存时**原子替换且只替换 `providers` 段**，MCP 与功能开关等其他配置原样保留；「测试连接」会真发一次最小请求（关闭思考、输出预算压到 32 token），失败按认证 / 限流 / 上游 / 网络 / 超时等给原因。设置页底部会显示将写入的完整路径。

<details>
<summary>可配置项与操作步骤</summary>

| 分组 | 字段 | 说明 |
| --- | --- | --- |
| 必填 | 模型名 | 下拉给候选；内置或在线获取到目录时会校验，缺失目录的服务可手动输入 |
| 必填 | API Key | 支持 `sk-…` 直填或 `${ENV_VAR}` 从环境变量读；可点「显示」核对 |
| 必填（自定义接入） | 协议 | `openai-compat`（中转站通用）/ `openai`（Responses）/ `anthropic`（Messages） |
| 必填（自定义接入） | 接口地址 | 中转站一般要带 `/v1`；内置目录已预填 |
| 选填 | 显示名 | 只影响界面显示；留空用服务商名 |

上下文窗口与模型能力默认自动识别，无需逐项选择。自动执行轮次、输出预算、超时与采样策略由程序管理，不在设置页提供调节项。编辑模型连接会保留配置文件中已有的生成参数与显式元数据覆盖。

1. **添加**：点「＋ 添加模型」，在列表里选服务商（条目上标了协议和是否要 Key），或选最后一条「自定义」。
2. **填参数**：内置服务商通常只差一个 Key；上下文窗口与模型能力自动识别，API 地址可直接修改。
3. **测试连接**：真发一次最小请求，连接与 Key / 模型名 / 端点错误在这一步就能发现。
4. **保存 / 切换**：点「确定」才写盘；点「使用」或用输入框下方的模型下拉切换，圆环与上下文窗口立即对齐。
5. **改 / 删**：「编辑」带现有值打开表单，「删除」至少保留一条。

</details>

## 操作

- **Enter** 发送，**Alt+Enter** 换行；**/exit** 或 **Ctrl+C** 退出；配置多条 provider 时启动会出现方向键选择列表。
- **PageUp / PageDown** 翻页浏览长篇输出。向上滚动时自动跟随会暂停（模型继续生成，只是不把视线拽回底部），回到底部自动恢复。
- 输入 `/` 显示命令补全（**↑/↓** 选择，**Enter/Tab** 执行，**Esc** 关闭并保留输入）；**↑/↓** 在输入区内回忆发送过的提示词。
- **粘贴图片**：**Ctrl+V** 由终端处理、只送文本；剪贴板里是截图（只有位图）时按 **Ctrl+P** 或 **/paste**——图片存成 `.codepulse/attachments/pasted-*.png`，输入框里只插一行路径，模型在声明视觉能力时用 `read_image` 工具按需读取（剪贴板里复制的是图片文件则直接用原路径，不复制第二份）。粘贴进来的图片文件路径会自动收敛成相对路径。**Ctrl+A** 全选输入框，方便长文本整体替换或重来。
- **Ctrl+K** 或 **/help** 打开命令与快捷键总览；**/status** 模式、用量、工具、记忆、模型与目录；**/session** 会话 ID 与存档路径。
- **/clear** 开新会话（保留旧存档）；**/resume [id]** 恢复历史会话（别名 **/r**、**/history**、**/sessions**），列表支持搜索。
- **/review** 用隔离的审查 Skill 执行代码审查并回流结果；**/skill** 列出可用 Skill（内置 `research`、`writing`、`documents`、`spreadsheets`、`commit`、`review`、`test` 自动注册为命令）。
- **/hooks** 按事件分组列出已加载的 Hook 与来源；**/agents** 列出子 Agent 角色；**/tasks** 列出后台任务，**/task info|cancel <id>** 查看或取消。
- **/mcp** 查看已连接的 MCP Server 与工具数量；**/memory** 列出记忆文件，**/memory list|rebuild** 查看或重建索引。
- **/compact** 手动生成上下文摘要（**Esc** 可取消）；**/rewind** 选择检查点，恢复代码、对话或两者。
- **性能挡位**：**Ctrl+G** 在输入框内打开纯键盘选择器（**↑/↓** 选择、数字 **1/2/3** 直选、**Enter** 确认、**Esc** 取消），当前档位显示在状态栏右侧的 **⚡ 徽标**（`⚡ 均匀`）上，不再单独占一行；**/capability [fast|balanced|thorough|next|prev]** 同样可查看或切换。三档与桌面端共用一份口径：快速档把单轮输出压到 1024 token 并注入精简指令，均匀档沿用配置原值，极致档放大到 8192 并注入详尽指令。
- **/plan** 进入规划；**/do** 恢复默认权限并开始实施；终端 **Shift+Tab** 循环切换权限模式（默认权限 → 帮我批准 → 规划 → 完全访问，切完输入框下方会亮出四档位置几秒钟，不接管按键）；**/permission** 列出四档说明；**/permission [mode …| reload]** 直接切换或重载规则。
- 权限确认使用 **↑/↓、Enter** 或数字 **1/2/3**；**Esc** 拒绝当前操作，**Ctrl+C** 取消本轮。
- **/teams**（别名 **/team**）或 **Ctrl+T** 打开团队窗口（状态、工具调用、用量、Worktree 与退出）；**/worktree** 管理隔离副本。
- **/settings** 或空输入框按 **←** 打开设置中心；偏好保存到 `.codepulse/settings.yaml`，只含 provider、界面与工具偏好，API key 仍只从 `config.yaml` 或环境变量读取。
- **/model** 在输入框上方打开模型选择面板：**↑/↓** 选择、直接打字按模型名 / provider 过滤（**Backspace** 删字、**Ctrl+U** 清空）、**Enter** 切换、**Esc** 取消；当前模型带 **✓ 当前使用** 标识，切换后状态栏与偏好同步更新。有对话历史时会先确认（切换会开启新会话），**/model <序号|名称>** 可直接切换。
- **流式详情（排错向）**：状态行在工具循环里补 **第 N 轮**（token 用量已经在状态栏常驻，不再重复）；工具行右侧定格 **状态与耗时**（`⠋ 1.1s` → `✓ 2.3s`）；**失败的工具**才补结果行，带 **退出码与 `+A -D`** 行数增减（run 输出自动拆开 stdout / stderr，长输出显示首尾，JSON 结构不再糊在界面上，与桌面端工具记录同口径）；回复结束的耗时行带 **首字延迟、轮次数与本轮用量**；出错时错误行带异常类名（如 `[NetworkError]`）与「模型 · 第几轮 · 已运行」诊断行；自动重试以琥珀色 **⟳** 提示，与普通 `[上下文]` 提示区分。
- **上下文占用与变更汇总（对齐桌面端）**：状态栏左侧在模型与权限之后显示 **`ctx 44% (132.1K/300.0K)`** 上下文窗口占用（对应桌面端模型名左侧的上下文圆环，超过自动压缩阈值的 80% 变琥珀色、达到阈值变红）；一轮改过文件时，回合结束补一张变更汇总——**`✎ 已编辑 N 个文件 +A -D`** 加逐文件明细与 **`/rewind`** 撤销提示（对应桌面端的变更汇总卡）。

## 工具与权限

默认提供 12 个可开关工具：`read`、`read_image`、`generate_image`、`generate_video`、`write`、`edit`、`run`、`find`、`search`、`web_search`、`web_fetch`、`get_weather`，另有结构化澄清工具 `ask_user`。模型按「请求工具 → 执行 → 带结果续答」循环，同轮只读工具并发、写入和命令按序，直到模型结束、用户取消或达到工具轮上限（由内部策略统一管理，达到护栏后可继续任务）。成功结果直接回传正文（省 token、代码类输出不再经 JSON 转义），失败结果带 `is_error` / `code` / `content` 包装保证跨协议可辨；文件与搜索有大小和数量上限（`find` / `search` 返回相对当前工作目录的路径），命令有超时和退出码。`read_image` 支持 PNG / JPEG / WebP / GIF，单张 ≤ 5 MiB；只有当前模型声明 `vision` 能力时才会进入本轮工具清单。

工具名全用短英文（`read` / `write` / `edit` / `run` / `find` / `search`），终端与桌面端显示的就是这些名字本身。改名前的旧名（`read_file`、`write_file`、`edit_file`、`bash`、`glob`、`grep`）仍然被识别——旧配置里的工具开关、角色定义的 `tools` 白名单、自己写的权限规则都不用改。

图片生成与聊天共用 **设置 → 模型** 中的模型列表：添加一次即可同时用于聊天与生图调用，无需选择用途或额外开启能力，两种调用共用模型 ID、API 地址与密钥。存在多个模型时可以单独设置默认生图模型，`image_generation.provider` 引用该模型的标识；没有指定时自动使用列表首个模型。实际出图需要所选模型和服务支持 `POST /images/generations`。旧版 `providers[].purpose: image` 不再限制模型用途，原生图默认模型仍会保留；项目中没有生图设置时仍可继承用户级生图配置。旧版独立 `image_generation` 地址、密钥和模型仍可直接使用，在设置中编辑后再迁移，保留尺寸、画质与超时设置；仅打开设置不会改写配置。旧版 `enabled` 字段不再控制此能力。

例如请求“做一个咖啡店首页，生成一张横幅配图，保存到 public/images/hero.png 并在页面引用”。Agent 按需调用 `generate_image`，校验返回的真实图片，保存后把实际路径和尺寸带入后续工具轮，桌面右侧自动预览（受“按需展开右侧栏”设置控制）。支持 PNG / JPEG / WebP，每次一张、最多 20 MiB / 4000 万像素，不覆盖已有文件；生成素材纳入会话文件撤销。未配置或失败会返回明确错误，不伪造图片路径。生图服务可能单独计费，超时或网络中断不自动重试，先检查服务记录再决定是否重试。需要图像编辑、供应商专有协议或流式生图时应另接对应适配器。

`get_weather` 为应用内置天气查询，在普通聊天和任意项目里均可用，无需配置天气 MCP 或密钥。按用户原文精确核对城市、省份，返回未来七天逐日预报及来源。遇到天气问题优先使用它，避免普通搜索结果不相关时提前放弃。已有天气 MCP 配置保持可用。

`web_search` 默认无需密钥：中文查询先走 360、英文查询先走必应，任一家无可用结果就换另一家，再对首选服务做两次有限关键词改写（`CODEPULSE_SEARCH_PROVIDER=auto|360|bing|tavily` 可固定服务）。设置 `TAVILY_API_KEY` 后优先用 Tavily，并直接复用其返回的正文。结果先过质量检查：人物等精确对象要求核心名称在标题/摘要/正文真实出现，泛化查询要求命中足够多的关键词，命中后自动读取前两条来源的正文并附带节选；确实查不到时返回 `insufficient_evidence` 而不是把无关结果当答案。`web_fetch` 读取公开网页正文，限制响应大小、重定向次数与公共网络地址；不运行网页脚本、不登录。两端设置均可单独关闭联网工具；默认权限和规划模式也直接执行内置天气、搜索及公开网页读取，明确拒绝规则始终优先。桌面过程行显示搜索关键词、真实状态、来源数量与已读取的正文，展开可查看来源摘要；模型按提示在回答中引用原始链接。使用方法见 [网页搜索](docs/web-search.md)。

人物/主播介绍用 `intent=person`：找到同名账号后还会补查一次简介、代表内容与人气线索，并在预算内读取最多 4 条来源。模型应优先介绍有证据支持的主要候选，再简述同名情况；用户指定的平台优先，不将搜索排名、粉丝数、视频播放量和直播热度混成人气榜。快速档仅控制表达篇幅，不省略必要的检索核实。

**命令超时**：单条 run 命令默认最长 **120 秒**（旧版是 30 秒）。构建、测试、安装这类长命令经常超 30 秒，被打断后模型只能拆成多条重跑，每次重跑都多一整轮模型往返——这是"检查一个项目要几分钟"的主要来源。可以：

- 让模型在单条命令上显式给 `timeout` 参数（秒，1–1800），例如 `{"command": "npm run build", "timeout": "600"}`；
- 用环境变量 `CODEPULSE_BASH_TIMEOUT` 调整默认值（如 `CODEPULSE_BASH_TIMEOUT=300`）；
- 超时会**终止整个进程树**并带回已捕获的 stdout / stderr，命令不会变成孤儿。

| 模式 | 读取 / 搜索 | 写入 / 编辑 | 命令 |
| --- | --- | --- | --- |
| default | 允许 | 确认 | 确认 |
| acceptEdits | 允许 | 允许 | 确认 |
| plan | 允许 | 拒绝普通文件（规划文件例外） | 拒绝 |
| bypassPermissions | 允许 | 允许 | 允许 |

以上决策受危险命令黑名单、项目路径边界与 deny 规则约束。

- **规则文件**：`~/.codepulse/permissions.yaml`、`.codepulse/permissions.yaml`、`.codepulse/permissions.local.yaml`。用户级文件直接生效；项目级和本地级文件里的放行规则、`additionalDirectories` 在用户确认前不生效（拒绝规则始终生效），本地文件的 `defaultMode` 也需确认。确认绑定文件内容指纹，文件改动后需重新确认；项目自带 `permissions.yaml` 的 `defaultMode` 即使确认也不生效，避免克隆一个仓库就直接进入全自动模式。`settings.yaml` 的 `permission_mode` 偏好优先；任意层 deny 优先于 allow。用 `/permission policies` 查看待确认配置与确认命令，`/permission trust <project|local> <指纹>` 确认，`/permission revoke <scope>` 撤销；规则改动后 `/permission reload` 或重启生效。
- **命令链放行**：`Bash(git *)` 这类通配规则对 `&&` 串联的命令按段生效——**每一段**都必须命中 allow 规则才放行，`git status && 其他命令` 不会因为首段是 git 而整串通过；含管道、命令替换或重定向的命令拆不出段，其余照常询问。确认面板保存的精确授权（`match: exact`）按整串原文匹配，链式命令、指定 `shell` 的命令（存成 `[shell] 命令`）同样按整串生效，不会外溢到同前缀的其他命令。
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
- 接近上下文窗口时调用当前模型生成九部分摘要，补上最近五个成功读取的文件快照、当轮完整工具定义与重读提示，并保留近期原文和完整工具配对；摘要前完整历史归档到本客户端会话目录下的 `compactions/`，工具结果在同会话的 `tool-results/` 中。
- 摘要失败或取消保留原历史；自动摘要连续失败三次暂停（`/compact` 与超限恢复可绕过）；主请求超限先压缩再检查预算，只重试一次；自动 / 手动压缩都会在对话里留下记录。
- 自动阈值为窗口减 33,000 tokens，小窗口取一半；未知模型按协议回退（Anthropic 200,000、OpenAI 兼容 128,000）；估算参考 API usage，并用字符数 / 3.5 估算变化，不是精确 tokenizer。

**跨会话记忆**：

- 启动时按项目根 `CODEPULSE.md`、项目 `.codepulse/CODEPULSE.md`、用户 `~/.codepulse/CODEPULSE.md` 的顺序加载约定，支持 `@include`（限制嵌套深度，检查循环与路径越界）。
- 项目笔记在 `.codepulse/memory/`，用户笔记在 `~/.codepulse/memory/`；自然完成的对话每五轮或出现明确记忆信号时，在后台调用当前模型提取长期笔记（额外消耗 token）；系统提示只注入最多 200 行 / 25KB 的记忆索引。
- 消息实时追加到本客户端的会话档案（终端 `<项目>/.codepulse/sessions/<id>/conversation.jsonl`，桌面端 `<项目>/.codepulse/sessions/desktop/<id>/conversation.jsonl`），恢复时跳过坏行并截掉未完成的工具链，旧 JSON 会话仍可恢复。`/rewind` 的文件备份只覆盖内置写入 / 编辑工具，不覆盖 shell 命令与外部 MCP 的文件修改。

## 扩展机制

### Skill

Skill 是含 YAML frontmatter 与 Markdown SOP 正文的 `SKILL.md` 目录，按内置、用户级 `~/.codepulse/skills/`、项目级 `.codepulse/skills/` 扫描（同名项目覆盖用户、用户覆盖内置），每个自动注册为斜杠命令，`$ARGUMENTS` 替换为命令参数，修改后下次执行热加载；坏文件只记警告并跳过。

- `inline` 注入当前会话；`fork` 在隔离对话中运行、完成后只回流 assistant 结果；`allowed_tools` 在 fork 中是真正的工具白名单，`tool.json` 可声明专属脚本工具。
- 系统工具 `load_skill` 按需激活完整 SOP；`install_skill` 通过 zip URL 安装（下载 ≤ 50MB、解压 ≤ 100MB、≤ 2,000 个条目，防路径穿越 / 盘符路径 / 符号链接），完成后立即重载目录与命令。

### Hook

把「触发条件明确、动作固定」的重复劳动交给生命周期事件。规则写在 `.codepulse/hooks.yaml`（项目级）或 `~/.codepulse/hooks.yaml`（用户级），两层叠加合并；启动期一次性加载并逐条校验，写错的规则只打一行 stderr 并跳过。示例见 [.codepulse/hooks.yaml.example](.codepulse/hooks.yaml.example)。

- 一条规则是「事件 + 条件 + 动作」：11 个事件覆盖会话 / 轮次 / 消息 / 工具 / 上下文 / 通知六类；条件与权限规则共用一套匹配语法（`==` / `!=` / `=~` 正则 / `~=` find，以及 `all_of` / `any_of`）；动作有 shell、prompt（注入提醒，不进对话历史）、http、subagent（占位）四种。
- `PreToolUse` 与 `UserPromptSubmit` 是仅有的两个拦截点：工具被拦下时拒绝原因作为工具结果回灌给模型，用户消息被拦下时输入框内容保留、可改后重发。拦截信号有两种等价写法——shell 动作 `exit 2`（stderr 作为原因）或 `reject: true`（动作输出作为原因）。
- 执行控制：`only_once`（会话内只跑一次，`/clear`、`/resume` 时重置）、`async`（后台执行，拦截类事件不允许）、`timeout`（shell / http 最长执行时间）；Hook 自身失败只记日志，不中断主流程。`/hooks` 查看已加载规则与来源文件。

### SubAgent 与后台任务

主 Agent 通过唯一的 `Agent` 工具按 `subagent_type` 委派：子 Agent 有独立对话、工具集与权限边界，干完把结果交回，中间过程不污染主对话；隔离的是对话、权限账本、文件读缓存与 token 计数，共享 provider、工具注册表、Hook 引擎与文件系统。

- **定义式**（指定 `subagent_type`）：从空白对话 + 角色正文启动，默认前台同步，最终文本作为工具结果返回；角色写在 `.codepulse/agents/*.md`（项目 > 用户 > 内置），frontmatter 支持 `tools` / `disallowedTools` / `model` / `maxTurns` / `permissionMode` / `background`；内置 `Explore`（只读探索）、`Plan`（只读规划）、`general-purpose`（全能力）。
- **Fork 式**（留空）：克隆当前对话历史并注入 `<fork_boilerplate>`，无条件后台执行，结果经 `<task-notification>` 异步回传；前缀与父对话一致，prompt cache 因此能命中。
- 工具过滤四层叠加（全局禁止嵌套、自定义角色限制、后台白名单、角色白黑名单）；后台任务用 `run_in_background: true` 显式启动，或前台跑满 120 秒自动切后台；用 `TaskList` / `TaskGet` / `TaskStop` / `SendMessage` 或 `/agents`、`/tasks`、`/task info|cancel` 查询操控；`enableSubAgentBackground: false` 可整体关闭后台能力。任务只活在内存里，退出即结束。

示例角色见 [.codepulse/agents/security-reviewer.md.example](.codepulse/agents/security-reviewer.md.example)（复制成 `.md` 即生效）。

### Agent Teams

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

**桌面 UI（Qt）测试必须与其余测试分开跑**：同一 pytest 进程里多次建窗 / 销毁会出现 PySide6 / Windows 平台的内存损坏（`Windows fatal exception: access violation` 或 `0xc0000374`，崩点随机），不是用例失败。

分组由 `scripts/run_regressions.py` **按测试模块是否 `import PySide6` 自动判定**（import 了 Qt 测试模块的也算），每个模块单独一个进程。不要改回文件名前缀或手写清单——清单会随新增测试过期，漏进 core 组的 Qt 用例会重新产生上面那些假失败：

```bash
.venv/Scripts/python scripts/run_regressions.py --group core      # 纯逻辑测试
.venv/Scripts/python scripts/run_regressions.py --group desktop   # Qt 测试
```

`.github/workflows/tests.yml` 跑的就是这两条，另有 `lint` 作业执行 `uvx ruff@0.17.2 check src tests scripts`；本地装了 ruff 时可用同一条命令自查（规则集只覆盖语法错误、未定义名等确定性错误，不含风格规则）。

> 注意：非桌面那一组跑完时，pytest 会批量清理 `%TEMP%\pytest-of-*` 下的临时目录；如果环境里装了拦截批量删除的钩子，可能在**打印汇总行之前**被打断（退出码 1，但用例已跑完）。想拿到失败清单可加 `-v --tb=line`，或先用 `--basetemp` 指定一个干净目录。

本机已知的环境相关失败（与代码无关，可忽略）：`test_permission.py::test_path_sandbox_resolves_symlink_and_new_children`、`test_worktree.py::test_setup_symlinks_large_dirs`（Windows 未开开发者模式时无法建符号链接）、`test_team.py::test_mailbox_concurrent_send_and_consume`（文件锁）。

## 项目结构

运行代码在 `src/codepulse/`，离线测试在 `tests/`，设计与审计文档在 `docs/`。

命令框架 `codepulse.command` 不依赖 Textual，提供命令元数据、注册表、解析器与 UI 协议；本地查询、界面动作、提示词三类命令共用注册中心，命名冲突在注册时检测，帮助与补全取自同一注册表。名字匹配大小写不敏感，未知命令与非法参数只报错、不会作为提问发给模型；模型忙碌时仍可运行无参的 `/help`、`/status`、`/memory`、`/permission`、`/session`。`/config`、`/?` 继续可用。

## 文档

- [连接另一台电脑生成视频](docs/comfyui-video-generation.md)：沿用 ComfyUI 地址，独立配置视频工作流，下载真实视频并在右侧播放预览。

- [连接另一台电脑生成图片](docs/comfyui-image-generation.md)：填写 ComfyUI 地址，自动读取最近成功的生图工作流，将图片保存到当前项目；保留手动导入入口。
- [终端界面与核心功能的接口边界](docs/ui-core-boundary.md)：调用链、可复用接口与桌面界面的拆分顺序。
- [桌面端 UI 组件审计](docs/ui-component-audit.md)：77 个组件的「触发 → 数据 → 状态 → 反馈」闭环盘点与修复记录；回归 `tests/test_ui_audit_fixes.py`。
- [桌面主题与外观设置](docs/theme-settings.md)：应用级 `preferences/*` 是已保存偏好的唯一来源，项目里的 `.codepulse/settings.yaml` 只作兼容副本；含预览 / 保存 / 恢复与失败回滚规则。
- [会话与项目运行时](docs/session-architecture.md)：会话与项目的职责划分、存储规则与切换路径。
- [桌面端 ↔ 终端版功能同步审计](docs/terminal-parity.md)：两端能力逐项比对、缺口补齐记录与"界面形态差异"清单。
- 界面完整性守卫 `tests/test_ui_completeness.py`：运行时枚举窗口内全部可交互控件，断言没有「画得出来但没接处理器」的控件。
- 会话隔离守卫 `tests/test_session_switch_flicker.py` + `tests/test_settings_are_app_level.py`：新建 / 切换会话只重置会话本身，设置、模型、权限与主题跨项目切换保持不变，也不再闪空欢迎页。
- 双端会话隔离守卫 `tests/test_client_session_isolation.py`：终端与桌面端在同一项目下各自写自己的会话存储，一端的记录不出现在另一端的列表里，删除 / 过期清理也只作用于本端。
- 提示气泡与悬停卡（`desktop_tooltip.py` / `desktop_popup.py`）：样式在 `Polish` / `Show` / `StyleChange` 上幂等补挂；位置只跟锚点几何有关（`codepulseTipSide` 可固定方向），会话悬停卡固定贴行右侧。回归 `tests/test_desktop_tooltip.py`。
