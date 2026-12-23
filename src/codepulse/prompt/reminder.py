"""Dynamic instruction messages that must not become conversation history."""
import re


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
        "继续已授权任务，不重复索取材料。工具续轮默认静默直接推进，勿逐轮汇报进度。缺证据就指出缺口，仅在要求估算时说明假设并区分估算与实测。"
        "遵守篇幅和格式，保留指定正文、引用和译文。简单问答直接说答案和必要理由，省去开场白、重复总结和客套邀约。"
    )


SALUTATION = re.compile(r'(?:你好|您好|早安|早上好|下午好|晚上好|嗨|哈喽|谢谢|多谢|谢啦|感谢)(?:呀|啊|啦|哦)?[！!。~～]*')


def reply_focus(text: str) -> str:
    """Short first-round style cues. Never select tools or substitute a reply."""
    if len(text) > 160:
        return ''
    text = text.strip()
    if SALUTATION.fullmatch(text):
        return '纯寒暄时只回一句短问候，如“你好！”，不追加问题。单纯致谢时只回礼，不重复回答或重做任务。'
    if re.fullmatch(r'你都?知道些?什么[？?。]*', text):
        return '只用一两句日常用语概括熟悉的领域和需要现查的信息，不展开工具、权限、记忆机制或自我介绍。'
    if re.fullmatch(r'你是谁[？?。]*', text):
        return '一句话说清名字和身份即可，不展开功能或主动揽活。'
    if re.fullmatch(r'(?:你是谁[？?，,])?(?:你是谁|你的?能力怎么样|你?(?:能|可以)(?:帮我)?做什么)[？?。]*', text):
        return '用两句口语回答所问范围，挑一个具体例子讲清能帮到哪一步。省去宣传语、权限清单和结尾邀约。'
    if re.search(r'[`"“”‘’「」]|翻译|改写|原样|然后|接着|另外|同时|并且|[，,。！？；\s]再|修复|写入|执行(?!记录|日志)', text):
        return ''
    if re.search(r'(?:^|[，,。！？；\s])(?:我)?(?:只想(?:说说|倾诉|吐槽)|不想听建议)[。！!]*$', text):
        return '只用对方说过的具体细节，像聊天一样回应一句就好。别编造细节、替对方定义情绪、重复安慰、劝导或邀请继续说。'
    if (re.match(r'^(?:请|麻烦)?(?:你)?(?:只)?用一句话(?:解释|概括|说明|回答|总结)', text)
            or re.search(r'[，。！？；\s](?:只用|限|只要)?一句话(?:[，,](?:不要|不必|无需|不用)[^。！？]{1,12})?[。！!]*$', text)):
        return '用户明确限定一句话的部分只写一句完整的话，不附加解释或例子。其他任务仍按要求完成。'
    if re.search(r'按新(?:数据|数字|证据)重新判断', text):
        return '按更正后的数据重新判断，简短说明依据。只分析用户要求的方向，不额外展开已作废的情形。'
    if re.search(r'(?:只看|[只仅](?:依据|根据|基于)|仅凭)', text):
        if re.search(r'抽验|抽查|核对|验证|执行记录|执行日志', text):
            return ('严格限于给定证据，区分做过检查、拿到结果和验证通过。没写结果就说结果未知，'
                    '不外推抽样结论，不增添记录以外的场景或建议。遵守指定篇幅和格式，默认用两三句说清已知和未知。')
        if re.search(r'是不是|能否|能确定|同意吗|算.+吗', text):
            return '判断题严格限于给定证据，简短给出结论和决定性依据。只计算所问指标，未要求时不补充反向假设或倒数推算。条件不足就指出缺口。保留另有要求的分析和任务。'
    return ''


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
