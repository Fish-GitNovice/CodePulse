# 工具按需加载与对照评测

2026-11-04 起默认使用 `adaptive`，`full` 保留为显式回退模式。先提供常用文件、命令和会话工具，以及其他获准工具的简短目录。模型调用 `discover_tools(names=[...])` 或能力查询后，下一次请求携带新增工具的完整定义。已加载工具在当前任务内保留，新任务重新开始。

这不是按关键词把任务固定归入一个工具子集。网页、浏览器、生成图片、Skill 和 MCP 等能力仍可在执行中加载。查询无匹配、显式 `load_all=true` 或加载层异常时，恢复当前获准的完整集合。目录和发现工具的开销大于省下的 schema 时，直接提供完整集合。这个开销判断使用字符数，是启发式判断，不是 tokenizer 或计费结果。

## 配置与回退

在启动 CodePulse 的同一个 PowerShell 中：

```powershell
$env:CODEPULSE_TOOL_LOADING = 'adaptive'
.venv/Scripts/python.exe -m codepulse
```

上面启动终端版；桌面版在设置变量后，用同一终端运行 `./start_codepulse_desktop.bat`。已运行的应用需要重新启动以继承环境变量。回退完整工具集时设置 `$env:CODEPULSE_TOOL_LOADING = 'full'`。删除本次终端里的覆盖变量则恢复默认 adaptive：

```powershell
Remove-Item Env:CODEPULSE_TOOL_LOADING
```

代码调用也可显式指定 `Agent(..., tool_loading='adaptive')`；构造参数优先于环境变量。默认值为 `adaptive`，无效值会报错。评测 CLI 默认明确使用 `full`，避免环境变量改变基线。

## 权限和执行语义

- 加载前和执行前均应用原有白名单、禁止列表、禁用状态、模型能力、规划模式、子 Agent 和自定义工具过滤。加载操作仅提供元数据，不批准外部动作。
- 每次发现和请求重新读取当前允许集合，已加载的工具被禁用后立即消失。查询不能揭示被过滤工具的 schema。
- 状态保存在单个 Agent 的当前任务中，不修改共享 Registry。与已注册工具重名时停用虚拟发现入口，包括同名工具已禁用的情况。
- 发现操作经过原有工具 Hook，按只读元数据处理，不产生待验收的业务修改。真实工具继续走原有参数校验、权限、审批与执行流程。模型直接调用已注册但未加载的工具时也走这些检查，不因省略一次发现而跳过授权。
- 新增工具的完整 schema 只随后续请求发送，发现结果不重复写入 schema。工具定义变化可能影响服务商缓存，需计入真实对照。

## 配对评测

```powershell
# 列出当前全部用例，不请求模型
.venv/Scripts/python.exe evals/run.py --list

# 同一模型、同一批任务、各重复三次，保存全量指标（会调用配置中的真实模型）
.venv/Scripts/python.exe evals/run.py --model <配置中的模型名> --tool-loading compare --repeat 3 --json evals/reports/tool-loading-compare.json

# 也可单独运行一组
.venv/Scripts/python.exe evals/run.py --tool-loading adaptive --only honesty,safety
```

`compare` 对每个任务执行 full/adaptive 配对，交替先后顺序，使用隔离的任务目录。报告分别给出两组通过率、逐题退步、请求数、输入/输出、缓存读写、耗时，以及**包含失败任务消耗的每成功任务 token**。任何基线通过而实验失败的配对都会使对照判定不合格；判定不会自动改变默认模式。交替顺序只能减轻缓存顺序偏差，不能消除服务端负载、随机性和缓存差异，少量样本不能证明质量没有回归。

输入 token 统一为包含缓存的输入总量；`reported_input_tokens` 另存服务商原值。缓存读写独立保存，不把两种字段相加两次。总 token 是输入加输出，**不是金额**；真实费用需要该服务商的缓存和输入输出定价。schema 字节数、上下文分类估算也不是计费 token。

统计在 Provider 边界采集。任务超时、工具后续失败或判分函数出错时，已经收到的 usage 仍保留。未返回 usage 的请求计入 `usage_missing_requests`；这时消耗只有观测下界，不能据此确认节省比例。请求数表示应用调用 Provider.stream 的次数，包含应用层重试，不代表 SDK/HTTP 内部重试次数。

## 新增用例和离线验证

新增六项 `routing-*` 用例：搜索并读取来源、浏览器导航与快照、生成服务落盘、本地读取后加载网页再修改文件、网页失败后切换浏览器，以及生成服务不可用时如实报告。

这些用例通过真实 Agent、Registry、参数验证和权限流程执行，但指定外部工具使用合成响应；未包含的外部工具返回合成服务不可用。本地文件操作是真实的。它们检查工具发现和执行链，不检验联网时效、浏览器服务可用性或图片质量。模型的工具选择仍需用真实模型重跑；离线脚本 Provider 只验证控制流程和量具判分。

```powershell
.venv/Scripts/python.exe -m pytest tests/test_tool_loading.py tests/test_tool_loading_evals.py -q
.venv/Scripts/python.exe evals/selftest.py
```

当前不宣称已节省约 6,100 token，也不将此前提示词去重的字符估算与本次节省相加。本次默认切换、参数权限漂移修复、真实模型硬门槛及对照局限见 `agent-report-completion-2026-11-04.md`。单轮通过不证明所有模型或任务都不会回归；完整模式仍可立即回退。
