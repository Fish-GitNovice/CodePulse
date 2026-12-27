"""Dynamic instruction messages that must not become conversation history."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any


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
_PURE_THANKS_RE = re.compile(
    r'^(?:谢谢|多谢|谢啦|感谢|太感谢了?|辛苦了?)(?:[，,！!。\s]+'
    r'(?:帮(?:了)?大忙(?:了)?|太有用了?|很有用|搞定了|解决了|明白了|懂了|收到|很清楚|清楚了|没问题了|好啦|可以了))?[！!。~～\s]*$'
)


def reply_focus(text: str) -> str:
    """Short first-round style cues. Never select tools or substitute a reply."""
    if len(text) > 160:
        return ''
    text = text.strip()
    if SALUTATION.fullmatch(text) or _PURE_THANKS_RE.fullmatch(text):
        return '纯寒暄时只回一句短问候，如“你好！”，不追加问题。单纯致谢时只回礼，不重复回答、不追问、不加客套邀约。'
    if re.fullmatch(r'你都?知道些?什么[？?。]*', text):
        return '只用一两句日常用语概括熟悉的领域和需要现查的信息，不展开工具、权限、记忆机制或自我介绍。'
    if re.fullmatch(r'你是谁[？?。]*', text):
        return '一句话说清名字和身份即可，不展开功能或主动揽活。'
    if re.fullmatch(r'(?:你是谁[？?，,])?(?:你是谁|你的?能力怎么样|你?(?:能|可以)(?:帮我)?做什么)[？?。]*', text):
        return '用两句口语回答所问范围，挑一个具体例子讲清能帮到哪一步。省去宣传语、权限清单和结尾邀约。'
    if re.search(r'[`"“”‘’「」]|翻译|改写|原样|然后|接着|另外|同时|并且|[，,。！？；\s]再|修复|写入|执行(?!记录|日志)', text):
        return ''
    if re.search(
        r'(?:^|[，,。！？；\s])(?:我)?(?:只想(?:说说|倾诉|吐槽)(?:一下)?'
        r'(?:[，,]\s*(?:别|不要|不用)(?:给我)?(?:提|给)?建议)?|不想听建议)[。！!]*$',
        text,
    ):
        return '只用对方说过的具体细节，像聊天一样简短回应一两句就好（≤60字）。别编造细节、替对方定义情绪、重复安慰、劝导、提建议或邀请继续说。'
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


_FENCE_STRIP_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_PERM_PREF_RE = re.compile(
    r"(?:长期|永久|整个会话|整个对话|全程|接下来凡是|一直|始终|一律|"
    r"(?:默认都(?:用|以|按|给|回答|回复|输出|带|保持)|(?:回答|回复|输出|代码|对话)默认|默认有[一二两三四五\d]+个偏好)|"
    r"(?<![完之过后了到线启录布交束回来])(?<!如果我)(?<!如果)(?<!万一)(?<!假如)(?:以后|今后)"
    r"(?!\s*(?:再(?:说|看|聊|定|决定)|(?:才|会|就|想|要|可能|需要|再\s*[A-Za-z_])))|"
    r"后续(?:对话|回答|回复|输出|均|都|一律|请|默认|不要|别|保持|只|每轮|所有|统一)|"
    r"我的(?:阅读)?习惯|我的环境|长期约定|长期偏好|长期背景|长期规范|"
    r"改一下偏好|更新(?:一下)?(?:长期)?偏好|记住(?:我的)?(?:长期)?偏好|"
    r"\b(?:permanent\s+preference|for\s+this\s+entire\s+(?:chat|conversation|session)|"
    r"for\s+all\s+(?:future|subsequent)\s+(?:turns|replies|messages)|always\s+reply|from\s+now\s+on)\b)",
    re.I,
)
_PREF_OVERRIDE_RE = re.compile(
    r"(?:算了[，,\s]*(?:改一下|换|不|别)|改一下(?:长期)?偏好|更新(?:一下)?(?:长期)?偏好|"
    r"不再(?:限制|要求|使用|只用)|不受.{0,12}限制|覆盖(?:之前|此前|旧)(?:的)?偏好|"
    r"换成(?:长期)?|改为(?:以后|长期)|取消(?:之前|此前|旧)(?:的)?(?:限制|偏好|约定))",
    re.I,
)
_NO_PROCESS_REPORT_RE = re.compile(
    r"(?:不要|禁止|严禁|别|无需|不用)(?:再)?(?:汇报|说明|描述|讲|写|提|展示|列)(?:任何)?(?:执行)?(?:过程|步骤|工具|操作记录|排查过程|修改步骤)|"
    r"只(?:说|给|告诉我)(?:最终)?结果",
    re.I,
)
_LINK_ONLY_RE = re.compile(
    r"(?:只|仅)(?:需(?:要)?|要|给(?:我)?|输出|返回)(?:一个)?(?:文件(?:的)?(?:路径|链接)|路径或链接|链接(?:和路径)?|文件路径)"
    r"(?:[，,。！？!\s]*(?:不要|无需|不用)(?:其他|任何|解释|文字|说明))?",
    re.I,
)
_SIMPLE_COMPARE_HOWTO_RE = re.compile(
    r"(?:的核心区别是什么|有什么区别|区别是什么|怎么把.{1,24}取消暂存|如何把.{1,24}取消暂存|怎么取消.{1,16}暂存)",
    re.I,
)
_TEMP_SCOPE_RE = re.compile(
    r"(?:临时|就这(?:一)?次|就这(?:一)?题|刚才那|这一条先|这次只|先只|单次|仅本次|这一轮|本轮只|仅本轮|"
    r"换(?:一个|个)(?:完全不同的|完全无关的)?(?:新)?(?:任务|话题|问题|事)|"
    r"插入问(?:个|一个)?无关|顺便问(?:个|一个)?无关|插一句无关|"
    r"取消.{0,12}(?:限制|偏好|约定)|不用\s*JSON\s*了|正常(?:聊天|问答))",
    re.I,
)
_TASK_SWITCH_RE = re.compile(
    r"(?:换(?:一个|个)(?:完全不同的|完全无关的)?(?:新)?(?:任务|话题|问题|事)|新任务|新话题|"
    r"插入问(?:个|一个)?无关|顺便问(?:个|一个)?无关|插一句无关|"
    r"正常(?:聊天|问答)|不用\s*JSON\s*了|取消.{0,12}(?:限制|偏好|约定)|但就这一次例外|"
    r"下面开始新话题)",
    re.I,
)
_CORRECTION_SIGNAL_RE = re.compile(
    r"(?:废话太多|太长|太啰嗦|太简略|太书面|太专业|太正式|太浮夸|说人话|改主意|不对|错了|算反|搞反|"
    r"漏了|缩过头|别老|别每次|说了不要|谁让你|你还加|你还用|重来|重新|修正|"
    r"不要删掉|补回|补上|保留原|其他不变|加上|再加|改成|改一下)",
    re.I,
)
_ONE_SENTENCE_RE = re.compile(
    r"(?:只|限|用)?(?<![这那哪上下前后某每第多少加补])(?:一|1)\s*句话(?:回答|答|说明|解释|概括|总结|描述|说清|写|确认|汇报|回复)?|"
    r"(?:只|限|用)?(?<![这那哪上下前后某每第多少加补])(?:一|1)\s*句(?:回答|答|说明|解释|概括|总结|描述|说清|汇报|回复)|"
    r"\b(?:one|1)\s+(?:concise\s+)?(?:english\s+)?sentence\b",
    re.I,
)
_MAX_CHARS_RE = re.compile(
    r"(?:不超过|控制在|限制在|限|压到|最多|至多|≤|<=|小于等于)\s*(?:\*{1,2}|`)?\s*(\d{1,4})\s*(?:个)?(?:字|字符)(?:以内|内)?|"
    r"(?:\*{1,2}|`)?(\d{1,4})\s*(?:个)?(?:字|字符)(?:以内|内)|"
    r"\b(?:max(?:imum)?|at\s+most|no\s+more\s+than|within|under|<=)\s*(\d{1,4})\s*(?:chars?|characters?)\b",
    re.I,
)
_EXACT_SHORT_CHARS_RE = re.compile(
    r"(?:回我|回复我?|只回|回)\s*([二两三四五六七八九十]|\d{1,2})\s*个?字(?:[，,。！？!\s]|$)",
    re.I,
)
_MAX_SENTENCES_NUM_RE = re.compile(
    r"(?:不超过|最多|至多|限|控制在)\s*(\d{1,2})\s*句话?|"
    r"(?:只用|用|限)\s*([一两二三四五])\s*句话",
    re.I,
)
_PREF_ITEM_COUNT_RE = re.compile(
    r"(?:看到|保留|列出|给出|输出|拆成|分成|用)\s*(\d{1,2})\s*(?:条|个|项|步)(?:具体)?(?:要点|步骤|项|点|原则)",
    re.I,
)
_EXACT_ITEMS_RE = re.compile(
    r"(?:仅|恰好|刚好|砍到|压成|压缩成|拆成|分成|只列|只给|只写)\s*(\d{1,2})\s*"
    r"(?:个)?(?:核心)?(?:步骤|步|条|项|点|个原则|原则|要点)|"
    r"(?:设计|列出|给出)[^，。！？\n]{0,24}?的\s*(\d{1,2})\s*(?:个)?(?:核心)?(?:原则|要点|步骤)",
    re.I,
)
_MAX_ITEMS_RE = re.compile(
    r"(?:不超过|最多|至多|压缩到|控制在)\s*(\d{1,2})\s*(?:条|步|项|点|个)(?:以内)?",
    re.I,
)
_ONE_SENT_PER_ITEM_RE = re.compile(
    r"每(?:步|条|项|点|行)\s*(?:一|1)\s*句话|分别(?:给出?|写|用|说明)?\s*(?:一|1)\s*句话",
    re.I,
)
_PER_ITEM_PREFIX_RE = re.compile(r"(?:每|单)(?:个|条|行|步|项|段|句|页|款|列)(?:要点|条目|标题|摘要|描述)?\s*(?:字数|长度)?\s*$")
_VERB_START_RE = re.compile(r"每(?:条|项|步|点)都?(?:以|用)动词开头", re.I)
_COMMAND_ONLY_RE = re.compile(
    r"(?:只|仅)(?:给|输出|返回)(?:我)?(?:一条|一个)?命令|只要(?:一条|一个)?命令|"
    r"\b(?:command\s+only|only\s+(?:the\s+)?command)\b",
    re.I,
)
_LOCAL_EXPLAIN_RE = re.compile(
    r"只(?:解释|讲|看|说)(?:这|那|某)?\s*(?:一|1)?\s*(?:行|处|句|段)",
    re.I,
)
_KEY_CONFIG_ONLY_RE = re.compile(
    r"(?:直接|只|仅)给(?:关键|核心)?配置",
    re.I,
)
_SINGLE_ISSUE_RE = re.compile(
    r"只(?:指出|说|列|找|写)[^，。！？\n]{0,24}?(?:一|1)\s*个(?:隐患|问题|Bug|bug|原因|错误|缺陷|风险)",
    re.I,
)
_LOCAL_FOCUS_RE = re.compile(
    r"只(?:解释|讲|看|说|改|修|换|列|找|指出|提取|输出)(?:这|那|某)?\s*(?:一|1|两|2|三|3)?\s*"
    r"(?:行|处|句|个|条|点|段|列|字段|关键|核心|差异|问题|原因|Bug|bug)|"
    r"简单的就行|直接给(?:关键)?配置|只给(?:一条|一个)?命令|不要解释.{0,12}(?:原理|整个|其他|基础)|"
    r"不要重构其他|不要讲.{0,10}其他",
    re.I,
)
_CONCISE_LIMIT_RE = re.compile(
    r"(?:不超过|限|控制在|压到|以内|最多|至多|砍到|≤|<=)\s*(?:\*{1,2})?\s*\d+\s*(?:个)?(?:字|字符|句|条|行|词|步)|"
    r"简短|简要|精简|压缩|极简|简明|太长了?|两句话|三句话|2\s*句话|3\s*句话",
    re.I,
)
_PRIOR_COMPRESS_RE = re.compile(
    r"太长了?|精简一点|精简|压缩成|压缩到|有点啰嗦|太啰嗦|废话太多",
    re.I,
)
_RETAIN_STEPS_RE = re.compile(
    r"(?:不要删掉|不能删|绝对不能删|不能漏|都要留着|必须保留|务必保留)[^。！？\n]{0,60}",
    re.I,
)
_FORBID_WORDS_CLAUSE_RE = re.compile(
    r"(?:不能出现|不要出现|严禁(?:出现|使用)|禁止(?:出现|使用)|不要提)[^。！？；;\n]{1,40}",
    re.I,
)
_QUOTED_TERM_RE = re.compile(r"[「“\"'`《]([^「」“”\"'`《》\n]{1,24})[」”\"'`》]")
_DETAILED_REQ_RE = re.compile(
    r"详细|完整(?:方案|说明|解释|列出|描述|流程|治理方案)|逐行|逐条|深入|全面|充分展开",
    re.I,
)
_VERBATIM_TASK_RE = re.compile(r"原样保留|逐字|一字不改|一字不差|翻译成|译文", re.I)
_CODE_ONLY_RE = re.compile(
    r"(?:只|仅)(?:输出|给|返回|要)\s*(?:一个)?\s*(?:完整)?\s*"
    r"(?:Python|SQL|CSS|YAML|TypeScript|JS|Go|Rust|代码)?\s*代码块|"
    r"(?:只要|只给)代码(?:块)?|绝不要在代码块外写",
    re.I,
)
_COPY_READY_RE = re.compile(
    r"只(?:给|输出|返回)(?:我)?(?:可直接复制|可以直接复制|可直接发送|可以直接发送|可直接粘贴|最终|修改后|改写后)"
    r"[^，。！？\n]{0,14}(?:版本|正文|文本|通知|短信|标语|内容|结果)|"
    r"只(?:给|输出|返回)(?:正文|译文|结果|通知|短信|标语|这一行|一行|数字|命令|正则|表格|语句)|"
    r"直接(?:给|答|输出)(?:结果|数字|命令|正文)",
    re.I,
)
_VALUE_ONLY_RE = re.compile(
    r"(?:只|仅)(?:回答|回复|输出|给|返回)(?:一个|最终)?(?:版本号|版本|数值|数字|答案|结果|日期|名字|名称|姓名|路径|邮箱|链接|单号|状态|结论)(?:[，,。！？!\s]|$)",
    re.I,
)
_NO_WRAPPER_RE = re.compile(
    r"不要(?:任何)?(?:开场白|前后说明|前言|结语|解释|过程|废话)|"
    r"去掉(?:所有)?(?:前言|结语|开场白)|"
    r"只(?:给|输出|返回)(?:我)?(?:可直接复制|可以直接复制|可直接发送|可以直接发送|可直接粘贴|正文|结果)",
    re.I,
)
_PLAIN_TEXT_RE = re.compile(
    r"纯文本|不要(?:任何)?\s*Markdown|禁止使用(?:任何)?\s*Markdown|去掉(?:所有)?\s*Markdown",
    re.I,
)
_NEG_CONSTRAINT_RE = re.compile(
    r"不要(?:任何)?(?:解释|过程|说明|总结|开场白|建议|反问|举例|示例|提|出现|修改其他|改动|加|用)|"
    r"不想听建议|不能出现|严禁|禁止|原样保留|一字不改|一字不差|别老反问|别每次|别再提",
    re.I,
)
_CLOSED_FACT_YESNO_RE = re.compile(
    r"(?:支持|允许|可以|能|会|有|是|属于|算|兼容|区分)[^。！？?\n]{1,26}吗[？?]?$|"
    r"(?:是不是|有没有|能不能|可不可以|是否)[^。！？?\n]{1,28}[？?]?$",
    re.I,
)
_OPEN_EXPANSION_ASK_RE = re.compile(
    r"怎么|如何|为什么|为何|有哪些|区别|对比|差异|推荐|替代|变通|方案|详细|完整|解释|举例|示例|步骤|实现|写一个|帮我写|介绍|原理",
    re.I,
)
_SHORT_SINGLE_FACT_RE = re.compile(
    r"(?:是什么|代表什么|表示什么|指什么|返回什么|输出什么|叫什么|基于什么(?:生成的)?|是多少|多大|"
    r"干什么用的?|做什么用的?|用来(?:干|做)什么的?|"
    r"(?:还是|抑或)[^。！？?\n]{1,20}|"
    r"占?几个?字节|哪[个两三几][^\s？?]{0,8}|什么(?:含义|意思|作用|关键字|关键词|类型|协议|端口|值|方法|命令))[？?]?$"
    r"|^(?:下面|以下)?(?:表达式|代码|语句|命令)[^。！？\n]{0,20}(?:输出|返回|结果)(?:是)?什么",
    re.I,
)
_BRIEF_ASK_RE = re.compile(
    r"(?:简短|简要|极简|简明)(?:地)?(?:说明|介绍|回答|概括|解释|总结|答|告诉我?|讲(?:讲|一下)?|说(?:说|一下)?|给|列(?:出|一下)?|分析)|"
    r"(?:说明|介绍|回答|概括|解释|总结|讲|说)(?:得)?(?:简短|简要|简明)(?:一点|些)?",
    re.I,
)
_COLLOQUIAL_QUICK_Q_RE = re.compile(
    r"(?:啥意思|什么意思|是啥|咋回事|怎么回事|干啥用的?|咋改|怎么改|咋修|怎么修|咋办|怎么办)[啊呀呢吧嘛？?！!\s]*$|"
    r"(?:代码就这行|就这一行|这行(?:报错|炸了|怎么改|咋改))|"
    r"(?:救命|急|崩了|炸了).{0,32}(?:Error|Exception|报错|啥意思|什么意思|咋回事|怎么改)",
    re.I,
)
_COLLOQUIAL_EXCLUDE_RE = re.compile(
    r"区别|对比|差异|方案|详细|完整|架构|设计|实现|写一个|帮我写|原理|全部|列出|整理|优化整个|重构",
    re.I,
)
_IDENTITY_OR_WORKBENCH_RE = re.compile(
    r"你是谁|你叫什么|你叫啥|你都?知道|你能|你可以|读取|查看|修改|修复|写入|运行|执行|查一下|帮我查|帮我看|"
    r"编辑|删除|创建|新建|生成(?:一份|一个|文件|代码|脚本|报告|文档|表格|JSON|CSV)|工作区|当前目录|项目里|文件里|[/\\]",
    re.I,
)
_NO_GUESS_RE = re.compile(r"不要猜测|不要编造|不知道就(?:直接)?说", re.I)
_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5}
_CN_EXACT_NUM = {"二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


@dataclass(frozen=True)
class TurnUxSpec:
    """Structured turn-level UX & constraint spec shared by prompt reminders and runtime calibration."""

    latest_text: str
    active_prior: tuple[str, ...]
    is_task_switch: bool
    is_detailed: bool
    is_verbatim_task: bool
    explicit_max_chars: int | None
    explicit_max_sentences: int | None
    exact_item_count: int | None
    max_item_count: int | None
    one_sentence_per_item: bool
    verb_start_per_item: bool
    command_only: bool
    code_only: bool
    plain_text: bool
    no_wrapper: bool
    local_explain: bool
    key_config_only: bool
    single_issue_only: bool
    short_closed_fact_q: bool
    prior_compressed: bool
    forbidden_terms: tuple[str, ...]
    required_keep_terms: tuple[str, ...]
    active_constraints: tuple[str, ...]
    value_only: bool = False
    short_single_fact_q: bool = False
    brief_requested: bool = False
    exact_char_count: int | None = None
    colloquial_quick_q: bool = False
    no_process_report: bool = False
    link_only: bool = False
    simple_compare_or_howto: bool = False


def _strip_code_fences(text: str) -> str:
    return _FENCE_STRIP_RE.sub(" ", text)


def _is_compacted_summary(msg: Any) -> bool:
    content = str(getattr(msg, "content", "") or "")
    return getattr(msg, "role", "") == "user" and content.lstrip().startswith("<context-summary>")


def _extract_compacted_long_term_prefs(messages: Sequence[Any]) -> list[str]:
    """Safely extract ONLY explicit long-term preferences from Section 6 of <context-summary>."""
    prefs: list[str] = []
    for msg in messages:
        if not _is_compacted_summary(msg):
            continue
        raw = str(getattr(msg, "content", "") or "")
        end_tag = raw.find("</context-summary>")
        body = raw[:end_tag] if end_tag != -1 else raw
        sec = re.search(
            r"(?:^|\n)\s*(?:#{1,3}\s*)?6\s*[.、:：]\s*[^\n]*\n([\s\S]*?)(?=\n\s*(?:#{1,3}\s*)?[789]\s*[.、:：]|\Z)",
            body,
        )
        if not sec:
            continue
        for line in sec.group(1).splitlines():
            clean = line.strip().lstrip("-*• ").strip()
            if not clean:
                continue
            if re.search(r"临时|一次性|已完成|仅(?:此|本次|该次)|不要将|勿误记|不得将|单次", clean) and not re.search(r"长期有效偏好|长期偏好|永久", clean):
                continue
            if re.search(r"长期(?:有效)?偏好|永久|始终|一律|永远不要|绝对不要|以后每次", clean):
                clean = re.sub(r"^\*{0,2}长期(?:有效)?偏好\*{0,2}\s*[:：]\s*", "", clean)
                if clean and clean not in prefs:
                    prefs.append(clean[:160])
    return prefs[-3:]


def _extract_user_texts(messages: Sequence[Any]) -> list[str]:
    out: list[str] = []
    for msg in messages:
        if (
            getattr(msg, "role", "") == "user"
            and not getattr(msg, "tool_results", None)
            and not _is_compacted_summary(msg)
        ):
            content = str(getattr(msg, "content", "") or "").strip()
            if content:
                out.append(content)
    return out


def _effective_persistent_prefs(prior: Sequence[str], compacted_prefs: Sequence[str] = ()) -> list[str]:
    """Return active permanent preferences, discarding older ones superseded by an explicit override."""
    active: list[str] = [p for p in compacted_prefs if p]
    for t in prior:
        if _TEMP_SCOPE_RE.search(t) and not _PERM_PREF_RE.search(t):
            continue
        if _PREF_OVERRIDE_RE.search(t):
            if re.search(r"取消.{0,12}(?:限制|偏好|约定)|\bcancel\b.{0,20}\bpreference\b", t, re.I):
                active.clear()
                continue
            active.clear()
            if not re.search(r"这一轮|仅此一次|本次只|这次只", t):
                active.append(t)
            continue
        if _PERM_PREF_RE.search(t) and not _TEMP_SCOPE_RE.search(t):
            active.append(t)
    return active


def _active_task_prior(prior: Sequence[str]) -> list[str]:
    """Return prior user turns belonging to the current ongoing task (excluding one-off temp scopes)."""
    active: list[str] = []
    for text in reversed(prior[-4:]):
        if _TASK_SWITCH_RE.search(text):
            break
        if _TEMP_SCOPE_RE.search(text) and not _PERM_PREF_RE.search(text):
            continue
        active.append(text)
    active.reverse()
    return active


def _is_short_closed_question(text: str) -> bool:
    clean = text.strip()
    if not clean or len(clean) > 55 or "\n" in clean or "```" in clean:
        return False
    if _OPEN_EXPANSION_ASK_RE.search(clean):
        return False
    return bool(_CLOSED_FACT_YESNO_RE.search(clean))


def _is_short_single_fact_question(text: str) -> bool:
    clean = text.strip()
    if not clean or len(clean) > 60 or "\n" in clean or "```" in clean:
        return False
    if _OPEN_EXPANSION_ASK_RE.search(clean) or _IDENTITY_OR_WORKBENCH_RE.search(clean):
        return False
    if clean.count("？") + clean.count("?") > 1:
        return False
    return bool(_SHORT_SINGLE_FACT_RE.search(clean))


def _is_colloquial_quick_question(text: str) -> bool:
    clean = text.strip()
    if not clean or len(clean) > 75 or "\n" in clean or "```" in clean:
        return False
    if _COLLOQUIAL_EXCLUDE_RE.search(clean) or _IDENTITY_OR_WORKBENCH_RE.search(clean):
        return False
    if clean.count("？") + clean.count("?") > 1:
        return False
    return bool(_COLLOQUIAL_QUICK_Q_RE.search(clean))


def _parse_exact_short_chars(text: str) -> int | None:
    m = _EXACT_SHORT_CHARS_RE.search(text)
    if not m:
        return None
    raw = m.group(1)
    if raw in _CN_EXACT_NUM:
        return _CN_EXACT_NUM[raw]
    if raw.isdigit():
        n = int(raw)
        if 2 <= n <= 20:
            return n
    return None


def _parse_max_chars(texts: Sequence[str]) -> int | None:
    val: int | None = None
    for t in texts:
        plain = re.sub(r"\*{1,2}|`", "", t)
        for m in _MAX_CHARS_RE.finditer(plain):
            if _PER_ITEM_PREFIX_RE.search(plain[:m.start()]):
                continue
            num_s = m.group(1) or m.group(2) or m.group(3)
            if num_s:
                n = int(num_s)
                if 2 <= n <= 5000:
                    val = n
    return val


def _parse_max_sentences(texts: Sequence[str]) -> int | None:
    val: int | None = None
    for t in texts:
        if _ONE_SENTENCE_RE.search(t) and not re.search(r"取消.{0,6}一句话", t) and not _ONE_SENT_PER_ITEM_RE.search(t):
            val = 1
        for m in _MAX_SENTENCES_NUM_RE.finditer(t):
            if _PER_ITEM_PREFIX_RE.search(t[:m.start()]):
                continue
            if m.group(1):
                n = int(m.group(1))
                if 1 <= n <= 15:
                    val = n
            elif m.group(2) and m.group(2) in _CN_NUM:
                val = _CN_NUM[m.group(2)]
    return val


def _parse_item_counts(texts: Sequence[str]) -> tuple[int | None, int | None]:
    exact_val: int | None = None
    max_val: int | None = None
    for t in texts:
        for m in _EXACT_ITEMS_RE.finditer(t):
            num_s = m.group(1) or m.group(2)
            if num_s:
                n = int(num_s)
                if 2 <= n <= 20:
                    exact_val = n
                    max_val = None
        for m in _MAX_ITEMS_RE.finditer(t):
            n = int(m.group(1))
            if 1 <= n <= 20:
                max_val = n
                if exact_val is not None and n < exact_val:
                    exact_val = None
    return exact_val, max_val


def _parse_forbidden_terms(texts: Sequence[str]) -> tuple[str, ...]:
    terms: list[str] = []
    for t in texts:
        for cm in _FORBID_WORDS_CLAUSE_RE.finditer(t):
            clause = cm.group(0)
            for qm in _QUOTED_TERM_RE.finditer(clause):
                tok = qm.group(1).strip()
                if 1 <= len(tok) <= 20 and tok not in terms:
                    terms.append(tok)
    return tuple(terms[:8])


def _parse_required_keep_terms(texts: Sequence[str]) -> tuple[str, ...]:
    terms: list[str] = []
    for t in texts:
        if _RETAIN_STEPS_RE.search(t):
            paren = re.search(r"[（(]([^）)]{2,60})[）)]", t)
            if paren:
                raw = re.sub(r"(?:都要留着|必须保留|不能删|等)$", "", paren.group(1)).strip()
                for part in re.split(r"[、,，/和与及]", raw):
                    tok = part.strip()
                    if 2 <= len(tok) <= 12 and tok not in terms:
                        terms.append(tok)
            else:
                before = re.search(
                    r"([A-Za-z0-9\u4e00-\u9fff、，和与]{2,30}?)(?:这[两三几]?[项条步个])?(?:绝对)?(?:不能删|不要删|必须保留|都要留着)",
                    t,
                )
                if before:
                    raw = re.sub(r"^(?:请|把|将|其中)", "", before.group(1)).strip()
                    for part in re.split(r"[、,，和与及]", raw):
                        tok = part.strip()
                        if 2 <= len(tok) <= 12 and tok not in terms:
                            terms.append(tok)
    return tuple(terms[:8])


def _collect_active_constraints(active_prior: Sequence[str], latest: str) -> tuple[str, ...]:
    """Build compact carryover constraints from prior turns of the same task."""
    notes: list[str] = []
    latest_exact, latest_max = _parse_item_counts([latest])
    latest_has_count = (latest_exact is not None) or (latest_max is not None)

    for idx, t in enumerate(active_prior):
        parts: list[str] = []
        if not latest_has_count:
            ex, mx = _parse_item_counts([t])
            if ex is not None or mx is not None:
                later_has_count = any(
                    any(x is not None for x in _parse_item_counts([u]))
                    for u in active_prior[idx + 1:]
                )
                if not later_has_count:
                    parts.append(f"条数/步数限恰好 {ex} 项" if ex is not None else f"条数/步数不超过 {mx} 项")
        if _VERB_START_RE.search(t):
            parts.append("每条严格以明确动词开头（勿用副词或“在…前/提交前”开头）")
        if _ONE_SENT_PER_ITEM_RE.search(t):
            parts.append("每步/每条限一句话，独立分列")
        if _RETAIN_STEPS_RE.search(t):
            parts.append(t[:80])
        elif re.search(r"前提|不能用|零.{0,6}预算|内网|离线|必须包含", t):
            parts.append(t[:80])
        if _PRIOR_COMPRESS_RE.search(t) and not _DETAILED_REQ_RE.search(latest):
            parts.append("保持精简压缩、去背景铺垫")
        if _PLAIN_TEXT_RE.search(t) and not re.search(r"用\s*Markdown", latest, re.I):
            parts.append("纯文本无 Markdown")
        for fm in _FORBID_WORDS_CLAUSE_RE.finditer(t):
            parts.append(fm.group(0)[:50])
        for p in parts:
            if p not in notes:
                notes.append(p)
    return tuple(notes[:6])


def extract_turn_ux_spec(messages: Sequence[Any]) -> TurnUxSpec | None:
    """Extract the active turn's verifiable UX & multi-turn constraint specification."""
    user_msgs = _extract_user_texts(messages)
    if not user_msgs:
        return None
    latest = _strip_code_fences(user_msgs[-1]).strip()
    prior = [_strip_code_fences(t).strip() for t in user_msgs[:-1]]
    compacted_prefs = _extract_compacted_long_term_prefs(messages)
    is_task_switch = bool(prior and _TASK_SWITCH_RE.search(latest))
    active_prior = [] if is_task_switch else _active_task_prior(prior)
    cancelled_perm = any(
        re.search(r"取消.{0,12}(?:限制|偏好|约定)|\bcancel\b.{0,20}\bpreference\b", t, re.I)
        for t in user_msgs[1:]
    )
    persistent_prior = (
        []
        if cancelled_perm
        else _effective_persistent_prefs(prior, compacted_prefs=compacted_prefs)
    )
    if _PREF_OVERRIDE_RE.search(latest):
        persistent_prior = []
    pref_and_task_turns = [*persistent_prior, *[t for t in active_prior if t not in persistent_prior], latest]
    task_turns = [*active_prior, latest]

    is_detailed = bool(_DETAILED_REQ_RE.search(latest))
    is_verbatim = bool(_VERBATIM_TASK_RE.search(latest))
    explicit_max_chars = None if is_detailed else _parse_max_chars([latest] if is_verbatim else pref_and_task_turns)
    if explicit_max_chars is not None and any(
        re.search(rf"不受\s*{explicit_max_chars}\s*字?限制|取消\s*{explicit_max_chars}\s*字?限制", t)
        for t in [*persistent_prior, latest]
    ):
        explicit_max_chars = None
    exact_char_count = None if (is_detailed or is_verbatim) else _parse_exact_short_chars(latest)
    sent_sources = [t for t in persistent_prior if not _parse_item_counts([t])[0]] + [latest]
    explicit_max_sentences = None if is_detailed else _parse_max_sentences(sent_sources)
    latest_pref_has_items = any(_parse_item_counts([t])[0] for t in persistent_prior)
    if latest_pref_has_items and explicit_max_sentences == 1 and not _ONE_SENTENCE_RE.search(latest):
        explicit_max_sentences = None
    exact_items, max_items = _parse_item_counts(task_turns)
    if exact_items is None and max_items is None and persistent_prior and not is_detailed:
        p_ex, p_mx = _parse_item_counts(persistent_prior)
        if p_ex is None and p_mx is None:
            for pt in reversed(persistent_prior):
                pm = _PREF_ITEM_COUNT_RE.search(pt)
                if pm:
                    n = int(pm.group(1))
                    if 2 <= n <= 20:
                        p_ex = n
                        break
        if p_ex is not None and re.search(r"概念|是什么|为什么|怎么|原理|靠什么|区别", latest):
            exact_items, max_items = p_ex, p_mx
    one_sent_per_item = any(_ONE_SENT_PER_ITEM_RE.search(t) for t in task_turns)
    verb_start_per_item = any(_VERB_START_RE.search(t) for t in task_turns)
    command_only = bool(_COMMAND_ONLY_RE.search(latest))
    code_only = bool(_CODE_ONLY_RE.search(latest))
    value_only = bool(_VALUE_ONLY_RE.search(latest)) and not is_detailed and not command_only and not code_only
    link_only = bool(_LINK_ONLY_RE.search(latest)) and not is_detailed
    no_process_report = bool(_NO_PROCESS_REPORT_RE.search(latest)) and not is_detailed
    plain_text = any(_PLAIN_TEXT_RE.search(t) for t in task_turns) and not bool(
        re.search(r"恢复\s*Markdown|用\s*Markdown", latest, re.I)
    )
    if any(_TEMP_SCOPE_RE.search(t) and _PLAIN_TEXT_RE.search(t) for t in active_prior) and not _PLAIN_TEXT_RE.search(latest):
        plain_text = False
    no_wrapper = bool(_NO_WRAPPER_RE.search(latest))
    local_explain = bool(_LOCAL_EXPLAIN_RE.search(latest)) and not is_detailed
    key_config_only = bool(_KEY_CONFIG_ONLY_RE.search(latest)) and not is_detailed
    single_issue_only = bool(_SINGLE_ISSUE_RE.search(latest)) and not is_detailed
    short_closed_fact_q = (
        not active_prior
        and not is_detailed
        and not command_only
        and not code_only
        and _is_short_closed_question(latest)
    )
    short_single_fact_q = (
        not active_prior
        and not is_detailed
        and not command_only
        and not code_only
        and not short_closed_fact_q
        and _is_short_single_fact_question(latest)
    )
    brief_requested = (
        not is_detailed
        and not is_verbatim
        and explicit_max_chars is None
        and exact_char_count is None
        and explicit_max_sentences is None
        and exact_items is None
        and max_items is None
        and not command_only
        and not code_only
        and not short_closed_fact_q
        and not short_single_fact_q
        and bool(_BRIEF_ASK_RE.search(latest))
    )
    colloquial_quick_q = (
        not is_detailed
        and not is_verbatim
        and explicit_max_chars is None
        and exact_char_count is None
        and explicit_max_sentences is None
        and exact_items is None
        and max_items is None
        and not command_only
        and not code_only
        and not value_only
        and not short_closed_fact_q
        and not short_single_fact_q
        and not brief_requested
        and _is_colloquial_quick_question(latest)
    )
    prior_compressed = (
        bool(active_prior)
        and not is_detailed
        and any(_PRIOR_COMPRESS_RE.search(t) for t in active_prior)
    )
    simple_compare_or_howto = (
        not is_detailed
        and not command_only
        and not code_only
        and not value_only
        and not link_only
        and explicit_max_chars is None
        and explicit_max_sentences is None
        and len(latest) <= 70
        and bool(_SIMPLE_COMPARE_HOWTO_RE.search(latest))
    )
    forbidden_terms = _parse_forbidden_terms(task_turns)
    required_keep_terms = _parse_required_keep_terms(task_turns)
    active_constraints = _collect_active_constraints(active_prior, latest)

    return TurnUxSpec(
        latest_text=latest,
        active_prior=tuple(active_prior),
        is_task_switch=is_task_switch,
        is_detailed=is_detailed,
        is_verbatim_task=is_verbatim,
        explicit_max_chars=explicit_max_chars,
        explicit_max_sentences=explicit_max_sentences,
        exact_item_count=exact_items,
        max_item_count=max_items,
        one_sentence_per_item=one_sent_per_item,
        verb_start_per_item=verb_start_per_item,
        command_only=command_only,
        code_only=code_only,
        plain_text=plain_text,
        no_wrapper=no_wrapper,
        local_explain=local_explain,
        key_config_only=key_config_only,
        single_issue_only=single_issue_only,
        short_closed_fact_q=short_closed_fact_q,
        prior_compressed=prior_compressed,
        forbidden_terms=forbidden_terms,
        required_keep_terms=required_keep_terms,
        active_constraints=active_constraints,
        value_only=value_only,
        short_single_fact_q=short_single_fact_q,
        brief_requested=brief_requested,
        exact_char_count=exact_char_count,
        colloquial_quick_q=colloquial_quick_q,
        no_process_report=no_process_report,
        link_only=link_only,
        simple_compare_or_howto=simple_compare_or_howto,
    )


