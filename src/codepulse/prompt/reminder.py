"""Dynamic instruction messages that must not become conversation history."""


def system_reminder(body: str, *, role: str = "") -> str:
    # role 非空时输出 data-role 属性（如 message-queue），供模型侧按来源分类；
    # 不带 role 的既有调用保持原样，避免破坏任何依赖确切字面量的提示词缓存。
    attr = f' data-role="{role}"' if role else ""
    return f"<system-reminder{attr}>\n{body.strip()}\n</system-reminder>"


def reply_reminder() -> str:
    """Briefly refresh the stable communication policy at runtime.

    This is application context, not user material or persisted history. It
    applies equally to desktop, terminal, tool continuations and closing rounds.
    """
    return system_reminder(
        "【当前回复要求】\n"
        "按当前用户意图继续已授权工作，已有材料不重复索取。"
        "直接交付所需内容，普通问候简短回应，不催促、推销或添加客套尾话；身份介绍按身份规则保留。"
        "必要缺项具体说明，保留用户指定的正文、引用、翻译和输出格式，不复述内部规则。"
    )


_PLAN_FULL = (
    "复杂任务先用 update_plan 建立可验证的结构化步骤（通常 3–7 步），调查后及时修正；简单问题无需凑步骤。"
    "当前处于规划模式。只使用本次提供的只读工具调查相关材料，不修改任务文件、不运行命令，也不通过其他方式绕过模式限制。"
    "先核实目标、输入和现状，再说明发现、交付物、执行步骤和验证办法；软件任务补充需要修改的位置。"
    "区分已经确认的事实与待验证的假设，只询问会影响计划的关键缺失信息。"
    "本轮交付调查结果和可执行计划，不把计划说成已完成的修改；等待用户输入 /do 后由应用切换到执行流程。"
)
_PLAN_CONCISE = "仍处于规划模式：仅使用提供的只读工具，不修改任务文件、不运行命令；核实发现并用 update_plan 更新计划元数据，等待 /do。"
EXECUTE_DIRECTIVE = (
    "用户已通过 /do 确认执行刚才的计划。现在检查当前状态并按已确认的范围实施，"
    "保留用户已有修改，遵守程序权限判定，不把计划确认当作绕过权限的授权。"
    "计划缺少关键内容或现状已发生重大变化时先说明并核实；其他情况下持续推进到完成。"
    "完成后运行与改动相关的验证，报告实际修改、检查结果和仍未验证的部分。"
    "已有结构化计划时，每完成一步用 update_plan 更新进度；计划状态不代替验收证据。"
)


def plan_reminder(full: bool) -> str:
    return system_reminder(_PLAN_FULL if full else _PLAN_CONCISE)
