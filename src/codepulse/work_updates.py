"""Turn-local cadence for public progress between tool calls."""
from __future__ import annotations

import re
import time


UPDATE_INTERVAL = 45
UPDATE_RULE = (
    f"工具续轮默认静默推进。除非用户另有要求，常规进度说明至少间隔 {UPDATE_INTERVAL} 秒。"
    "仅在仍需较长时间且有实质进展时，用一句话说明新结论或影响。"
    "无需定时或逐批汇报，避免重复计数、预告下一步或单独宣布收尾。"
    "重大风险、须用户介入的阻碍或用户追问进度时及时说明。"
)
_DETAILED = re.compile(
    r'(?:每一?[步轮批次]|逐[步轮批]|实时|随时).{0,12}(?:汇报|报告|播报|同步|说明|更新|进度|进展)'
    r'|详细(?:汇报|说明|展示)(?:执行)?(?:进度|进展|过程)'
    r'|(?:汇报|报告|同步|更新).{0,8}(?:每(?:一)?[步轮批次]|实时进度)'
    r'|(?:progress|status) updates? every\s+(?:step|round|turn|batch)|(?:report|update me|explain) (?:at )?each (?:step|round)',
    re.I,
)
_QUIET = re.compile(r'(?:不必|不要|不用|无需|别|避免|禁止).{0,12}(?:汇报|报告|播报|同步|说明|进度|进展)|只(?:要|给|看)(?:最终)?结果')
_RESULT_ONLY = re.compile(
    r'只(?:需要|要|给|看|输出|返回|提供|展示)(?:我)?(?:最终|最后)?(?:的)?(?:结果|结论|答案|答复)'
    r'|(?:不要|不用|无需|别|禁止)(?:再)?(?:汇报|说明|播报|展示|输出|同步|发送|发|打印)?(?:任何)?(?:执行)?(?:进度|过程|进展)(?!\s*(?:文件|文档|日志|截图))'
    r'|(?:no (?:progress|status) updates?|(?:only|just) (?:(?:give|show|send|tell) (?:me )?|(?:return|output|provide) )?(?:the )?(?:final )?(?:answer|result)|final (?:answer|result) only)\b',
    re.I,
)
_INTERVAL_SHORT_UNIT = re.compile(
    r'(?:每隔?|every\s+)\s*(\d{1,6})\s*(秒钟?|分钟|seconds?|minutes?|secs?|mins?|s)(?![A-Za-z])'
    r'(?=[^。！？\n]{0,16}(?:汇报|报告|播报|同步|说明|更新|进度|进展)|\s*(?:[.,!]|$)|\s*(?:report|update|give me (?:a |an )?(?:status|progress)))',
    re.I,
)
_INTERVAL_EN_PREFIX = re.compile(
    r'(?:progress|status|report|update)[^,.!?\n]{0,24}\bevery\s+(\d{1,6})\s*(seconds?|minutes?|secs?|mins?|s)(?![A-Za-z])',
    re.I,
)
_CLAUSE_BREAK = re.compile(r'[，。！？；,.!;\n]')
_INTERVAL_NEGATION = re.compile(r"(?:不要|不用|不必|无需|别|避免|禁止|\bdon't\b|\bdo\s+not\b|\bno\b)", re.I)
_FENCED_CODE = re.compile(r'```[\s\S]*?```|~~~[\s\S]*?~~~')
_INLINE_CODE = re.compile(r'`[^`\n]*`')
_URL = re.compile(r'https?://[^\s<>，。！？；：（）【】「」『』\]\}"\'`]+', re.I)
_ATTENTION_WORDS = re.compile(
    r'警告|高危|(?:重大|严重|安全|高)风险|不可逆|数据丢失|泄露|阻塞|受阻|遇到阻碍|无法继续|不能继续|必须暂停'
    r'|(?:请|需要|等待|须由)(?:你|您|用户|人工|确认|授权|批准)|授权失败|权限不足|拒绝访问'
    r'|\b(?:blocked|blocker|warning|critical|irreversible|data loss|permission denied|need your|please confirm)\b',
    re.I,
)
_ATTENTION_QUESTION = re.compile(r'[？?](?=\s|$)')
# Compare the reported finding, ignoring a trailing promise. Keep the original
# paragraph intact in the transcript, including any details after the promise.
_NEXT_STEP = re.compile(
    r'(?:^|[。；！\n]|[.!;]\s+)\s*(?:(?:接下来|下一步|随后|最后)[，, ]*(?:我会|我将|我先|我要|将|继续|准备|检查|验证|查看)'
    r'|我(?:会|将|准备|打算|先(?!前)|再|继续)|(?:下面|现在)?继续(?:检查|核查|查看|读取|执行|验证|测试)'
    r"|(?:next,\s*|now\s+)?i(?:'ll| will| am going to)\b)", re.I,
)
_ROUTINE = re.compile(
    r'(?:已完成\s*\d+\s*项操作|正在(?:继续|处理|检查|验证|收尾|整理结果)|(?:任务)?即将完成|'
    r'马上(?:完成|给出结果)|(?:正在)?等待(?:测试|构建|执行)?结果|暂无新进展)[。.!！… ]*'
)


