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
_LIST_HEADING = re.compile(
    r'^(?P<indent>[ \t]*)(?P<marker>(?P<num>\d+)[.)]|[-*+])[ \t]+'
    r'(?P<hashes>#{1,6})[ \t]+(?P<body>[^\r\n]*)(?P<eol>\r?\n?)$'
)
_BOLD_HEADING_MAX_CHARS = 30
_BOLD_HEADING_TAIL = '。！？.!?；;，,、：:'
_NUMBERED_ITEM_PREFIX = re.compile(r'^(?:\d+[.)、．]\s*|[（(]\d+[)）]\s*)')
_ATX_HEADING = re.compile(r'^ {0,3}#{1,6}[ \t]+(?P<body>[^\r\n]*)')
_BOLD_HEADING = re.compile(
    r'^ {0,3}(?:\*\*(?P<star>[^*\r\n]+)\*\*|__(?P<under>[^_\r\n]+)__)[ \t]*\r?\n?$'
)
# 带显式顺序词的章节（第一阶段 / 第二步 / Phase 2 等）属于分步流程，跨节延续序号是合理的；
# 其余分类/优先级标题（高优先级 / 中优先级 / 低优先级、主题小节）各节独立，不允许跨节续号。
_PHASE_HEADING = re.compile(
    r'(?:阶段|步骤|Step\s*\d+|Phase\s*\d+|Part\s*\d+|第\s*[一二三四五六七八九十\d]+\s*[步阶段章节回篇])',
    re.IGNORECASE,
)
_TOP_ORDERED = re.compile(r'^(?P<num>\d+)(?P<delim>[.)])(?P<gap>[ \t]+)(?P<rest>[^\r\n]*\r?\n?)$')
_TOP_UNORDERED = re.compile(r'^[-*+][ \t]+')
_PLAIN_PRIORITY_HEADING = re.compile(r'^【?(?:高|中|低|紧急|重要|次要)优先级】?[：:]?\s*\r?\n?$')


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


def _new_label_state() -> dict:
    return {
        'fence': None,
        'pending_dedent': None,
        'dedent_active': False,
        'top_ol_last': 0,
        'section_ol_offset': 0,
        'awaiting_section_ol': False,
    }


def _copy_label_state(state: dict) -> dict:
    return {
        'fence': state['fence'],
        'pending_dedent': state['pending_dedent'],
        'dedent_active': state['dedent_active'],
        'top_ol_last': state['top_ol_last'],
        'section_ol_offset': state['section_ol_offset'],
        'awaiting_section_ol': state['awaiting_section_ol'],
    }


def _section_heading_text(line: str) -> str | None:
    atx = _ATX_HEADING.match(line)
    if atx:
        return atx.group('body').strip()
    if _PLAIN_PRIORITY_HEADING.match(line):
        return line.strip()
    bold = _BOLD_HEADING.match(line)
    if not bold:
        return None
    text = (bold.group('star') or bold.group('under') or '').strip()
    if not 2 <= len(text) <= _BOLD_HEADING_MAX_CHARS:
        return None
    if _NUMBERED_ITEM_PREFIX.match(text):
        return None
    if text[-1] in '：:':
        stripped = text.rstrip('：:').strip()
        if 2 <= len(stripped) <= 16 and not any(ch in stripped for ch in _BOLD_HEADING_TAIL):
            return stripped
        return None
    if text[-1] in _BOLD_HEADING_TAIL:
        return None
    return text


def _normalize_section_ordered_list(line: str, state: dict) -> str:
    """Restart top-level ordered lists cleanly when chained across category headings."""
    if not line.strip():
        return line
    heading_text = _section_heading_text(line)
    if heading_text is not None:
        if _PHASE_HEADING.search(heading_text):
            state['awaiting_section_ol'] = False
            state['section_ol_offset'] = 0
            state['top_ol_last'] = 0
        else:
            state['awaiting_section_ol'] = True
            state['section_ol_offset'] = 0
        return line
    top_ol = _TOP_ORDERED.match(line)
    if top_ol:
        num = int(top_ol.group('num'))
        if state['awaiting_section_ol']:
            state['section_ol_offset'] = (
                num - 1
                if state['top_ol_last'] >= 1 and num > state['top_ol_last']
                else 0
            )
            state['awaiting_section_ol'] = False
        elif state['section_ol_offset'] and num != state['top_ol_last'] + 1:
            state['section_ol_offset'] = 0
        state['top_ol_last'] = num
        if state['section_ol_offset']:
            reset_num = num - state['section_ol_offset']
            if reset_num >= 1:
                return f"{reset_num}{top_ol.group('delim')}{top_ol.group('gap')}{top_ol.group('rest')}"
        return line
    if _TOP_UNORDERED.match(line):
        state['awaiting_section_ol'] = False
    return line


