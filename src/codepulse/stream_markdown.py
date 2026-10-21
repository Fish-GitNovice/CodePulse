"""Conservative Markdown boundaries; unfinished tails are never parsed."""
from __future__ import annotations

import codecs
import re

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


def _status_words(text):
    def replace(match):
        tail = match.string[match.end():].lstrip()
        content = re.sub(r'^(?:\*\*|__)[ \t]*', '', tail).split('|', 1)[0].strip()
        mark = match.group('mark')
        # A square root followed by an operand is mathematical notation.
        if mark == '√' and re.match(r'[\dA-Za-z(.]', content):
            return match.group(0)
        positive = mark in '√✓✔✅☑'
        redundant = (r'^(?:支持|有|是|已|成功|完成|启用|开启|可用|通过)'
                     if positive else r'^(?:无|没有|不|未|失败|禁用|关闭|暂不)')
        if re.match(redundant, content):
            return match.group('prefix')
        word = '支持' if positive else '不支持'
        return match.group('prefix') + word + ('' if not content else '：')

    # Code spans (including an unfinished live span) remain literal.
    parts, start = [], 0
    while start < len(text):
        opening = re.search(r'`+', text[start:])
        if opening is None:
            parts.append(_STATUS_LABEL.sub(replace, text[start:]))
            break
        begin = start + opening.start()
        parts.append(_STATUS_LABEL.sub(replace, text[start:begin]))
        marker = opening.group()
        closing = re.search(r'(?<!`)' + re.escape(marker) + r'(?!`)', text[begin + len(marker):])
        finish = len(text) if closing is None else begin + len(marker) + closing.end()
        parts.append(text[begin:finish])
        start = finish
    return ''.join(parts)


def plain_response_labels(source: str) -> str:
    """Use plain headings and status words; keep code and quotes literal.

    Scan the complete current source so split streaming chunks and restored
    history use the same formatting without modifying stored conversation data.
    """
    result, fence = [], None
    for line in source.splitlines(keepends=True):
        marker = _STYLE_FENCE.match(line)
        if fence:
            if re.fullmatch(r' {0,3}' + re.escape(fence[0])
                            + r'{' + str(len(fence)) + r',}[ \t]*(?:\r?\n)?', line):
                fence = None
        elif marker:
            fence = marker.group(1)
        elif not line.startswith(('    ', '\t')) and not line.lstrip().startswith('>'):
            line = _status_words(line)
            # Require Markdown heading syntax; ordinary sentences are literal.
            if re.match(r'^ {0,3}(?:#{1,6}[ \t]+|\*\*|__)', line):
                line = _HEADING_ICON.sub(r'\1', line)
        result.append(line)
    return ''.join(result)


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
        elif re.fullmatch(r' {0,3}'+re.escape(marker[0])+r'{'+str(len(marker))+r',}[ \t]*', line):
            blocks.append((language, body))
            body, marker, language = None, None, ''
        else:
            body.append(line)
    if include_open and body is not None:
        blocks.append((language, body))
    return blocks


def fence_regions(source: str, *, include_open=False):
    return [lines for _language, lines in fence_blocks(source, include_open=include_open)]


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
    closer = re.compile(r'^ {0,3}'+re.escape(marker[0])+r'{'+str(len(marker))+r',}[ \t]*$')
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
            if re.fullmatch(r' {0,3}'+re.escape(opened[0])+r'{'+str(len(opened))+r',}[ \t]*', raw):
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
            item = bool(re.match(r'^\s*(?:[-+*]|\d+[.)])\s', raw))
            if list_group and blank_after_list and not item and not raw.startswith((' ', '\t')):
                cut = offset
                list_group = False
            list_group = list_group or item or '|' in raw
            blank_after_list = False
        offset += len(line)
    return cut
