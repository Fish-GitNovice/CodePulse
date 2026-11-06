# 终端运行截图

Windows 桌面上，Agent 可调用内置 `terminal_screenshot`，在独立终端执行一次命令并保存该窗口的真实 PNG 图片。桌面设置的「工具 → 高级设置 → 执行与验收」可单独关闭此工具。更新后重启 CodePulse 才会加载新工具。

旧版默认工具列表会自动补齐一次；之后关闭该工具会保留关闭状态。自定义受限工具列表保持原样，可在设置中手动启用「截取终端运行画面」。

可以直接告诉助手：「运行这个检查，把真实终端画面截图保存到 output，不要覆盖已有截图。」模型先通过工具目录加载 `terminal_screenshot`，再调用：

```json
{
  "command": "python -c \"print('中文终端输出')\"",
  "path": "output/terminal-check.png",
  "shell": "cmd",
  "timeout": 120
}
```

`command` 原样传入解释器，不需要自行拼接 `cmd /k`、启动窗口或查找 PID。支持 `cmd`、`powershell`、`pwsh`，默认 `cmd`；解释器须已安装。命令和相对截图路径使用本次工具的工作目录，包括隔离工作树；截图只能保存到项目或受信任目录，已有文件不会覆盖。`timeout` 为 1–1800 的整数秒。

工具同时返回 `stdout`、`stderr`、`exit_code`、`timed_out`、`output_complete`、`output_truncated`、`screenshot_captured` 和成功保存的 `path`。命令退出码非零或超时时，即使图片已保存，工具仍报告失败；不要把图片存在当作命令成功。命令可能已有副作用，重试前先检查实际状态。截图后用 `read_image` 核对画面。

截图使用独立 Console Host 中截图助手自己的窗口句柄，通过 Pillow 的窗口截图接口获取窗口内容，无需按 cmd PID 猜测 Windows Terminal 的窗口，也不截图周围桌面。命令 stdout/stderr 有界地实时转发到该终端，底部标注真实退出码。命令结束后先完成截图，再关闭本工具创建的窗口；超时、取消或父进程退出会清理正在运行的命令。普通 `run` 的隐藏执行方式保持不变。

此工具适用于无需输入、能自动结束的命令。它截取终端当前可见内容，长输出可能滚出窗口；输出字段同样有容量上限，须检查截断标记。它不支持交互登录、长期服务、任意已有窗口、整个桌面或无交互桌面的服务器；不支持 Windows 以外的平台。命令权限、进程保护、拒绝规则和任务范围检查沿用现有引擎，截图不能绕过这些检查。

开发验证：

```powershell
$env:CODEPULSE_TERMINAL_SCREENSHOT_TESTS = '1'
.\.venv\Scripts\python.exe -m pytest tests/test_terminal_capture.py -q
```

原生集成测试需要解锁的 Windows 桌面，验证中文与空格路径、cmd/PowerShell、非零退出码、超时和取消后的进程清理。其余参数、权限、文件保护、图像校验和实时输出边界测试可在无桌面 CI 中运行。

实现依据：[Pillow 窗口截图接口](https://pillow.readthedocs.io/en/stable/reference/ImageGrab.html)、[Windows Console Host 参数源码](https://github.com/microsoft/terminal/blob/main/src/host/ConsoleArguments.cpp)。
