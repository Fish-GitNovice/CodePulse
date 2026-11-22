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

from .decision import Clarification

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


def _lines(text: str) -> list[str]:
    """去掉代码围栏与引用块后按行切开：那里的编号是示例，不是候选。"""
    plain = QUOTE.sub(' ', FENCE.sub(lambda match: '\n' * match[0].count('\n'), text))
    return [line.rstrip() for line in plain.splitlines()]


def _clean(line: str) -> str:
    return line.strip().strip('*_').strip()


def pending_choice(text: object) -> Clarification | None:
    """回复以"问题句 + 编号候选"收尾时，还原成一次等待中的追问。"""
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
            return None
        if not 1 <= len(label) <= OPTION_CHARS:
            return None
        options.insert(0, label)
        expected = number - 1
        index -= 1
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS or expected != 0:
        return None
    while index >= 0 and not lines[index].strip():
        index -= 1
    if index < 0:
        return None
    question = _clean(lines[index])
    if not 4 <= len(question) <= QUESTION_CHARS or not question.endswith(QUESTION_END):
        return None
    # 问题句前面的引导语（“先确认你想要的方向，再动手：”）是理由，不是题干。
    lead = ''
    for line in reversed(lines[:index]):
        if not line.strip():
            continue
        lead = _clean(line).rstrip('：:')
        break
    spoken = (question+lead).casefold()
    if not any(cue in spoken for cue in ADDRESSED) or question.startswith(EXPLAINING):
        return None
    return Clarification(question=question,
                         missing_information=question.rstrip(''.join(QUESTION_END)),
                         reason=lead[:200],
                         options=tuple({'label': option, 'value': option} for option in options))
