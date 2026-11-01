"""Conservative Markdown boundaries; unfinished tails are never parsed."""
from __future__ import annotations

import codecs
import re
from functools import lru_cache

FENCE_START = re.compile(r'^```', re.MULTILINE)  # JS equivalent: /^```/gm
FENCE = re.compile(r'^(`{3,})([^\n]*)$')

# Only heading decorations are presentation noise. Literal emoji in prose,
# user messages and code must retain their original meaning.
_HEADING_ICON = re.compile(
    r'^( {0,3}(?:#{1,6}[ \t]+)?(?:\*\*|__)?)'
    r'(?:[\U0001f300-\U0001faff\u2600-\u27bf\u231a\u231b\u23e9-\u23f3\u23f8-\u23fa]'
    r'[\ufe0e\ufe0f\u200d\U0001f3fb-\U0001f3ff]*[ \t]*)+'
)
_STYLE_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')
_STATUS_LABEL = re.compile(
    r'(?P<prefix>^ {0,3}(?:#{1,6}[ \t]+|[-*+][ \t]+|\d+[.)][ \t]+)?(?:\*\*|__)?'
    r'|(?<!\\)\|[ \t]*(?:\*\*|__)?)'
    r'(?P<mark>[✓✔✅☑✕✖❌❎]|√(?=[ \t|\r\n]|$))[\ufe0e\ufe0f]?[ \t]*'
)
# 行内判定全部预编译：这些函数在流式期间每帧跑一次全量行扫描。
_HEADING_PREFIX = re.compile(r'^ {0,3}(?:#{1,6}[ \t]+|\*\*|__)')
_LIST_ITEM = re.compile(r'^\s*(?:[-+*]|\d+[.)])\s')
_BOLD_PREFIX = re.compile(r'^(?:\*\*|__)[ \t]*')
_SQRT_OPERAND = re.compile(r'[\dA-Za-z(.]')
_REDUNDANT_POSITIVE = re.compile(r'^(?:支持|有|是|已|成功|完成|启用|开启|可用|通过)')
_REDUNDANT_NEGATIVE = re.compile(r'^(?:无|没有|不|未|失败|禁用|关闭|暂不)')
_TICKS = re.compile(r'`+')


@lru_cache(maxsize=64)
def _fence_closer(char: str, count: int, *, keep_newline: bool = False):
    """共享的收围栏判定：marker 字符与长度组合有限，缓存编译结果。"""
    tail = r'(?:\r?\n)?' if keep_newline else ''
    return re.compile(r' {0,3}' + re.escape(char) + '{' + str(count) + r',}[ \t]*' + tail)


@lru_cache(maxsize=64)
def _code_span_closer(marker: str):
    return re.compile(r'(?<!`)' + re.escape(marker) + r'(?!`)')


def _status_words(text):
    def replace(match):
        tail = match.string[match.end():].lstrip()
        content = _BOLD_PREFIX.sub('', tail).split('|', 1)[0].strip()
        mark = match.group('mark')
        # A square root followed by an operand is mathematical notation.
        if mark == '√' and _SQRT_OPERAND.match(content):
            return match.group(0)
        positive = mark in '√✓✔✅☑'
        redundant = _REDUNDANT_POSITIVE if positive else _REDUNDANT_NEGATIVE
        if redundant.match(content):
            return match.group('prefix')
        word = '支持' if positive else '不支持'
        return match.group('prefix') + word + ('' if not content else '：')

    # Code spans (including an unfinished live span) remain literal.
    parts, start = [], 0
    while start < len(text):
        opening = _TICKS.search(text, start)
        if opening is None:
            parts.append(_STATUS_LABEL.sub(replace, text[start:]))
            break
        begin = opening.start()
        parts.append(_STATUS_LABEL.sub(replace, text[start:begin]))
        marker = opening.group()
        closing = _code_span_closer(marker).search(text, begin + len(marker))
        finish = len(text) if closing is None else closing.end()
        parts.append(text[begin:finish])
        start = finish
    return ''.join(parts)


def _label_lines(text: str, fence):
    """Rewrite one run of完整 lines; ``fence`` carries the cross-line state."""
    result = []
    for line in text.splitlines(keepends=True):
        marker = _STYLE_FENCE.match(line)
        if fence:
            if _fence_closer(fence[0], len(fence), keep_newline=True).fullmatch(line):
                fence = None
        elif marker:
            fence = marker.group(1)
        elif not line.startswith(('    ', '\t')) and not line.lstrip().startswith('>'):
            line = _status_words(line)
            # Require Markdown heading syntax; ordinary sentences are literal.
            if _HEADING_PREFIX.match(line):
                line = _HEADING_ICON.sub(r'\1', line)
        result.append(line)
    return ''.join(result), fence


def plain_response_labels(source: str) -> str:
    """Use plain headings and status words; keep code and quotes literal.

    Scan the complete current source so split streaming chunks and restored
    history use the same formatting without modifying stored conversation data.
    """
    return _label_lines(source, None)[0]


