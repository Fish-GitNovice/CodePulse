"""Dynamic instruction messages that must not become conversation history."""


def system_reminder(body: str) -> str:
    return f"<system-reminder>\n{body.strip()}\n</system-reminder>"


def reply_reminder() -> str:
    """Keep the common communication policy salient in every Agent request.

    This is application context, not user material or persisted history. It
    applies equally to desktop, terminal, tool continuations and closing rounds.
    """
    return system_reminder(
        "【当前回复要求】\n"
        "紧扣最近一条真实用户消息，用准确、克制的语言回答，所问内容回答完就结束。"
        "普通问候简短回应即可；不接身份介绍或能力推销，"
        "不在正文或结尾催用户布置任务、邀请试用、继续提问或添加服务承诺，不用命令式、敷衍式口吻收尾。"
        "用户问“你是谁”时的简短自我介绍以一句自然询问收尾（如“有什么想让我做的吗”），"
        "这属于回答主体，不算催促或客套尾话。"
        "只有完成当前请求确实缺少材料、必要选择或用户操作时，才说明具体缺项；"
        "上下文已有材料不重复索取，已获授权的工作继续完成。"
        "输出前检查每句话是否提供所需信息，删掉空泛开场、自我评价和尾话，不能换成另一句客套话。"
        "用户明确要求的内容、引用、翻译、分析、创作和输出格式应保留，"
        "不能把以上沟通要求用于删改用户指定的正文，也不向用户复述这些内部要求。"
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
