"""Configuration names shared by permission UIs and integrations.

三张表分工明确，避免同一个档位在状态栏、设置页、`/permission` 输出里三种说法：

- ``MODE_LABELS``：完整名称，给"写得下"的地方（设置页、命令输出）；
- ``MODE_SHORT_LABELS``：窄处（状态栏、切换回显条）用的短名；
- ``MODE_DESCRIPTIONS``：一句话解释这一档放行了什么。
"""

PERMISSION_MODES = ("default", "acceptEdits", "plan", "bypassPermissions")

MODE_LABELS = {
    "default": "默认权限",
    "acceptEdits": "帮我批准",
    "plan": "规划",
    "bypassPermissions": "完全访问权限",
}

MODE_SHORT_LABELS = {
    "default": "默认权限",
    "acceptEdits": "帮我批准",
    "plan": "规划",
    "bypassPermissions": "完全访问",
}

MODE_DESCRIPTIONS = {
    "default": "仅自动读取与查询，改文件和执行命令需确认",
    "acceptEdits": "自动改文件与跑测试，其他命令需确认",
    "plan": "仅只读查看与编写规划文件",
    "bypassPermissions": "直接联网、改文件与执行命令",
}