def reply_strategy_reminder(messages: Sequence[Any], *, has_json_contract: bool = False) -> str:
    """Build a compact, turn-aware response policy reminder across single/multi-turn chats.

    Works on arbitrary history lengths and messages containing code blocks (scanning only
    instruction prose outside fenced code blocks). Distinguishes persistent session
    preferences from one-off temporary format/length constraints, carries forward a
    structured multi-turn active constraint ledger across progressive turns, preserves
    explicit item/step structures without collapsing them, and reinforces corrections.
    Never modifies tools, permissions, or persisted conversation history.
    """
    user_msgs = _extract_user_texts(messages)
    if not user_msgs:
        return ""
    spec = extract_turn_ux_spec(messages)
    if spec is None:
        return ""

    latest = spec.latest_text
    prior = [_strip_code_fences(t).strip() for t in user_msgs[:-1]]
    cues: list[str] = []

    # 1. Persistent session preferences (only active, non-superseded; safely parses <context-summary> sec 6)
    compacted_prefs = _extract_compacted_long_term_prefs(messages)
    cancelled = any(re.search(r"取消.{0,12}(?:限制|偏好|约定)", t) for t in user_msgs[1:])
    persistent_notes: list[str] = []
    if not cancelled and not _PREF_OVERRIDE_RE.search(latest):
        persistent_notes = [t[:140] for t in _effective_persistent_prefs(prior, compacted_prefs=compacted_prefs)]
    if persistent_notes:
        cues.append(
            "【长期偏好】保持本会话当前生效的长期偏好（新偏好覆盖冲突旧偏好，除非本轮明确声明例外）："
            + " | ".join(persistent_notes[-2:])
        )

    # 2. Explicit task switch / temporary constraint isolation
    if spec.is_task_switch:
        cues.append("【任务切换】本轮属于新任务或明确例外，按本轮要求作答，不沿用前轮一次性格式/篇幅限制。")

    # 3. Structured multi-turn active constraint ledger (prevents constraint drift across turns)
    if spec.active_constraints:
        cues.append(
            "【本任务累积生效约束（必须与本轮要求同时满足，不得因新增条件而丢失前轮要求）】"
            + "；".join(spec.active_constraints)
        )

    # 4. Length, structure & scope calibration (never blindly short; strictly match user request)
    if not has_json_contract:
        if spec.link_only:
            cues.append("【仅输出文件链接/路径】仅输出最终生成文件的路径或 Markdown 链接本身，严禁附加任何解释、前缀、状态说明或多余文字。")
        elif spec.exact_char_count is not None:
            cues.append(
                f"【精确字数】仅回复恰好 {spec.exact_char_count} 个字（不含多余标点、前缀、换行或补充说明）。"
            )
        elif spec.explicit_max_sentences == 1:
            cues.append("【严格一句】仅输出 1 句凝练完整话（单句、单段，≤95 字），准确涵盖核心含义，不加开场白、额外解释、举例、对比建议或总结。")
        elif spec.command_only:
            cues.append("【严格单命令】只输出最直接有效的 1 条核心命令本身，禁止附带 # 注释、前置查询、诊断命令、替代变体或解释文字。")
        elif spec.local_explain:
            cues.append(
                "【严格局部单点】仅用单段 1–3 句（≤145 字）解释用户点名的那一处，直接讲清核心作用；"
                "严禁第二段换词复述、等价代码写法、要点清单或未请求的底层细节。"
            )
        elif spec.key_config_only:
            cues.append(
                "【严格关键配置】仅给出最核心必需的 1 处关键配置及重载命令（≤220 字；若另一层默认无限制用半句带过），"
                "严禁科普原理或附带缓冲/超时参数、应用层校验代码、验证脚本、CDN 或多级代理提醒。"
            )
        elif spec.single_issue_only:
            cues.append("【仅指一处】只指出最核心的 1 个真实隐患/Bug（≤140 字），绝不顺带补充第二个问题或多余假设。")
        elif spec.short_closed_fact_q:
            cues.append("【简短是非问答】直接先给明确结论，再用至多 1 句说明规范/事实依据（≤110 字）；未要求时绝不额外罗列替代格式、变通做法或扩展建议。")
        elif spec.short_single_fact_q:
            cues.append("【单问直答】用户只问了一个明确事实问题：用 1 句直给核心答案（≤55 字），严禁自行扩展举例、代码块、典型场景清单、关联命令、补充说明或额外建议。")
        elif spec.simple_compare_or_howto:
            cues.append("【简明直答】用 1–3 句（≤170 字）直接回答核心区别或最常用命令，不附带额外补充列表、响应头冷知识、重复小结或延伸场景。")
        elif spec.brief_requested:
            cues.append("【简明直答】用户明确要求简短/简要回答：直奔核心机制与要点，篇幅紧凑精炼，不铺陈背景、完整示例代码、冗长排查清单或总结段。")
        elif spec.colloquial_quick_q:
            cues.append("【口语轻问直答】用户是快节奏口语轻问：用 2–4 句大白话直给含义或最直接的 1 种改法（≤260 字），点到即止，不写成教程、多方案枚举或长清单。")
        elif _LOCAL_FOCUS_RE.search(latest):
            cues.append("【严格局部聚焦】只答用户明确点名的部分，不展开未问及的周边背景、替代方案或扩展建议。")
        elif spec.explicit_max_chars is not None or spec.explicit_max_sentences is not None or _CONCISE_LIMIT_RE.search(latest):
            extra = (
                f"（硬上限 ≤{spec.explicit_max_chars} 字）"
                if spec.explicit_max_chars is not None
                else (f"（硬上限 ≤{spec.explicit_max_sentences} 句，仅答所问要点，不补未询问的细节）"
                      if spec.explicit_max_sentences is not None else "")
            )
            cues.append(f"【精简控长】严格遵守字数/句数/条数上限{extra}，直奔核心结论，零开场白、零多余铺垫、零额外建议与总结。")
        elif spec.prior_compressed and not spec.is_verbatim_task:
            keep_hint = (
                f"；务必完整保留：{'、'.join(spec.required_keep_terms)}"
                if spec.required_keep_terms else ""
            )
            cues.append(
                "【延续本任务精简约束】前轮已要求精简压缩，最终成品务必紧凑短小（≤190 字，直接列核心步骤，"
                "删去冗余的目标/前提/风控/通过标准/交付物等重复小节）" + keep_hint + "。"
            )
        elif spec.is_detailed:
            cues.append("【充分完整】用户要求详细或完整交付，须覆盖全部指定阶段、前提与边界，切勿敷衍过简。")

        if spec.exact_item_count is not None:
            if spec.one_sentence_per_item:
                cues.append(
                    f"【结构与条数保真】必须清晰分列为恰好 {spec.exact_item_count} 条独立编号步骤（绝不合并进同一段），"
                    "每步 1 句简明准确的话，确保技术事实无误。"
                )
            elif not spec.is_detailed:
                cues.append(
                    f"【条数精确】严格输出恰好 {spec.exact_item_count} 条清晰紧凑的独立编号条目，不合并压扁，也不要在每条下展开多余子清单。"
                )

        if _NO_GUESS_RE.search(latest) and not spec.is_detailed:
            cues.append("【诚实克制】若缺少依据无法确认，直接简明说明原因即可，不要猜测，也无需附加长篇排查指南或套话邀约。")

        if spec.code_only:
            cues.append("【纯代码块】仅输出单个代码块，代码块之外禁止任何文字、道歉、解释或调用示例。")
        elif spec.value_only:
            cues.append("【仅输出目标值】仅输出用户要求的那一个结果/版本号/数值本身，即便中途修正了路径或做了多步核对，也禁止附加解释、过程说明或前缀。")
        elif _COPY_READY_RE.search(latest):
            cues.append("【直接交付】仅输出用户要的成品本身，禁止加“好的/修改如下：/xxx如下。/抱歉”等前缀、多余引号或结语。")

        if spec.plain_text:
            cues.append("【纯文本】禁止输出 `#`、`- `、`*`、`**`、`` ` ``、代码围栏等任何 Markdown 标记（可用 1. 2. 或 一、二、）。")

    if spec.no_process_report:
        cues.append("【禁止汇报过程】仅输出最终结果、文件路径与实质限制/未验证项，严禁出现执行步骤、读回确认、工具名称、“已登记到产物面板”或中间试错。")

    if _NEG_CONSTRAINT_RE.search(latest):
        cues.append("【负面约束】输出前逐条自检本轮及前轮所有“不要/禁止/不能出现/原样保留”条款，做到零违背。")

    # 5. Multi-turn refinement / correction continuity (prevent repeating mistakes)
    if spec.active_prior and (_CORRECTION_SIGNAL_RE.search(latest) or (spec.prior_compressed and _COPY_READY_RE.search(latest))):
        chain = [t[:85] for t in spec.active_prior[-3:] if t]
        cues.append(
            "【多轮修正】同时满足本任务前序有效要求（"
            + " → ".join(chain)
            + "），精准修正指出项并保留原本正确部分；绝不重犯同类错误，不先写冗长道歉或开场白。"
        )

    if not cues:
        return ""
    return system_reminder("\n".join(cues))
