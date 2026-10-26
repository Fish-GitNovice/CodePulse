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
    "default": "项目内读取、常规只读检查及天气、网页查询自动执行；文件修改、其他命令和外部操作按规则请求批准",
    "acceptEdits": "自动写入、联网查询及项目测试/构建/检查（会执行项目代码）；其他命令需要确认",
    "plan": "允许只读检查、天气和网页查询；只允许写入规划文件",
    "bypassPermissions": "减少审批即可访问互联网和电脑文件；拒绝规则与危险命令拦截仍有效，命令以当前系统账号执行",
}