def _maybe_dedent_child(line: str, state: dict) -> str:
    pending = state['pending_dedent']
    if pending is None or not line.strip():
        return line
    outer_cols, strip_cols = pending
    expanded = line.expandtabs(4)
    lead_cols = len(expanded) - len(expanded.lstrip(' '))
    if lead_cols <= outer_cols:
        state['pending_dedent'] = None
        state['dedent_active'] = False
        return line
    if not state['dedent_active']:
        if not (_LIST_ITEM.match(expanded) or expanded.lstrip(' ').startswith('>')):
            state['pending_dedent'] = None
            return line
        state['dedent_active'] = True
    cut = min(lead_cols - outer_cols, strip_cols)
    return expanded[cut:]


def _label_line(line: str, state: dict) -> str:
    marker = _STYLE_FENCE.match(line)
    if state['fence']:
        if _fence_closer(state['fence'][0], len(state['fence']), keep_newline=True).fullmatch(line):
            state['fence'] = None
        return line
    if marker:
        state['fence'] = marker.group(1)
        state['pending_dedent'] = None
        state['dedent_active'] = False
        return line
    line = _maybe_dedent_child(line, state)
    if line.startswith(('    ', '\t')) or line.lstrip().startswith('>'):
        return line
    # 剥离误写的 `1. ### 标题` / `- ### 标题` 混合前缀，还原为干净的 ATX 标题，
    # 不向标题里强加序号；同时保留缩进回收状态，防止下方子列表退化成代码块。
    list_heading = _LIST_HEADING.match(line)
    if list_heading:
        indent = list_heading.group('indent')
        indent_cols = len(indent.expandtabs(4))
        hashes = list_heading.group('hashes')
        body = list_heading.group('body')
        eol = list_heading.group('eol')
        strip_cols = list_heading.start('hashes') - list_heading.end('indent')
        clean = _HEADING_ICON.sub(r'\1', f'{hashes} {body}')[len(hashes) + 1:]
        line = f'{indent}{hashes} {clean}{eol}'
        state['pending_dedent'] = (indent_cols, strip_cols)
        state['dedent_active'] = False
    line = _status_words(line)
    # Require Markdown heading syntax; ordinary sentences are literal.
    if _HEADING_PREFIX.match(line):
        line = _HEADING_ICON.sub(r'\1', line)
    return _normalize_section_ordered_list(line, state)


def _label_lines(text: str, fence_or_state):
    """Rewrite one run of完整 lines; carries cross-line state."""
    if isinstance(fence_or_state, dict):
        state = fence_or_state
    else:
        state = _new_label_state()
        state['fence'] = fence_or_state
    result = [_label_line(line, state) for line in text.splitlines(keepends=True)]
    return ''.join(result), state if isinstance(fence_or_state, dict) else state['fence']


def plain_response_labels(source: str) -> str:
    """Use plain headings and status words; keep code and quotes literal.

    Scan the complete current source so split streaming chunks and restored
    history use the same formatting without modifying stored conversation data.
    """
    state = _new_label_state()
    return ''.join(_label_line(line, state) for line in source.splitlines(keepends=True))


class PlainLabelStream:
    """Freeze completed lines so a streaming frame only rewrites its live tail.

    流式期间每帧都会把累计正文交给 `plain_response_labels`，逐行正则写回全文
    会让总开销随长度平方级增长。已完成的行一旦落定就不再变化，这里只把最后一个
    未闭合的行当作活尾重算；围栏状态跟着冻结区一起推进。前缀被替换或缩短时整体
    重建，因此与无状态版本结果一致。
    """

    __slots__ = ('_done', '_output', '_joined', '_state', '_probe', '_dirty', 'revision')

    # 只用于检测前缀被原地改写（同长度不同内容）的低成本尾巴比对。
    _PROBE = 64

    def __init__(self):
        self._done = 0
        self._output: list[str] = []
        self._joined = ''
        self._state = _new_label_state()
        self._probe = ''
        self._dirty = False
        self.revision = 0

    def reset(self):
        self._done = 0
        self._output.clear()
        self._joined = ''
        self._state = _new_label_state()
        self._probe = ''
        self._dirty = False

    def render(self, source: str) -> str:
        # `splitlines()` 还认 Unicode 行分隔符；这类正文极罕见，直接全量重算。
        if '\u2028' in source or '\u2029' in source:
            if self._done:
                self.revision += 1
            self.reset()
            return plain_response_labels(source)
        cut = max(source.rfind('\n'), source.rfind('\r')) + 1
        if cut < self._done or not self._prefix_matches(source):
            if self._done:
                self.revision += 1
            self.reset()
        if cut > self._done:
            label, _ = _label_lines(source[self._done:cut], self._state)
            self._output.append(label)
            self._done = cut
            self._probe = source[max(0, cut - self._PROBE):cut]
            if len(self._output) >= 32:
                self._joined += ''.join(self._output)
                self._output.clear()
                self._dirty = False
            else:
                self._dirty = True
        tail_state = _copy_label_state(self._state)
        tail, _ = _label_lines(source[self._done:], tail_state)
        if not self._output and not tail:
            return self._joined
        pending = ''.join(self._output) if self._output else ''
        return self._joined + pending + tail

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
