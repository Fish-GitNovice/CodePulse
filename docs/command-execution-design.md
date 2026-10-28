# 命令执行与自动批准

## 问题与依据

2026-10-23 排查时，现有工具与权限测试的基线为 110 项通过，并非所有命令都无法启动。历史会话中能确认的失败包括旧版本拒绝 `timeout` 参数、对非 Git 目录执行 Git 命令、嵌套命令引号错误以及测试/依赖检查返回非零退出码。截图只包含折叠标题，不能据此确定每一次失败的根因。

设计参考通过 Context7 读取的 Claude Code 官方资料：安全操作自动处理，其余操作走权限判定；复合命令的各段必须分别检查。CodePulse 没有操作系统级命令沙箱，因此没有照搬“沙箱内命令全部自动执行”。

- [Claude Code 权限说明](https://code.claude.com/docs/en/permissions)
- [Claude Code 官方更新记录（复合命令权限修复）](https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md)
- [Microsoft PowerShell 参数说明](https://github.com/MicrosoftDocs/PowerShell-Docs/blob/main/reference/7.7/Microsoft.PowerShell.Core/About/about_Pwsh.md)
- [Microsoft PowerShell 外部程序退出码](https://github.com/MicrosoftDocs/PowerShell-Docs/blob/main/reference/7.7/Microsoft.PowerShell.Core/About/about_Error_Handling.md)

## 执行职责

用户要求修复或实现时，Agent 自己调用工具调查、修改和验证。权限批准交由应用界面处理，不让模型先用正文或 `ask_user` 再询问一次。不把命令列表交给用户逐条运行；仅在需要用户登录、提供凭据等工具无法完成的交互时请求必要帮助。

`run` 保留原来的平台默认解释器：Windows 为 cmd，其他系统为 sh。新增可选 `shell` 参数，支持 cmd、powershell、pwsh、sh、bash，并在运行环境中列出 PATH 中实际可用的解释器与项目 Python。

PowerShell 示例：

```json
{"command": "Write-Output '你好'; (Get-Location).Path", "shell": "powershell", "timeout": 30}
```

PowerShell 以独立进程启动，禁用 profile 和交互输入；使用 UTF-16LE EncodedCommand 传递已经批准的原始脚本，避免经过 cmd 再转义一次。权限检查始终针对原始脚本。cmd 保留 CPython 的 shell 引号处理，防止将 `/c` 后的整段源代码再次按 CRT 参数规则转义。

工具关闭 stdin，保留原来的输出上限、超时和进程树清理。输出包含实际 `shell`、`cwd`、`stdout`、`stderr`、`exit_code`。工具不会在其他解释器中自动重放失败命令，避免重复副作用。缺少解释器与进程启动错误单独返回可读原因；失败卡片展示真实错误和部分测试输出。

## 权限行为

| 模式 | 自动执行 | 仍需确认 |
| --- | --- | --- |
| 请求批准 | 可识别的只读检查，例如 git status/log/ls-files、禁用外部驱动的 git diff、版本查询 | 写入、项目测试/构建和其他命令 |
| 帮我批准 | 原有文件写入/联网查询，加上可识别的项目测试、构建、检查 | 安装、发布、删除、任意脚本及未知语法 |
| 规划 | 保留现有只读工具约束 | run 不可用 |
| 完全访问 | 保留现有模式行为 | 显式拒绝规则与硬拒绝依然有效 |

“帮我批准”会执行项目代码，包括测试钩子和构建脚本；界面描述明确这一点。它是对受信任项目的执行授权，不是文件系统或网络隔离。

当前识别 pytest / python -m pytest、npm/pnpm/yarn 的 build/test/lint/typecheck/check，以及 ruff check。命令选项采用有限集合；未知参数回到确认流程。例如 `ruff check --fix`、`pytest --basetemp=../data`、`npm run deploy` 不会自动批准。既有精确授权与永久授权继续可用；显式选择其他解释器时使用独立的授权内容。

只自动分析 `&&` 连接的已知命令，每一段都必须满足规则。重定向、管道、变量展开、换行脚本及其他复杂 Shell 语法不自动批准。任意一段命中拒绝规则，整个调用被拒绝。项目外路径不会通过项目命令识别获得自动授权。

## 验证

`test_command_execution.py` 使用真实子进程验证解释器、中文、空格路径、原生失败码、缺失解释器、超时参数和非交互输入。`test_command_policy.py` 验证自动执行、模式边界、复合命令、显式拒绝和授权的解释器范围，并通过真实 Agent 循环确认常规检查无需弹出批准。界面回归覆盖错误输出、测试失败摘要和超时部分输出。

## 2026-10-27：执行到恢复的链路修复

这次以实际历史回执确认了额外问题：未加引号的 cmd `set NAME=value && ...` 会把分隔符前的空格纳入值；独立调用之间不会继承上一次设置；启动器退出后，后台后代持有输出管道会造成假超时；`Format-Table`、`-Format` 曾被硬拒绝规则误认为磁盘格式化。

### 参数与授权

临时环境使用结构化参数，不再依靠多层 shell 转义或跨进程状态：

```json
{"command":"mvn.cmd compile -DskipTests","env":{"JAVA_HOME":"C:\\Program Files\\Java\\jdk-21"},"timeout":120}
```

`env` 覆盖本次子进程继承的环境，不更改应用和系统环境；变量值不自动去空格、不再添加引号。变量名和值在权限层、工具直接调用和注册中心均校验，Windows 拒绝大小写重复的变量名。带环境覆盖的调用不享受只凭命令名判定的自动批准。环境与退出码策略参与精确授权指纹，永久授权仅存上下文摘要，不存环境值；工具调用本身仍按现有会话记录机制保存。

查询工具有明确“无匹配为 1”的约定时可指定：

```json
{"command":"echo text | findstr absent_pattern","expected_exit_codes":[0,1]}
```

默认仅 `[0]` 可接受。结果始终保留真实 `exit_code`，另给 `exit_code_accepted`。声明退出码不会让超时、启动失败或权限拒绝变成成功，也不会自动证明业务需求已验收。没有根据命令文本猜测退出码含义，也没有全局放宽 exit 1。

### 进程生命周期

`process_runtime.py` 由 run、shell Hook、Skill 脚本共用。它使用 Python 公共的 `SubprocessProtocol.process_exited()` 和 `SubprocessTransport` 接口，将进程退出与输出管道 EOF 分开等待；设计依据通过 Context7 核对 CPython 官方 `Doc/library/asyncio-protocol.rst`。

进程已退出时，最多额外等待 250ms 捕获尾部输出；管道仍未结束则返回 `output_complete=false` 和说明，不误报执行超时，也不杀掉已经脱离启动器的后台任务。输出缓存有界，截断单独标为 `output_truncated`。常驻服务必须将 stdout/stderr 重定向到日志：工具返回后会关闭本次捕获管道，未重定向的后代不能依赖它持续写日志。服务就绪需另查进程、端口或健康接口。

真正超时或用户取消时，仍清理正在运行的前台进程树；进程创建期间和重复取消也保留清理责任。清理等待有界，无法确认时返回 `cleanup_complete=false`，界面不会声称“已终止”。窗口隐藏行为和非交互 stdin 保持有效。超时结果现在也是完整 JSON；读取历史回执的界面和 Agent 仍兼容旧版 JSON 后附文本格式。

PowerShell 禁用进度流；CLIXML 错误提取为可读错误文本，截断或不合法 XML 保留原文，不吞掉诊断。

### 权限、展示和续做

磁盘命令按可执行位置检查，解释器脚本、命令替换仍检查；`Format-Table`、`Get-Date -Format`、`dotnet format` 不再误拦。Windows 删除规则的目标限定于所在语句，不拿后续语句的根路径误判为删除目标。实际磁盘格式化、根目录删除和原有拒绝规则继续硬拒绝；这仍是保守的静态检查，不是完整 shell 解析器或操作系统沙箱。

退出策略、输出是否完整、截断、清理状态沿 Result 传给模型和桌面详情。明确接受的空查询回执可走常规续做；输出不完整不触发常规成功的推理降档。启动命令的成功回执可以进入执行日志并在中断后复用，避免重启同一后台程序；业务完成度继续独立核验。

### 本次验证

相关回归分批覆盖 **570 项，均已通过**，包括命令、工具、Hook、Skill、权限、模型工具协议、执行恢复、工作目录隔离、安全回归及桌面详情。`test_command_lifecycle.py` 使用真实 Windows 子进程覆盖继承管道的后台启动、后台存活、精确环境值与作用域、查询 exit 1、真实失败、超时与创建期间取消、重复取消、大段 UTF-8 stdin；真实 Agent + SQLite 执行日志验证中断续做不重复启动，界面回归验证状态展示。既有子进程树清理测试改为跟踪公共 subprocess transport，保留真实父子进程终止断言；工作目录隔离测试同步新增的显式参数。

模型请求使用离线桩；没有花费 API 额度进行在线模型测试，没有宣称 token 或耗时改善的实测比例。改动需重启从本仓库启动的 CodePulse 才会加载。
