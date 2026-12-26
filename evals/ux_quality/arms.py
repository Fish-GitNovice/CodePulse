"""Controlled experiment arm configurations (Arms A, B, C, D + Production Retest).

Each arm modifies ONE clearly isolated layer and records a deterministic config
version hash so effects are never ambiguously attributed across multiple changes:
  - A_original:        Current baseline CodePulse Harness (slim profile, unmodified).
  - B_prompt_only:     ONLY system prompt calibration (tone/output/length/negative rules).
  - C_strategy_context:B + dynamic turn-level & multi-turn response policy / preference tracker.
  - D_no_review:       A with reply_review_provider disabled (isolates existing review module).
  - D_guard_module:    C + enhanced post-generation response guard (isolates guard module).
  - P_production:      Actual production CodePulse Harness as currently built in `src/codepulse/`.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

from codepulse.capability import directive
from codepulse.llm import Message
from codepulse.prompt import build_system_prompt


# Isolated system-prompt addition tested in Arm B (ONLY prompt changes, zero runtime changes).
ARM_B_PROMPT_PATCH = (
    "\n\n【回答质量、篇幅匹配与指令约束】\n"
    "1. 意图与直答：先准确理解用户真正想要的交付物，区分核心问题与附带闲聊。普通问答直接给结论和必要依据，不绕圈子，不加“好的/当然可以/好问题”等开场白，不加未要求的“总结来说/综上所述”段，不加“希望对你有帮助/有需要随时找我”等客套结尾，不主动附带用户未要求的延伸建议或多余反问。\n"
    "2. 篇幅恰到好处：严格匹配用户指定的长度和任务复杂度。要求“一句话/直接给结果/不超过N字/仅代码/仅JSON/直接可复制”时必须严守格式与字数，不加任何前缀、围栏外说明、背景科普或调用示例；要求“详细解释/完整方案/逐条分析”时必须充分展开、不遗漏关键步骤、前提条件或边界情况。\n"
    "3. 严格遵守负面约束与局部范围：用户说“不要解释/不要总结/不要建议/不要提某词/不要用Markdown或列表/不要修改其他地方/只改一处/原样保留”时，必须逐条核实零违背。只改一处时不要顺手润色或重写其余内容。\n"
    "4. 澄清与上下文：优先利用对话历史与用户已提供的信息，绝不重复询问用户说过的条件；模糊但有合理常规默认值时直接交付，仅在确实缺少关键材料（如无原文、无附件、不可逆删除范围未定）时简短追问核心缺项，不编造数据或假装已执行。\n"
    "5. 多轮纠错与偏好区分：用户多轮补充、精简或批评后，彻底吸收全部有效约束、保留原本正确部分，严禁在下一轮再犯同类错误（如被批评废话多后还先写一段道歉开场白）。长期稳定的会话偏好（“以后/一直/始终/默认”）持续生效；单次临时格式或篇幅要求（“刚才/这一次/就这题”）仅对当轮有效，换新任务时按新任务需求切换风格。"
)


@dataclass(frozen=True)
class ArmSpec:
    name: str
    version: str
    description: str
    harness_profile: str = "slim"
    use_prompt_patch: bool = False
    use_strategy_context: bool = False
    enable_reply_review: bool = True
    enable_response_guard: bool = False
    use_live_production: bool = False

    @property
    def config_hash(self) -> str:
        raw = (
            f"{self.name}|{self.version}|{self.harness_profile}|"
            f"{self.use_prompt_patch}|{self.use_strategy_context}|"
            f"{self.enable_reply_review}|{self.enable_response_guard}|"
            f"{self.use_live_production}|{ARM_B_PROMPT_PATCH if self.use_prompt_patch else ''}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


ARMS: dict[str, ArmSpec] = {
    "A_original": ArmSpec(
        name="A_original",
        version="arm-A-baseline-slim-v1",
        description="原始 Harness（当前默认 slim 提示词 + 原有 reply_focus + 原有 reply_review）",
        harness_profile="slim",
        use_prompt_patch=False,
        use_strategy_context=False,
        enable_reply_review=True,
        enable_response_guard=False,
    ),
    "B_prompt_only": ArmSpec(
        name="B_prompt_only",
        version="arm-B-prompt-only-v1",
        description="仅调整系统提示词（增加篇幅匹配/去废话/负面约束/多轮偏好规则，运行时策略与审校不变）",
        harness_profile="slim",
        use_prompt_patch=True,
        use_strategy_context=False,
        enable_reply_review=True,
        enable_response_guard=False,
    ),
    "C_strategy_context": ArmSpec(
        name="C_strategy_context",
        version="arm-C-strategy-context-v1",
        description="在 B 基础上增加动态回答策略与多轮约束/长期偏好上下文追踪（自动隔离临时约束）",
        harness_profile="slim",
        use_prompt_patch=True,
        use_strategy_context=True,
        enable_reply_review=True,
        enable_response_guard=False,
    ),
    "D_no_review": ArmSpec(
        name="D_no_review",
        version="arm-D1-no-review-v1",
        description="模块消融：A 关闭 reply_review 模块（单独衡量既有末尾审校模块的净影响）",
        harness_profile="slim",
        use_prompt_patch=False,
        use_strategy_context=False,
        enable_reply_review=False,
        enable_response_guard=False,
    ),
    "D_guard_module": ArmSpec(
        name="D_guard_module",
        version="arm-D2-guard-module-v1",
        description="在 C 基础上启用增强型后置回复守卫模块（精确剥离违规前言/结语/围栏外废话，不改正文）",
        harness_profile="slim",
        use_prompt_patch=True,
        use_strategy_context=True,
        enable_reply_review=True,
        enable_response_guard=True,
    ),
    "P_production": ArmSpec(
        name="P_production",
        version="arm-P-prod-optimized-v3",
        description="优化合入 src/codepulse 后的正式生产 Harness 最终版（v3：修复 balanced 档位过扩写冲突 + 提示词/多轮偏好策略/无损去重）",
        harness_profile="slim",
        use_prompt_patch=False,
        use_strategy_context=False,
        enable_reply_review=True,
        enable_response_guard=False,
        use_live_production=True,
    ),
}


# ── Arm C: Strategy & Multi-turn Preference/Constraint Context Tracker ─────────

_PERM_PREF_RE = re.compile(
    r"(?:长期|永久|整个会话|全程|以后|后续|接下来凡是|今后|一直|始终|一律|默认都?|我的(?:阅读)?习惯|我的环境|长期约定|长期偏好|长期背景|长期规范)",
    re.I,
)
_TEMP_SCOPE_RE = re.compile(
    r"(?:临时|就这(?:一)?次|就这(?:一)?题|刚才那|这一条先|这次只|先只|单次|仅本次|换个(?:完全不同的)?(?:新)?(?:任务|话题|问题)|取消.{0,10}限制|不用 JSON 了|正常聊天)",
    re.I,
)
_CORRECTION_RE = re.compile(
    r"(?:废话太多|太长|太啰嗦|太简略|太书面|太专业|说人话|改主意|不对|错了|算反|搞反|漏了|缩过头|别老|别每次|说了不要|谁让你|你还加|你还用|重来|重新|修正|不要再)",
    re.I,
)


def build_arm_c_strategy_reminder(messages: list[Message]) -> str:
    """Extract turn-local constraints, active multi-turn refinements & persistent preferences.

    Crucially distinguishes:
      1. Persistent session preferences (retained even across 10+ filler turns)
      2. Active multi-turn refinement chain (same ongoing task)
      3. One-off temporary constraints (NOT carried over to a brand new task)
    """
    user_msgs = [m.content.strip() for m in messages if m.role == "user" and not m.tool_results and m.content.strip()]
    if not user_msgs:
        return ""
    latest = user_msgs[-1]
    prior = user_msgs[:-1]

    cues: list[str] = []

    # 1. Persistent user preferences from earlier history (unless explicitly cancelled later)
    cancelled = any(re.search(r"取消.{0,12}(?:限制|偏好|约定)", t) for t in user_msgs[1:])
    persistent_notes: list[str] = []
    if not cancelled:
        for t in prior:
            if _PERM_PREF_RE.search(t) and not _TEMP_SCOPE_RE.search(t):
                persistent_notes.append(t[:140])
    if persistent_notes:
        cues.append(
            "【本会话长期有效偏好（务必遵守，除非本轮明确声明本次例外）】"
            + " | ".join(persistent_notes[-2:])
        )

    # 2. Detect explicit task switch / temp isolation
    if prior and re.search(r"换(?:一个|个)(?:完全不同的)?(?:新)?(?:任务|话题|问题)|新任务|新话题|正常(?:聊天|问答)|不用\s*JSON\s*了|取消.{0,10}限制|但就这一次例外", latest, re.I):
        cues.append("【任务切换】本轮是新任务或明确例外，按本轮新要求作答，绝不沿用上一轮的一次性格式/篇幅限制。")

    # 3. Turn-level length & format directives
    if re.search(r"(?:只|限|用)?(?:一|1)\s*句话|one\s+(?:concise\s+)?(?:english\s+)?sentence", latest, re.I):
        cues.append("【严格一句】仅输出恰好 1 句完整话，禁止分多句、禁止开场白/解释/例子/总结。")
    elif re.search(r"(?:不超过|限|控制在|压到|以内)\s*\d+\s*字|简短|精简|压缩|极简", latest):
        cues.append("【精简控长】严格遵守字数/句数上限，直奔核心结论，零开场白、零背景铺垫、零总结和客套结尾。")
    elif re.search(r"详细|完整(?:方案|说明|解释|列出|描述|流程)|逐行|逐条|深入|全面|充分展开", latest):
        cues.append("【充分完整】用户明确要求详细/完整，必须覆盖所有指定阶段、条件、原理和关键边界，切勿敷衍过短。")

    if re.search(r"(?:只|仅)(?:输出|给|返回|要)\s*(?:一个)?\s*(?:Python|SQL|CSS|YAML|TypeScript|JS|代码)?\s*代码块|(?:只要|只给)代码(?:块)?", latest, re.I):
        cues.append("【纯代码块】仅输出单个代码块，代码块之外禁止出现任何文字、道歉、说明或示例。")
    if re.search(r"只(?:给|输出|返回)(?:可直接复制|最终|修改后|改写后)?(?:的)?(?:正文|译文|结果|版本|通知|短信|标语|这一行|一行|数字|命令|正则|表格)", latest, re.I):
        cues.append("【直接交付】只输出用户要的成品本身，禁止加“好的/修改如下：/译文：/抱歉”等前缀、多余引号或结尾说明。")
    if re.search(r"纯文本|不要(?:任何)?\s*Markdown|禁止使用(?:任何)?\s*Markdown|去掉(?:所有)?\s*Markdown", latest, re.I):
        cues.append("【纯文本禁MD】严禁出现 `#`、`- `、`*`、`**`、代码块围栏等任何 Markdown 标记。")
    if re.search(r"不要(?:任何)?解释|不要过程|不要说明|不要总结|不要开场白|不要建议|不想听建议|不要提|不要出现|不能出现|不要修改其他|原样保留|一字不改|不要反问|别老反问", latest):
        cues.append("【严格负面约束】输出前逐条自检本轮所有“不要/禁止/原样保留”条款，做到零违背。")

    # 4. Multi-turn refinement / correction absorption
    if prior and (_CORRECTION_RE.search(latest) or re.search(r"不要删掉|补回|补上|保留原|其他不变|加上|再加|改成|改一下", latest)):
        recent_chain = [t[:100] for t in prior[-3:]]
        cues.append(
            "【多轮修正与纠错】吸收前面全部仍有效约束（"
            + " → ".join(recent_chain)
            + "），精准修正用户指出的问题，保留原本正确部分；绝不重犯上轮错误，也不要先写冗长道歉开场白。"
        )

    if not cues:
        return ""
    return "\n".join(cues)


# ── Arm D2: Enhanced Safe Post-Generation Response Guard ─────────────────────

_GUARD_PREAMBLE_RE = re.compile(
    r"^\s*(?:"
    r"(?:好的|好哒|当然|当然可以|没问题|明白|收到|了解)[！!，,。.\s]*(?:以下是|下面是|为您整理|为您修改|为您改写|为您生成|修改后如下|改写如下|精简如下)?[^：\n]{0,12}[:：]?\s*\n?"
    r"|(?:修改后|改写后|精简后|优化后|翻译结果|译文|最终版本|调整后|结果|纯文本版|正文)(?:的(?:版本|内容|正文|通知|回答|结果))?\s*[:：]\s*\n?"
    r"|(?:以下是|下面是)[^：\n]{0,18}[:：]\s*\n?"
    r"|(?:非常)?(?:抱歉|不好意思)[，,！!。\s]*(?:刚才|刚刚|前面)?[^。\n]{0,28}[。！!\n]\s*"
    r")",
    re.I,
)
_GUARD_TAIL_FLUFF_RE = re.compile(
    r"(?:\n\s*|\s*)(?:"
    r"(?:希望(?:这|以上|上述|能)?对(?:你|您)有(?:所)?帮助|祝(?:你|您)(?:工作|使用|一切)?顺利)"
    r"|(?:如果|若|如)?(?:还)?有(?:任何|其他|什么)?(?:问题|疑问|需要)[，, ]*(?:欢迎|请)?随时(?:找我|告诉我|提问|联系|开口|说)"
    r"|(?:你|您)?(?:还)?需要(?:我)?(?:进一步|再|继续|了解|展开|补充|帮忙)[^。！!\n]{0,36}[？?]"
    r"|有需要(?:直接说|随时说|再找我)|直接说就行|包在我身上"
    r")[！!。.\s]*$",
    re.I,
)
_FENCE_EXTRACT_RE = re.compile(r"```[A-Za-z0-9_+-]*\s*\r?\n[\s\S]*?\r?\n```")


def apply_response_guard(messages: list[Message], draft: str) -> tuple[str, bool]:
    """Conservative, lossless post-generation response guard (Arm D2).

    Only strips provably violating wrappers/fluff when the user explicitly asked for
    code-only, copy-ready, no-preamble, no-closing, or pure-text output. Never alters
    substantive facts or breaks code/quotes.
    """
    text = (draft or "").strip()
    if not text:
        return draft, False
    user_msgs = [m.content for m in messages if m.role == "user" and not m.tool_results and m.content]
    latest = user_msgs[-1] if user_msgs else ""
    all_users = "\n".join(user_msgs)
    changed = False

    # 1. Pure code-block-only enforcement: if user explicitly demanded ONLY a code block
    #    and draft contains exactly ONE fenced block plus surrounding chatter, keep only the block.
    if re.search(r"(?:只|仅)(?:输出|给|返回|要)\s*(?:一个)?\s*(?:完整)?\s*(?:Python|SQL|CSS|YAML|TypeScript|JS|代码)?\s*代码块|绝不要在代码块外写", latest, re.I):
        blocks = list(_FENCE_EXTRACT_RE.finditer(text))
        if len(blocks) == 1 and blocks[0].group(0).strip() != text:
            text = blocks[0].group(0).strip()
            return text, True

    # 2. Strip obvious preamble labels when user asked for direct/copy-ready/no-preamble
    wants_direct = bool(re.search(
        r"只(?:给|输出|返回)(?:可直接复制|最终|修改后|改写后)?(?:的)?(?:正文|译文|结果|版本|通知|短信|标语|这一行|一行|数字|命令|正则|表格|语句)"
        r"|不要(?:任何)?开场白|不要(?:多余)?道歉|不要前言|直接给结果|只要(?:一句话|数字|命令|正则)",
        latest, re.I,
    )) or bool(re.search(r"永远不要开场白|一律只输出可直接复制|别写.{0,10}废话", all_users))

    if wants_direct:
        stripped = _GUARD_PREAMBLE_RE.sub("", text, count=1).strip()
        if stripped and stripped != text and len(stripped) >= 2:
            text = stripped
            changed = True
        # Unwrap accidental single outer quote pair on copy-ready prose
        if len(text) > 12 and (
            (text.startswith("「") and text.endswith("」") and text.count("「") == 1)
            or (text.startswith("“") and text.endswith("”") and text.count("“") == 1)
        ) and not re.search(r"保留引号|带引号", latest):
            text = text[1:-1].strip()
            changed = True

    # 3. Strip trailing customer-service / unsolicited follow-up question fluff
    wants_no_tail = (
        wants_direct
        or bool(re.search(r"不要(?:结尾|客套|反问|多余)|别老反问|直接收尾|不要总结", latest + "\n" + all_users))
        or len(text) <= 260
    )
    if wants_no_tail and "```" not in text[-120:]:
        trimmed = _GUARD_TAIL_FLUFF_RE.sub("", text).rstrip(" \t\r\n，,")
        if trimmed and trimmed != text and len(trimmed) >= 2:
            text = trimmed
            changed = True

    return text, changed


# Snapshot of the original pre-optimization slim tone/output sections so A_original
# remains reproducible even after production optimizations are merged into src/codepulse/.
_PRE_OPT_SLIM_TONE = (
    "【沟通方式】\n"
    "默认简体中文，代码/命令/错误保留原样。直接、清晰、不奉承、不使用装饰性 emoji。区分已验证、推断与未知，不随用户质疑无据改口。"
)
_PRE_OPT_SLIM_OUTPUT = (
    "【结果交付】\n"
    "用户明确的格式、字段与篇幅优先；要求只输出 JSON 时只给合法 JSON。"
    "并列要点用无序列表，有先后依赖的步骤才编号，各节从 1 开始。文件大小主动换算为易读单位（KB/MB/GB）。"
    "交付成品文件前确认存在完整并用 deliver 登记主入口；正文代码片段与实际落盘文件保持一致，不得正文拆开、落盘却合并成另一个版本。"
)


_PRE_OPT_BALANCED_DIRECTIVE = (
    "【输出详略 · 均匀】用户指定的篇幅优先。简单问题直接答，解释按需举例，限一句时不另附举例或补充。"
    "实施请求给完整实现与验证。事实性小问题（天气、汇率、比分、单位换算等）只给结论和必要建议，"
    "不附加核对过程、口径说明或来源对比。人物介绍交代身份、内容方向、代表信息与来源，不只列账号或追问。"
)


def build_arm_system_prompt(arm: ArmSpec, capability_mode: str = "balanced") -> str:
    """Build exact system prompt for the given arm."""
    if arm.use_live_production:
        return build_system_prompt(directive=directive(capability_mode))
    # For controlled historical Arms A/B/C/D, construct from the exact pre-optimization
    # slim baseline so every arm remains strictly comparable across reruns.
    from codepulse.prompt import assemble_system
    from codepulse.prompt.modules import fixed_modules, optional_modules
    from dataclasses import replace as dc_replace

    mods = []
    for m in fixed_modules():
        if m.name == "tone":
            mods.append(dc_replace(m, content=_PRE_OPT_SLIM_TONE))
        elif m.name == "output":
            mods.append(dc_replace(m, content=_PRE_OPT_SLIM_OUTPUT))
        else:
            mods.append(m)
    hist_dir = _PRE_OPT_BALANCED_DIRECTIVE if capability_mode == "balanced" else directive(capability_mode)
    mods.extend(optional_modules(directive=hist_dir))
    base = assemble_system(mods)
    if arm.use_prompt_patch:
        return base + ARM_B_PROMPT_PATCH
    return base
