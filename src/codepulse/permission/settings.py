"""Configuration names shared by permission UIs and integrations.

三张表分工明确，避免同一个档位在状态栏、设置页、`/permission` 输出里三种说法：

- ``MODE_LABELS``：完整名称，给"写得下"的地方（设置页、命令输出）；
- ``MODE_SHORT_LABELS``：窄处（状态栏、切换回显条）用的短名；
- ``MODE_DESCRIPTIONS``：一句话解释这一档放行了什么。
"""

PERMISSION_MODES = ("default", "acceptEdits", "plan", "bypassPermissions")

MODE_LABELS = {
    "default": "请求批准",
    "acceptEdits": "帮我批准",
    "plan": "规划",
    "bypassPermissions": "完全访问权限",
}

MODE_SHORT_LABELS = {
    "default": "请求批准",
    "acceptEdits": "帮我批准",
    "plan": "规划",
    "bypassPermissions": "完全访问",
}

MODE_DESCRIPTIONS = {
    "default": "常规只读检查自动执行；写入、其他命令和联网查询需要确认",
    "acceptEdits": "自动写入、联网查询及项目测试/构建/检查（会执行项目代码）；其他命令需要确认",
    "plan": "只允许规划文件写入",
    "bypassPermissions": "不受限制地访问互联网和电脑上的任何文件",
}
