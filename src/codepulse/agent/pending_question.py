"""正文里把选项摆给用户看，就是"停在这里等回答"。

`ask_user` 是首选路径：问题存成结构化的工具调用，界面据此弹卡片、把回合停在等待
态。模型有时不调工具，直接在回复里写一句问题加一串编号选项——从用户那一侧看，
这和 `ask_user` 是同一件事，但运行时只认工具调用，于是这一轮被记成"已完成"，
用户还没答，对话就已经收尾了。

这里把那类正文还原成一个 `Clarification`。判定要保守：只在**回复末尾**、编号从
1 连续、问题句紧邻选项这几条同时成立时才成立，宁可漏判成正常收尾，也不能把普通
回答里的疑问句变成一张逼用户选的卡片。
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .decision import Clarification

if TYPE_CHECKING:
    from ..llm import Request
    from .runner import Agent
    from .runner_helpers import _TurnRunState
    from .types import _Response


def supports_text_confirmation(
    agent: Agent, state: _TurnRunState, request: Request, response: _Response,
) -> bool:
    """Only the built-in non-tool confirmation channel can pause a text-only reply."""
    from ..prompt.projection import is_builtin_system_prompt

    return (
        not agent.dont_ask and not agent.is_subagent and state.turn_contract is None
        and is_builtin_system_prompt(agent.system)
        and response.end is not None and response.end.stop_reason != 'refusal'
        and not any(tool.get("name") == "ask_user" for tool in request.tools)
    )


# 只看回复尾部：中间出现的"问题 + 编号"是解释的一部分，不是停下来等回答。
TAIL_CHARS = 1600
# 选项条数：正文里的候选比工具调用松一点，但排到五六条的已经是清单而不是选择题。
MIN_OPTIONS = 2
MAX_OPTIONS = 5
# 一个选项写成一整段就是在讲道理，不是在给候选。
OPTION_CHARS = 80
# 题干长度：一个问题句，不是一段背景。
QUESTION_CHARS = 120
FENCE = re.compile(r'```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)')
QUOTE = re.compile(r'(?m)^\s*>.*$')
# 编号前缀：接受 `1.` `1、` `1)` `1）`，前面允许 Markdown 的列表符号与强调符号。
NUMBERED = re.compile(r'^[\s*_+-]*(\d{1,2})\s*[.、)）]\s*(\S.*)$')
QUESTION_END = ('？', '?')
# 问句得是**问用户**的。自问自答式的解释（“声音为什么不对？1…2…”）是讲道理；
# 带第二人称、疑问词或确认/挑选措辞的才算把决定交给用户。
ADDRESSED = ('你', '您', '哪', '是否', '要不要', '吗', '确认', '请', '选', '告诉我', '回复',
             'you', 'which')
# 以“为什么”开头的是解释题，答案在下面几行里，不在用户身上。
EXPLAINING = ('为什么', '为何', '因为什么')
# 末尾单行二选一确认兜底：必须带明确要求确认/回复/选择的措辞，或问号后紧跟“确认后立刻处理”的等待尾语。
INLINE_CONFIRM_LEAD = re.compile(
    r'(?:请(?:你|您)?(?:先)?(?:回复确认|回复|确认|告诉我|选择|决定|指示|明确)|'
    r'需要(?:你|您)(?:先)?(?:确认|决定|选择)|'
    r'先确认(?:一下)?|等你确认|确认一下)',
)
INLINE_WAIT_TAIL = re.compile(
    r'^(?:(?:你|您)?(?:回复|确认|告诉我|决定|选好)(?:一下)?后(?:我|这边)?(?:会|再|就)?'
    r'(?:立刻|马上|立即|开始|继续|按你的选择|再)?'
    r'(?:处理|执行|删除|清理|移除|操作|继续|推进|动手|落盘|修改|开始)|'
    r'确认后即(?:可|刻)(?:处理|执行|继续|删除|清理)|'
    r'等(?:你|您)?确认后再(?:处理|执行|继续|动手|删除|清理)|'
    r'等待(?:你|您)?的?确认)[。！!.]?$',
)
_INLINE_PREFIX_STRIP = re.compile(
    r'^(?:(?:请(?:你|您)?(?:先)?(?:回复确认|回复|确认|告诉我|选择|决定|指示|明确)|'
    r'需要(?:你|您)(?:先)?(?:确认|决定|选择)|先确认(?:一下)?|请问(?:你|您)?)[：:，,\s]*)+',
)
_INLINE_OPTION_LEAD = re.compile(
    r'^(?:(?:这次|本次|这里|现在|当前|下一步)?(?:你|您)?(?:是|是要|是否要|是否|要|想|希望|倾向于|打算|准备|需要))\s*',
)
_INLINE_SECOND_LEAD = re.compile(r'^(?:是|要)\s*')
_INLINE_CHOICE_SEP = re.compile(r'[，,、\s]*还是\s*')
_INLINE_OPT_MAX = 40


def _lines(text: str) -> list[str]:
    """去掉代码围栏与引用块后按行切开：那里的编号是示例，不是候选。"""
    plain = QUOTE.sub(' ', FENCE.sub(lambda match: '\n' * match[0].count('\n'), text))
    return [line.rstrip() for line in plain.splitlines()]


def _clean(line: str) -> str:
    return line.strip().strip('*_').strip()


def _split_top_level_dunhao(text: str) -> list[str]:
    """仅在括号外按顿号拆分，避免把「移入回收站（含 a、b）」拆碎。"""
    parts: list[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch in '（(':
            depth += 1
        elif ch in '）)' and depth > 0:
            depth -= 1
        elif ch == '、' and depth == 0:
            parts.append(text[start:idx].strip())
            start = idx + 1
    parts.append(text[start:].strip())
    return parts


def _pending_inline_choice(lines: list[str]) -> Clarification | None:
    """兜底识别末尾单行显式确认二选一（如「请回复确认：是直接永久删除，还是移入回收站？确认后我会立刻处理。」）。"""
    index = len(lines) - 1
    while index >= 0 and not lines[index].strip():
        index -= 1
    if index < 0:
        return None
    tail = _clean(lines[index])
    if not 10 <= len(tail) <= 180:
        return None
    q_pos = max(tail.rfind('？'), tail.rfind('?'))
    if q_pos < 0:
        return None
    after_q = tail[q_pos + 1:].strip()
    has_wait_tail = bool(after_q and INLINE_WAIT_TAIL.match(after_q))
    if after_q and not has_wait_tail:
        return None
    before_q = tail[:q_pos].strip()
    if not before_q or before_q[-1] in '”"』」':
        return None
    sentence_cut = max(before_q.rfind('。'), before_q.rfind('！'), before_q.rfind('!'))
    sentence = _clean(before_q[sentence_cut + 1:]) if sentence_cut >= 0 else before_q
    question = sentence + tail[q_pos]
    if not 6 <= len(question) <= QUESTION_CHARS:
        return None
    if any(word in sentence for word in EXPLAINING):
        return None
    if not has_wait_tail and not INLINE_CONFIRM_LEAD.search(sentence):
        return None
    body = _INLINE_PREFIX_STRIP.sub('', sentence).strip()
    if '：' in body:
        body = body.rsplit('：', 1)[-1].strip()
    elif ':' in body:
        body = body.rsplit(':', 1)[-1].strip()
    parts = _INLINE_CHOICE_SEP.split(body)
    if len(parts) != 2:
        return None
    left_raw, right_raw = parts[0].strip(' ，,、。；;'), parts[1].strip(' ，,、。；;')
    left_clean = _INLINE_OPTION_LEAD.sub('', left_raw).strip(' ，,、')
    right_clean = _INLINE_SECOND_LEAD.sub('', right_raw).strip(' ，,、')
    if len(right_clean) < 2:
        right_clean = right_raw
    if len(left_clean) < 2:
        left_clean = left_raw
    options: list[str]
    if '，' not in left_clean and ',' not in left_clean and '、' in left_clean:
        split_left = _split_top_level_dunhao(left_clean)
        if 2 <= len(split_left) <= 3 and all(2 <= len(item) <= 24 for item in split_left):
            options = [*split_left, right_clean]
        else:
            options = [left_clean, right_clean]
    else:
        options = [left_clean, right_clean]
    if not MIN_OPTIONS <= len(options) <= 4:
        return None
    if any(not 2 <= len(opt) <= _INLINE_OPT_MAX for opt in options):
        return None
    if len({opt.casefold() for opt in options}) != len(options):
        return None
    lead = ''
    for line in reversed(lines[:index]):
        if not line.strip():
            continue
        lead = _clean(line).rstrip('：:')
        break
    return Clarification(
        question=question,
        missing_information=question.rstrip(''.join(QUESTION_END)),
        reason=(lead or after_q.rstrip('。！!.'))[:200],
        options=tuple({'label': opt, 'value': opt} for opt in options),
    )


def pending_choice(text: object, *, user_text: str = '') -> Clarification | None:
    """Distinguish an actual question from an explicitly requested closing example."""
    choice = _parse_choice(text)
    if choice and user_text and re.search(
        r'原样|逐字|格式|结尾|末尾|示例|模板|文案|照抄|verbatim|end with|example|template', user_text, re.I,
    ):
        def normalize(value: str) -> str:
            return re.sub(r'[\s*_"“”‘’]+', '', value)

        user = normalize(user_text)
        if (normalize(choice.question) in user or
                (choice.options and all(normalize(item["label"]) in user for item in choice.options))):
            return None
    return choice


def _parse_choice(text: object) -> Clarification | None:
    """回复以"问题句 + 编号候选"或显式末尾二选一确认收尾时，还原成一次等待中的追问。"""
    if not isinstance(text, str) or not text.strip():
        return None
    lines = _lines(text[-TAIL_CHARS:])
    index = len(lines) - 1
    while index >= 0 and not lines[index].strip():
        index -= 1
    options: list[str] = []
    expected = None
    while index >= 0:
        match = NUMBERED.match(lines[index])
        if match is None:
            break
        number, label = int(match.group(1)), _clean(match.group(2))
        # 从后往前收，编号必须倒着连续（3、2、1）：乱序或跳号说明这是别的列表。
        if expected is not None and number != expected:
            return _pending_inline_choice(lines)
        if not 1 <= len(label) <= OPTION_CHARS:
            return _pending_inline_choice(lines)
        options.insert(0, label)
        expected = number - 1
        index -= 1
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS or expected != 0:
        return _pending_inline_choice(lines)
    while index >= 0 and not lines[index].strip():
        index -= 1
    if index < 0:
        return _pending_inline_choice(lines)
    question = _clean(lines[index])
    if not 4 <= len(question) <= QUESTION_CHARS or not question.endswith(QUESTION_END):
        return _pending_inline_choice(lines)
    # 问题句前面的引导语（“先确认你想要的方向，再动手：”）是理由，不是题干。
    lead = ''
    for line in reversed(lines[:index]):
        if not line.strip():
            continue
        lead = _clean(line).rstrip('：:')
        break
    spoken = (question+lead).casefold()
    if not any(cue in spoken for cue in ADDRESSED) or question.startswith(EXPLAINING):
        return _pending_inline_choice(lines)
    return Clarification(question=question,
                         missing_information=question.rstrip(''.join(QUESTION_END)),
                         reason=lead[:200],
                         options=tuple({'label': option, 'value': option} for option in options))
