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