class PlainLabelStream:
    """Freeze completed lines so a streaming frame only rewrites its live tail.

    流式期间每帧都会把累计正文交给 `plain_response_labels`，逐行正则写回全文
    会让总开销随长度平方级增长。已完成的行一旦落定就不再变化，这里只把最后一个
    未闭合的行当作活尾重算；围栏状态跟着冻结区一起推进。前缀被替换或缩短时整体
    重建，因此与无状态版本结果一致。
    """

    __slots__ = ('_done', '_output', '_joined', '_fence', '_probe', '_dirty')

    # 只用于检测前缀被原地改写（同长度不同内容）的低成本尾巴比对。
    _PROBE = 64

    def __init__(self):
        self._done = 0
        self._output: list[str] = []
        self._joined = ''
        self._fence = None
        self._probe = ''
        self._dirty = False

    def reset(self):
        self._done = 0
        self._output.clear()
        self._joined = ''
        self._fence = None
        self._probe = ''
        self._dirty = False

    def render(self, source: str) -> str:
        # `splitlines()` 还认 Unicode 行分隔符；这类正文极罕见，直接全量重算。
        if '\u2028' in source or '\u2029' in source:
            self.reset()
            return plain_response_labels(source)
        cut = max(source.rfind('\n'), source.rfind('\r')) + 1
        if cut < self._done or not self._prefix_matches(source):
            self.reset()
        if cut > self._done:
            label, self._fence = _label_lines(source[self._done:cut], self._fence)
            self._output.append(label)
            self._done = cut
            self._probe = source[max(0, cut - self._PROBE):cut]
            self._dirty = True
        if self._dirty:
            self._joined = ''.join(self._output)
            self._dirty = False
        # 活尾至多一行，与冻结前缀拼接才是每帧必然的 O(全文) 拷贝。
        tail, _ = _label_lines(source[self._done:], self._fence)
        return self._joined + tail

    def _prefix_matches(self, source: str) -> bool:
        if not self._probe:
            return True
        if len(source) < self._done:
            return False
        return source[self._done - len(self._probe):self._done] == self._probe


def splitStable(source: str):
    """Split at the final unmatched line-start fence; inline ``` is inert."""
    fences = list(FENCE_START.finditer(source))
    cut = fences[-1].start() if len(fences) % 2 else len(source)
    return source[:cut], source[cut:]


def fence_blocks(source: str, *, include_open=False):
    """Fenced code blocks as (language, lines), in source order.

    语言标签和内容行必须来自同一次扫描：早前语言是另用一条正则取
    "每个开围栏行"，一旦有围栏被跳过（比如单行围栏不配卡片），下标就错位了。
    """
    blocks, body, marker, language = [], None, None, ''
    for line in source.splitlines():
        match = FENCE.fullmatch(line)
        if body is None:
            if match:
                body, marker = [], match.group(1)
                language = match.group(2).strip()
        elif _fence_closer(marker[0], len(marker)).fullmatch(line):
            blocks.append((language, body))
            body, marker, language = None, None, ''
        else:
            body.append(line)
    if include_open and body is not None:
        blocks.append((language, body))
    return blocks


class UTF8Stream:
    def __init__(self):
        self._decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')

    def feed(self, chunk: bytes) -> str:
        return self._decoder.decode(chunk, final=False)

    def finish(self) -> str:
        return self._decoder.decode(b'', final=True)


def fence_tail(source: str):
    """Return (language, body, closed) for a tail beginning with a fence."""
    first, sep, rest = source.partition('\n')
    match = FENCE.fullmatch(first)
    if not match:
        return None
    marker, language = match.groups()
    closer = _fence_closer(marker[0], len(marker))
    lines = rest.splitlines(keepends=True) if sep else []
    body = []
    for line in lines:
        if closer.fullmatch(line.rstrip('\r\n')):
            return language.strip(), ''.join(body).removesuffix('\n'), True
        body.append(line)
    return language.strip(), ''.join(body).removesuffix('\n'), False


def stable_cut(source: str, *, done=False) -> int:
    """Freeze completed paragraphs/fences, retaining the ambiguous last block.

    A list or table is kept together until the next non-list paragraph; inline
    backticks never open a fence. A closing fence without a newline stays in
    the tail until EOF so a split closing delimiter is handled consistently.
    """
    if done:
        return len(source)
    offset = cut = 0
    opened = None
    list_group = False
    blank_after_list = False
    for line in source.splitlines(keepends=True):
        raw = line.rstrip('\r\n')
        complete = line.endswith('\n')
        match = FENCE.fullmatch(raw)
        if opened:
            if _fence_closer(opened[0], len(opened)).fullmatch(raw):
                if complete:
                    cut = offset+len(line)
                    opened = None
            offset += len(line)
            continue
        if match and complete:
            cut = offset
            opened = match.group(1)
            list_group = blank_after_list = False
        elif not raw.strip() and complete:
            if list_group:
                blank_after_list = True
            else:
                cut = offset+len(line)
        elif raw.strip():
            item = bool(_LIST_ITEM.match(raw))
            if list_group and blank_after_list and not item and not raw.startswith((' ', '\t')):
                cut = offset
                list_group = False
            list_group = list_group or item or '|' in raw
            blank_after_list = False
        offset += len(line)
    return cut
