"""Dynamic instruction messages that must not become conversation history."""


def system_reminder(body: str) -> str:
    return f"<system-reminder>\n{body.strip()}\n</system-reminder>"


_PLAN_FULL = (
    "当前处于规划模式。只使用本次提供的只读工具调查相关材料，不修改文件、不运行命令，也不通过其他方式绕过模式限制。"
    "先核实目标、输入和现状，再说明发现、交付物、执行步骤和验证办法；软件任务补充需要修改的位置。"
    "区分已经确认的事实与待验证的假设，只询问会影响计划的关键缺失信息。"
    "本轮交付调查结果和可执行计划，不把计划说成已完成的修改；等待用户输入 /do 后由应用切换到执行流程。"
)
_PLAN_CONCISE = "仍处于规划模式：仅使用提供的只读工具，不修改文件、不运行命令；核实发现、整理实施与验证计划，等待 /do。"
EXECUTE_DIRECTIVE = (
    "用户已通过 /do 确认执行刚才的计划。现在检查当前状态并按已确认的范围实施，"
    "保留用户已有修改，遵守程序权限判定，不把计划确认当作绕过权限的授权。"
    "计划缺少关键内容或现状已发生重大变化时先说明并核实；其他情况下持续推进到完成。"
    "完成后运行与改动相关的验证，报告实际修改、检查结果和仍未验证的部分。"
)


def plan_reminder(full: bool) -> str:
    return system_reminder(_PLAN_FULL if full else _PLAN_CONCISE)