def _finding(text: str) -> str:
    """Ignore obvious status-only messages without guessing the topic of a result."""
    fact = _NEXT_STEP.split(text.strip(), maxsplit=1)[0].strip()
    if _ROUTINE.fullmatch(fact):
        return ''
    return ' '.join(fact.rstrip('。.!！；;').split())


def _needs_attention(text: str) -> bool:
    without_urls = _URL.sub(' ', text)
    if _ATTENTION_WORDS.search(without_urls):
        return True
    without_code = _INLINE_CODE.sub(' ', _FENCED_CODE.sub(' ', without_urls))
    return bool(_ATTENTION_QUESTION.search(without_code))


def _parse_interval(prompt: str) -> int | None:
    for pattern in (_INTERVAL_SHORT_UNIT, _INTERVAL_EN_PREFIX):
        for match in pattern.finditer(prompt):
            before = prompt[:match.start()]
            breaks = list(_CLAUSE_BREAK.finditer(before))
            clause_prefix = before[breaks[-1].end():] if breaks else before
            if _INTERVAL_NEGATION.search(clause_prefix):
                continue
            value = int(match[1])
            if value <= 0:
                continue
            unit = match[2].lower()
            return value * (60 if unit.startswith(('分钟', 'min')) else 1)
    return None


class WorkUpdates:
    """Fold routine commentary only. Hidden updates never restart the interval."""

    def __init__(self, prompt: str = '') -> None:
        self.quiet = bool(_RESULT_ONLY.search(prompt))
        quiet_pref = bool(_QUIET.search(prompt))
        parsed_interval = _parse_interval(prompt) if not self.quiet else None
        self.interval = parsed_interval if parsed_interval is not None else UPDATE_INTERVAL
        self.detailed = bool(parsed_interval is None and not self.quiet and not quiet_pref and _DETAILED.search(prompt))
        self.started = time.monotonic()
        self.last_visible: float | None = None
        self._last_finding = ''

    def observe(self, text: str, *, at: float | None = None, force: bool = False) -> bool:
        """Return whether this pre-tool paragraph should stay at the top level."""
        now = time.monotonic() if at is None else at
        finding = _finding(text)
        if not force and not self.detailed and not _needs_attention(text):
            if self.quiet:
                return False
            if self.last_visible is not None and 0 <= now - self.last_visible < self.interval:
                return False
            if self.last_visible is not None and (not finding or finding == self._last_finding):
                return False
        self.last_visible = now
        self._last_finding = finding
        return True

    def reminder(self, *, at: float | None = None, has_new_result: bool = True, closing: bool = False) -> str:
        if closing:
            return '收尾时不另报进度，结论直接写入最终答复。'
        if self.quiet:
            return '用户只要最终结果，静默执行，不输出普通过程说明。'
        if self.detailed:
            return '按用户指定的频率说明进度。'
        now = time.monotonic() if at is None else at
        since = self.started if self.last_visible is None else self.last_visible
        if has_new_result and now - since >= self.interval:
            return '仅在仍需较长时间且有实质进展时，用一句话说新结论，勿预告下一步。'
        if self.interval != UPDATE_INTERVAL:
            return f'按用户指定的频率，普通进度至少间隔 {self.interval} 秒。本轮静默推进。'
        return '默认静默直接调用下一步工具，不输出常规进度说明。'
