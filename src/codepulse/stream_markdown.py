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
_ORDINAL_PREFIX = re.compile(
    r'^(?:\d+[.)、．][ \t]*|[一二三四五六七八九十百千万]+[、.．][ \t]*'
    r'|[（(](?:\d+|[一二三四五六七八九十]+)[)）][ \t]*'
    r'|第[一二三四五六七八九十\d]+[点条项步部分级节][ \t、：:]*)'
)
_ATX_HEADING = re.compile(
    r'^(?P<indent> {0,3})(?P<hashes>#{1,6})[ \t]+(?P<body>[^\r\n]*?)(?P<trail>[ \t]*)(?P<eol>\r?\n?)$'
)
_BOLD_LINE = re.compile(
    r'^(?P<indent> {0,3})(?P<wrap>\*\*|__)(?P<body>[^\r\n]+?)(?P=wrap)(?P<trail>[ \t]*)(?P<eol>\r?\n?)$'
)
_PRIORITY_TIER = re.compile(
    r'^(?:(?P<ord>\d+)[.)、．][ \t]*)?(?P<tier>极高|最高|高|中|低|次要|一般)优先级'
    r'(?:[（(][^）)\r\n]{1,16}[）)])?'
    r'(?:问题|事项|项|建议|任务|修复)?$'
)
_PRIORITY_RANK = {'极高': 0, '最高': 0, '高': 1, '中': 2, '低': 3, '次要': 3, '一般': 3}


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


def _unwrap_bold(text: str) -> tuple[str, str]:
    if len(text) > 4 and text[:2] in ('**', '__') and text.endswith(text[:2]) and text[:2] not in text[2:-2]:
        return text[:2], text[2:-2]
    return '', text


def _format_heading_with_seq(prefix: str, wrap: str, body: str, seq: int, tail: str) -> str:
    if wrap:
        return f'{prefix}{wrap}{seq}. {body}{wrap}{tail}'
    return f'{prefix}{seq}. {body}{tail}'


def _new_label_state(*, priority_numbered: bool = False) -> dict:
    return {
        'fence': None,
        'heading_list_seq': {},
        'pending_dedent': None,
        'dedent_active': False,
        'priority_numbered': priority_numbered,
        'priority_count': 0,
        'has_unnumbered_priority': False,
        'priority_seq': 1,
        'priority_rank': None,
    }


def _copy_label_state(state: dict) -> dict:
    return {
        'fence': state['fence'],
        'heading_list_seq': dict(state['heading_list_seq']),
        'pending_dedent': state['pending_dedent'],
        'dedent_active': state['dedent_active'],
        'priority_numbered': state['priority_numbered'],
        'priority_count': state['priority_count'],
        'has_unnumbered_priority': state['has_unnumbered_priority'],
        'priority_seq': state['priority_seq'],
        'priority_rank': state['priority_rank'],
    }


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


def _rewrite_priority_heading(line: str, state: dict) -> str:
    atx = _ATX_HEADING.match(line)
    if atx:
        prefix = f"{atx.group('indent')}{atx.group('hashes')} "
        wrap, core = _unwrap_bold(atx.group('body').strip())
        tail = atx.group('trail') + atx.group('eol')
    else:
        bold = _BOLD_LINE.match(line)
        if not bold:
            return line
        prefix = bold.group('indent')
        wrap = bold.group('wrap')
        core = bold.group('body').strip()
        tail = bold.group('trail') + bold.group('eol')
    match = _PRIORITY_TIER.match(core)
    if not match:
        return line
    state['priority_count'] += 1
    ord_str = match.group('ord')
    rank = _PRIORITY_RANK[match.group('tier')]
    if ord_str is not None:
        state['priority_seq'] = int(ord_str) + 1
        state['priority_rank'] = rank
        return line
    if _ORDINAL_PREFIX.match(core):
        return line
    state['has_unnumbered_priority'] = True
    if not state['priority_numbered']:
        return line
    prev_rank = state['priority_rank']
    if prev_rank is not None and (rank == prev_rank or (prev_rank >= 2 and rank <= 1)):
        state['priority_seq'] = 1
    seq = state['priority_seq']
    state['priority_seq'] = seq + 1
    state['priority_rank'] = rank
    return _format_heading_with_seq(prefix, wrap, core, seq, tail)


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
    list_heading = _LIST_HEADING.match(line)
    if list_heading:
        indent = list_heading.group('indent')
        indent_cols = len(indent.expandtabs(4))
        hashes = list_heading.group('hashes')
        body = list_heading.group('body')
        eol = list_heading.group('eol')
        strip_cols = list_heading.start('hashes') - list_heading.end('indent')
        clean = _HEADING_ICON.sub(r'\1', f'{hashes} {body}')[len(hashes) + 1:]
        wrap, inner = _unwrap_bold(clean.strip())
        num = list_heading.group('num')
        if num is not None:
            raw_num = int(num)
            seq_map = state['heading_list_seq']
            prev = seq_map.get(indent_cols)
            seq = (prev + 1) if (prev is not None and raw_num <= prev) else raw_num
            seq_map[indent_cols] = seq
            if _ORDINAL_PREFIX.match(inner):
                line = f'{indent}{hashes} {clean}{eol}'
            else:
                line = _format_heading_with_seq(f'{indent}{hashes} ', wrap, inner, seq, eol)
        else:
            line = f'{indent}{hashes} {clean}{eol}'
        state['pending_dedent'] = (indent_cols, strip_cols)
        state['dedent_active'] = False
    line = _status_words(line)
    # Require Markdown heading syntax; ordinary sentences are literal.
    if _HEADING_PREFIX.match(line):
        line = _HEADING_ICON.sub(r'\1', line)
    if (line.strip() and not _LIST_ITEM.match(line)
            and not _ATX_HEADING.match(line) and not _BOLD_LINE.match(line)):
        lead = len(line) - len(line.lstrip(' '))
        for key in [k for k in state['heading_list_seq'] if k >= lead]:
            del state['heading_list_seq'][key]
    return _rewrite_priority_heading(line, state)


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
    output = ''.join(_label_line(line, state) for line in source.splitlines(keepends=True))
    if state['priority_count'] >= 2 and state['has_unnumbered_priority']:
        state = _new_label_state(priority_numbered=True)
        return ''.join(_label_line(line, state) for line in source.splitlines(keepends=True))
    return output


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

    def reset(self, *, priority_numbered: bool = False):
        self._done = 0
        self._output.clear()
        self._joined = ''
        self._state = _new_label_state(priority_numbered=priority_numbered)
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
            self._dirty = True
        tail_state = _copy_label_state(self._state)
        tail, _ = _label_lines(source[self._done:], tail_state)
        if (not self._state['priority_numbered']
                and tail_state['priority_count'] >= 2
                and tail_state['has_unnumbered_priority']):
            if self._done:
                self.revision += 1
            self.reset(priority_numbered=True)
            if cut > 0:
                label, _ = _label_lines(source[:cut], self._state)
                self._output.append(label)
                self._done = cut
                self._probe = source[max(0, cut - self._PROBE):cut]
                self._dirty = True
            tail_state = _copy_label_state(self._state)
            tail, _ = _label_lines(source[self._done:], tail_state)
        if self._dirty:
            self._joined = ''.join(self._output)
            self._dirty = False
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
