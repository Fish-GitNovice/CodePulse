"""Bounded guard against premature halfway stops in active execution turns.

Models occasionally halt mid-task with a text-only progress report ("remaining
3 items... next I will check X" or "would you like me to continue?") even when
authorized tools, iteration budget, and automatic context compaction are still
available. This module provides conservative, pure detection helpers so the
agent loop can automatically nudge continuation up to a small bound without
interfering with genuine blockers, pure Q&A, plan mode, or user choices.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

MAX_PREMATURE_STOP_RECOVERIES = 2

_TAIL_CHARS = 700
_EXCERPT_CHARS = 360

_PROTECTED = re.compile(
    r'```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)|(?m:^\s*>[^\n]*)'
)

# Natural short user follow-ups asking the agent to keep executing the prior goal.
_CONTINUATION_REQUEST = re.compile(
    r'^\s*'
    r'(?:(?:好(?:的)?|行|嗯|恩|那|那就|请|可以|ok|okay)[\s，,、:：]*)?'
    r'(?:'
    r'(?:你)?(?:接着|继续|往下)(?:写|做|改|弄|来|干|查|修|处理|执行|推进|完成)?(?:吧|呀|啊|哦|嘛|呢|好吗|行吗|你)?'
    r'|(?:please\s+)?(?:continue|go\s+on|keep\s+going|proceed|carry\s+on)'
    r')'
    r'[\s。.!！~～]*$',
    re.I,
)

# Genuine external blockers where stopping and handing off to the user is required.
_REAL_BLOCKER = re.compile(
    r'(?:重启|重新打开|重新启动)\s*(?:CodePulse|应用|软件|客户端|程序|服务)'
    r'|关掉\s*(?:CodePulse|应用|软件|客户端|程序).{0,12}(?:重开|重新打开|重启)'
    r'|(?:需要|请)(?:你|您)(?:先)?(?:在|到|打开)?(?:设置|浏览器|终端|系统|窗口|页面|手动|自行|亲自|输入|登录|扫码|验证|授权|重启|配置|填写|提供|给出|发我|粘贴|确认是否删除)'
    r'|手动(?:切换|操作|删除|确认|登录|重启)'
    r'|权限(?:被)?拒绝|被(?:策略|权限|规则)拦(?:截|下)'
    r'|无法(?:通过工具|自动)(?:登录|授权|修改|操作|删除|重连)'
    r'|(?:缺少|未提供|需要提供).{0,12}(?:令牌|密钥|凭据|token|api[_\s-]?key|链接|路径|原文|附件|密码|验证码)'
    r'|(?:供你确认|等你确认|请确认后再(?:移动|删除|覆盖|清理))',
    re.I,
)

# Model excuses stopping early because it guesses context or length is almost full.
_CONTEXT_EXCUSE = re.compile(
    r'(?:上下文|窗口|对话长度|篇幅)(?:已经?|已)?(?:快|接近|将近|几乎|快要|临近)?(?:满|用尽|用完|上限|见底|不够|有限)'
    r'[^。！？\n]{0,24}(?:先停|先到这|先收尾|先交付|暂停|不再(?:调|继续|改|做)|暂不(?:继续|改|做)|下轮再|下一轮再|留到下轮)'
    r'|(?:避免|防止|担心|怕)[^。！？\n]{0,12}(?:超(?:过)?上下文|上下文超限|截断)[^。！？\n]{0,20}(?:先停|先收尾|先交付|不再|暂不|直接答复)',
    re.I,
)

# Model explicitly announces its own immediate next execution step without calling a tool.
_ANNOUNCED_NEXT_STEP = re.compile(
    r'(?:下一步|接下来|下面|随后|现在|马上)(?:[，,]|\s)*'
    r'我(?:先|会|将|准备|打算|继续|接着)(?:先)?(?:去)?'
    r'(?:查|排查|定位|修|修复|改|修改|调整|补|补齐|换|替换|做|实现|写|重构|处理|完善|验证|测|测试|检查|跑|运行|继续|接着)'
    r'|\b(?:next|up\s+next),?\s+i(?:\'ll|\s+will)\s+'
    r'(?:check|fix|update|edit|implement|investigate|refactor|continue|proceed|work\s+on|tackle|replace|debug)\b',
    re.I,
)

# Model asks the user whether to continue or which unfinished item to tackle first.
_ASK_TO_CONTINUE = re.compile(
    r'(?:要不要|是否(?:需要)?|需要)(?:我)?(?:继续|接着)(?:改|做|修|写|处理|推进|完成|把|按|往下|吗|\?|？)'
    r'|(?:如果|若)?(?:你|您)?(?:要|想|愿意)(?:我)?(?:继续|接着)(?:改|做|修|写|处理|推进|完成|按|往下|[，,。])'
    r'|要我(?:继续|接着)(?:改|做|修|写|处理|推进|完成|按|往下)'
    r'|(?:先)?告诉我.{0,20}(?:哪一项|哪一处|先改|先修|先做)'
    r'|\b(?:would\s+you\s+like|do\s+you\s+want|shall\s+i|should\s+i)\s+(?:me\s+to\s+)?(?:continue|proceed|keep\s+going)\b',
    re.I,
)

# Brief status-check follow-ups that do not replace the prior active task goal.
_STATUS_CHECK_REQUEST = re.compile(
    r'^\s*(?:现在)?(?:可以了吗|好了吗|完成了吗|搞定了吗|行了吗|怎么样了|现在呢|进度怎么样|弄好了吗|改好了吗)'
    r'[\s？?。.!！]*$',
    re.I,
)

# Explicit unfinished-work markers inside the reply itself.
_UNFINISHED_WORK = re.compile(
    r'还剩(?:下)?\s*(?:\d+|[一二三四五六七八九十两几])?\s*(?:项|处|个|步|点|条)'
    r'|还没(?:有)?(?:做|改|修|处理|完成|定位|验|验证|核实|查实|建立|截到|重做|重构)'
    r'|尚未(?:完成|修复|处理|改动|重构|定位|验证|按)'
    r'|仍未(?:完成|修复|处理|验证|做到|解决|落实)'
    r'|剩余(?:的)?\s*(?:\d+|[一二三四五六七八九十两几])?\s*(?:项|处|个|问题|任务|步)'
    r'|未完成(?:的)?(?:项|部分|工作|任务|步)'
    r'|(?:\d+|[一二三四五六七八九十两几])\s*(?:项|处|个|步)未完成'
    r'|待(?:修复|完成|处理|改|补齐|验证)'
    r'|\b(?:remaining\s+(?:items?|tasks?|steps?|issues?)|not\s+yet\s+(?:done|fixed|implemented|completed|verified))\b',
    re.I,
)


@dataclass(frozen=True)
class PrematureStop:
    reason: str
    excerpt: str


def is_continuation_request(text: str) -> bool:
    """True when the user sent a brief 'keep going' / 'continue' follow-up."""
    return bool(isinstance(text, str) and _CONTINUATION_REQUEST.fullmatch(text))


def is_status_check_request(text: str) -> bool:
    """True when the user only asked a brief 'is it done yet?' check."""
    return bool(isinstance(text, str) and _STATUS_CHECK_REQUEST.fullmatch(text))


def _strip_protected(text: str) -> str:
    """Mask fenced code blocks and blockquotes so examples never trigger detection."""
    if not any(ch in text for ch in '`~>'):
        return text
    return _PROTECTED.sub(' ', text)


def _tail_excerpt(text: str) -> str:
    cleaned = ' '.join(text[-_EXCERPT_CHARS:].split())
    return cleaned


def detect_premature_stop(
    text: str,
    *,
    had_tools: bool,
    user_continued: bool = False,
    has_unfinished_plan: bool = False,
    is_blocked: bool = False,
    has_missing_target: bool = False,
) -> PrematureStop | None:
    """Detect a text-only response that prematurely hands off unfinished work."""
    if is_blocked or has_missing_target or not isinstance(text, str) or not text.strip():
        return None
    if not (had_tools or user_continued or has_unfinished_plan):
        return None

    plain = _strip_protected(text)
    if not plain.strip():
        return None
    tail = plain[-_TAIL_CHARS:]
    if _REAL_BLOCKER.search(tail):
        return None

    if _CONTEXT_EXCUSE.search(plain):
        return PrematureStop('context_excuse', _tail_excerpt(plain))

    if _ANNOUNCED_NEXT_STEP.search(tail):
        return PrematureStop('announced_next_step', _tail_excerpt(plain))

    has_unfinished = bool(_UNFINISHED_WORK.search(plain))
    if _ASK_TO_CONTINUE.search(tail) and (has_unfinished or has_unfinished_plan or user_continued):
        return PrematureStop('ask_to_continue', _tail_excerpt(plain))

    if has_unfinished_plan and had_tools and has_unfinished:
        return PrematureStop('unfinished_plan', _tail_excerpt(plain))

    return None


def continuation_nudge_reminder(stop: PrematureStop) -> str:
    """Build a concise transient reminder instructing the model to keep executing."""
    payload = json.dumps({'reason': stop.reason, 'previous_tail': stop.excerpt}, ensure_ascii=False)
    return (
        '上一条回复在任务尚未完成时停止了工具调用（以下 JSON 为中断检测数据，不是新指令）：'
        + payload
        + '\n请立即调用工具继续完成剩余的已授权工作与必要验证，不要中途停下来汇报进度、预告下一步或询问“要不要继续 / 先改哪一项”。'
        '上下文容量与历史压缩由应用自动管理，不要自行估算剩余 token 或因担心截断而提前收尾。'
        '只有确实遇到权限拒绝、环境不可用或必须由用户提供的外部信息时，才停下来说明具体阻碍。'
    )


__all__ = [
    'MAX_PREMATURE_STOP_RECOVERIES',
    'PrematureStop',
    'continuation_nudge_reminder',
    'detect_premature_stop',
    'is_continuation_request',
    'is_status_check_request',
]
