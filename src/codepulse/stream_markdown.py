"""Conservative Markdown boundaries; unfinished tails are never parsed."""
from __future__ import annotations

import codecs
import re
import unicodedata
from functools import lru_cache

FENCE_START = re.compile(r'^ {0,3}(?:`{3,}|~{3,})', re.MULTILINE)
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})([^\r\n]*)$')
_NESTED_FENCE = re.compile(r'^(?P<bq>(?:[ \t]*>)*)[ \t]*(?P<marker>`{3,}|~{3,})(?P<info>[^\r\n]*)$')
_LINK_REF_DEF = re.compile(
    r'^ {0,3}\[([^\]\r\n]+)\]:[ \t]*<?([^\s>]+)>?'
    r'(?:[ \t]+(?:"[^"\r\n]*"|\'[^\'\r\n]*\'|\([^)\r\n]*\)))?[ \t]*$'
)
_TABLE_BR_RE = re.compile(r'<br\s*/?>', re.IGNORECASE)
_MD_SPACE_SENTINELS = ('\u205f', '\u200a', '\u2009', '\u2008', '\u2006', '\u2005', '\u2004')
_TABLE_BR_SENTINELS = ('\ue001', '\ue002', '\ue003', '\ue004')
_URL_SKIP_RE = re.compile(
    r'(?:https?|file)://[^\s<>"\'`()\[\]*~\u3000-\u303f\u3400-\u9fff\uff00-\uffef]+'
)
_DELIM_RE = re.compile(r'\*{1,3}|~~|__')
_TABLE_SEP_RE = re.compile(r'^[ \t]*\|?[ \t]*:?-{1,}:?(?:[ \t]*\|[ \t]*:?-{1,}:?)*[ \t]*\|?[ \t]*$')
_MD_LINK_DEST_RE = re.compile(r'\](\((?:[^()\\]|\\.|(?:\([^()]*\)))*\))')
_TABLE_PASS_HEADER = re.compile(
    r'(?:测试|验证|检查|校验|构建|编译|通过|结果|结论|用例|单测|test|check|pass|build|result|ci)',
    re.IGNORECASE,
)
_TABLE_TASK_HEADER = re.compile(
    r'(?:任务|进度|完成|待办|步骤|task|progress|done|todo)',
    re.IGNORECASE,
)
_TABLE_HEALTH_HEADER = re.compile(
    r'(?:状态|健康|运行|status|health)',
    re.IGNORECASE,
)
_REDUNDANT_POSITIVE_ANY = re.compile(r'(?:通过|完成|成功|正常|就绪|已修复|生效)$')
_REDUNDANT_NEGATIVE_ANY = re.compile(r'(?:失败|错误|报错|异常|缺失|未通过|未完成|超时)$')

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
# Single-char leading prefixes of multi-char redundant words above; defer on
# unclosed streaming lines/cells to avoid flashing `支持：成` -> `成功`.
_REDUNDANT_POS_PREFIX = frozenset(('支', '成', '完', '启', '开', '可', '通'))
_REDUNDANT_NEG_PREFIX = frozenset(('没', '失', '禁', '关', '暂'))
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


def _strip_fence_indent(line: str, indent: int) -> str:
    """CommonMark 4.5: strip up to ``indent`` (0..3) leading spaces from fenced code lines."""
    if indent <= 0:
        return line
    cut = 0
    while cut < indent and cut < len(line) and line[cut] == ' ':
        cut += 1
    return line[cut:]


def _match_fence_opener(line: str) -> tuple[str, str] | None:
    """CommonMark fenced code opener: 0-3 leading spaces, ``` or ~~~, no ` in backtick info."""
    match = FENCE.fullmatch(line)
    if not match:
        return None
    marker, info = match.group(1), match.group(2)
    if marker[0] == '`' and '`' in info:
        return None
    return marker, info.strip()


def _match_fence_opener_indent(line: str) -> tuple[str, str, int] | None:
    opened = _match_fence_opener(line)
    if opened is None:
        return None
    indent = len(line) - len(line.lstrip(' '))
    return opened[0], opened[1], indent


def _match_nested_fence_opener(line: str) -> tuple[int, str, str] | None:
    """Fence opener at any indentation or blockquote depth (for hard-break protection)."""
    match = _NESTED_FENCE.fullmatch(line)
    if not match:
        return None
    marker, info = match.group('marker'), match.group('info')
    if marker[0] == '`' and '`' in info:
        return None
    return match.group('bq').count('>'), marker, info.strip()


def _is_nested_fence_closer(line: str, quote_depth: int, marker: str) -> bool:
    if marker not in line:
        return False
    stripped = line
    for _ in range(quote_depth):
        m = re.match(r'^[ \t]*>', stripped)
        if not m:
            return False
        stripped = stripped[m.end():]
    stripped = stripped.lstrip(' \t')
    if not stripped.startswith(marker[0] * len(marker)):
        return False
    return not stripped.lstrip(marker[0]).strip()


def _is_cjk_char(ch: str) -> bool:
    if not ch:
        return False
    code = ord(ch)
    return (
        0x3040 <= code <= 0x30FF
        or 0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
    )


def _is_md_punct(ch: str) -> bool:
    return bool(ch) and unicodedata.category(ch)[0] in ('P', 'S')


def _pick_sentinel(source: str, candidates: tuple[str, ...]) -> str | None:
    for ch in candidates:
        if ch not in source:
            return ch
    return None


def _code_span_ranges(text: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    pos = 0
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch == '\\' and pos + 1 < n:
            pos += 2
            continue
        if ch == '`':
            end = pos
            while end < n and text[end] == '`':
                end += 1
            marker = text[pos:end]
            closing = _code_span_closer(marker).search(text, end)
            if closing is not None:
                ranges.append((pos, closing.end()))
                pos = closing.end()
                continue
            pos = end
            continue
        pos += 1
    return ranges


def _prepare_cjk_paragraph(chunk: str, sentinel: str) -> str:
    if not any(ch in chunk for ch in ('*', '~', '_')):
        return chunk
    n = len(chunk)
    skip_ranges = _code_span_ranges(chunk)
    for m in _MD_LINK_DEST_RE.finditer(chunk):
        skip_ranges.append((m.start(1), m.end(1)))
    for m in _URL_SKIP_RE.finditer(chunk):
        skip_ranges.append((m.start(), m.end()))
    skip_ranges.sort()
    merged_skips: list[tuple[int, int]] = []
    for s, e in skip_ranges:
        if merged_skips and s <= merged_skips[-1][1]:
            if e > merged_skips[-1][1]:
                merged_skips[-1] = (merged_skips[-1][0], e)
        else:
            merged_skips.append((s, e))

    # Collect candidate delimiter runs outside code spans, URLs and escapes.
    tokens: list[tuple[str, int, int]] = []
    pos = 0
    skip_idx = 0
    skip_len = len(merged_skips)
    while pos < n:
        if skip_idx < skip_len and pos >= merged_skips[skip_idx][0]:
            pos = max(pos, merged_skips[skip_idx][1])
            skip_idx += 1
            continue
        ch = chunk[pos]
        if ch == '\\' and pos + 1 < n:
            pos += 2
            continue
        if ch in ('*', '~', '_'):
            end = pos
            while end < n and chunk[end] == ch:
                end += 1
            run = chunk[pos:end]
            if (ch == '*' and 1 <= len(run) <= 3) or (ch in ('~', '_') and len(run) == 2):
                tokens.append((run, pos, end))
            pos = end
            continue
        pos += 1

    if len(tokens) < 2:
        return chunk

    edits: dict[tuple[int, int], str] = {}
    stack: list[tuple[str, int, int]] = []
    for run, s, e in tokens:
        before = chunk[s - 1] if s > 0 else ''
        after = chunk[e] if e < n else ''
        matched_idx = None
        split_len = 0
        if run == '__':
            right_blocked = (
                bool(after) and not after.isspace()
                and not _is_md_punct(after) and not _is_cjk_char(after)
            )
            if before and not before.isspace() and not right_blocked:
                for idx in range(len(stack) - 1, -1, -1):
                    if stack[idx][0] == '__':
                        matched_idx = idx
                        break
        elif before and not before.isspace():
            for idx in range(len(stack) - 1, -1, -1):
                cand = stack[idx][0]
                if cand == run:
                    matched_idx = idx
                    break
                if (
                    run[0] == '*'
                    and cand == '***'
                    and len(run) < 3
                    and (not after or after.isspace() or _is_md_punct(before) or not _is_md_punct(after))
                ):
                    matched_idx = idx
                    split_len = 3 - len(run)
                    break
        if matched_idx is not None:
            cand, os, oe = stack[matched_idx]
            inner_start = oe
            inner = chunk[inner_start:s]
            if inner and not inner[0].isspace() and not inner[-1].isspace():
                if split_len:
                    # Keep the outer portion of a split `***` run on the stack (e.g. `***"a"*b**`).
                    stack[matched_idx] = (cand[:split_len], os, os + split_len)
                    del stack[matched_idx + 1:]
                    open_pos = os + split_len
                else:
                    del stack[matched_idx:]
                    open_pos = os
                before_open = chunk[os - 1] if os > 0 else ''
                after_open = chunk[oe] if oe < n else ''
                before_close = chunk[s - 1] if s > 0 else ''
                after_close = chunk[e] if e < n else ''
                has_cjk = (
                    _is_cjk_char(before_open)
                    or _is_cjk_char(after_close)
                    or any(_is_cjk_char(c) for c in inner)
                )
                need_left = False
                need_right = False
                if run[0] == '*':
                    if (
                        _is_md_punct(after_open)
                        and before_open
                        and not before_open.isspace()
                        and not _is_md_punct(before_open)
                        and (_is_cjk_char(before_open) or (len(run) >= 2 and has_cjk))
                    ):
                        need_left = True
                    if (
                        _is_md_punct(before_close)
                        and after_close
                        and not after_close.isspace()
                        and not _is_md_punct(after_close)
                        and (_is_cjk_char(after_close) or (len(run) >= 2 and has_cjk))
                    ):
                        need_right = True
                elif run == '~~':
                    if has_cjk:
                        if before_open and not before_open.isspace() and not _is_md_punct(before_open):
                            need_left = True
                        if after_close and not after_close.isspace() and not _is_md_punct(after_close):
                            need_right = True
                elif run == '__':
                    # Qt 6's MarkdownDialectGitHub enables MD_FLAG_UNDERLINE, rendering `__text__`
                    # as underline instead of GFM/CommonMark/Rich strong emphasis. Normalize valid
                    # paired `__...__` (excluding ASCII intraword dunders) to `**...**`.
                    edits[(os, oe)] = '**'
                    edits[(s, e)] = '**'
                    if _is_cjk_char(before_open) or _is_cjk_char(after_close):
                        if before_open and not before_open.isspace() and not _is_md_punct(before_open):
                            need_left = True
                        if after_close and not after_close.isspace() and not _is_md_punct(after_close):
                            need_right = True
                if need_left:
                    lpos = os if split_len else open_pos
                    edits[(lpos, lpos)] = sentinel
                if need_right:
                    edits[(e, e)] = sentinel
                continue
        if after and not after.isspace():
            if run == '__':
                left_blocked = (
                    bool(before) and not before.isspace()
                    and not _is_md_punct(before) and not _is_cjk_char(before)
                )
                if left_blocked:
                    continue
            stack.append((run, s, e))

    if not edits:
        return chunk
    out: list[str] = []
    last = 0
    for (start, end) in sorted(edits):
        out.append(chunk[last:start])
        out.append(edits[(start, end)])
        last = end
    out.append(chunk[last:])
    return ''.join(out)


def prepare_cjk_markdown(source: str) -> tuple[str, str | None]:
    """Insert a removable Unicode Zs sentinel where CommonMark CJK punctuation blocks emphasis.

    CommonMark's flanking delimiter rules reject ``因为**"发布"...**``, ``**内容（注）**后面``,
    ``调用**`fn()`**方法``, ``这是~~旧值~~后面`` and ``中文__强调__中文``. Inserting an unused
    Unicode whitespace sentinel lets MD4C / markdown-it parse the formatting cleanly, and callers
    strip the sentinel right after parsing so rendered text and copy output stay exact.
    """
    if not source or not any(ch in source for ch in ('*', '~', '_')):
        return source, None
    sentinel = _pick_sentinel(source, _MD_SPACE_SENTINELS)
    if sentinel is None:
        return source, None

    lines = source.splitlines(keepends=True)
    out: list[str] = []
    para_buf: list[str] = []
    fence: tuple[int, str] | None = None

    def flush_para():
        if para_buf:
            out.append(_prepare_cjk_paragraph(''.join(para_buf), sentinel))
            para_buf.clear()

    for line in lines:
        raw = line.rstrip('\r\n')
        if fence is not None:
            if fence[0] > 0 and _blockquote_depth(raw) < fence[0]:
                fence = None
            else:
                out.append(line)
                if _is_nested_fence_closer(raw, fence[0], fence[1]):
                    fence = None
                continue
        opened = _match_nested_fence_opener(raw)
        if opened is not None:
            flush_para()
            fence = (opened[0], opened[1])
            out.append(line)
            continue
        if not raw.strip():
            flush_para()
            out.append(line)
            continue
        para_buf.append(line)
    flush_para()
    result = ''.join(out)
    if result == source:
        return source, None
    return result, sentinel if sentinel in result else None


def ensure_table_blank_line(source: str) -> str:
    """Insert a blank line before a GFM table that immediately follows prose.

    MD4C / CommonMark tables cannot interrupt a preceding paragraph without a
    blank line, causing ``说明如下：\\n| A | B |\\n| --- | --- |`` to collapse
    into raw pipe text.
    """
    if not source or '|' not in source or '-' not in source:
        return source
    lines = source.splitlines(keepends=True)
    n = len(lines)
    if n < 3:
        return source
    out: list[str] = []
    fence: tuple[int, str] | None = None
    in_table = False
    for index, line in enumerate(lines):
        raw = line.rstrip('\r\n')
        if fence is not None:
            if fence[0] > 0 and _blockquote_depth(raw) < fence[0]:
                fence = None
            else:
                out.append(line)
                if _is_nested_fence_closer(raw, fence[0], fence[1]):
                    fence = None
                continue
        opened = _match_nested_fence_opener(raw)
        if opened is not None:
            fence = (opened[0], opened[1])
            in_table = False
            out.append(line)
            continue
        if not raw.strip():
            in_table = False
            out.append(line)
            continue
        if in_table:
            if '|' not in raw:
                in_table = False
            out.append(line)
            continue
        if (
            index + 1 < n
            and '|' in raw
            and '|' in lines[index + 1]
            and _TABLE_SEP_RE.match(lines[index + 1].rstrip('\r\n'))
        ):
            in_table = True
            out.append(line)
            continue
        if (
            index + 2 < n
            and not raw.lstrip().startswith('>')
            and '|' in lines[index + 1]
            and '|' in lines[index + 2]
            and not lines[index + 1].lstrip().startswith('>')
            and _TABLE_SEP_RE.match(lines[index + 2].rstrip('\r\n'))
        ):
            eol = line[len(raw):] or '\n'
            out.append(raw.rstrip() + eol)
            out.append('\n')
            in_table = True
            continue
        out.append(line)
    return ''.join(out)


def prepare_table_line_breaks(source: str) -> tuple[str, str | None]:
    """Replace ``<br>`` inside Markdown table rows (outside code) with a removable sentinel."""
    if not source or '<br' not in source.lower() or '|' not in source:
        return source, None
    sentinel = _pick_sentinel(source, _TABLE_BR_SENTINELS)
    if sentinel is None:
        return source, None

    lines = source.splitlines(keepends=True)
    out: list[str] = []
    fence: tuple[int, str] | None = None
    replaced = False

    for line in lines:
        raw = line.rstrip('\r\n')
        if fence is not None:
            if fence[0] > 0 and _blockquote_depth(raw) < fence[0]:
                fence = None
            else:
                out.append(line)
                if _is_nested_fence_closer(raw, fence[0], fence[1]):
                    fence = None
                continue
        opened = _match_nested_fence_opener(raw)
        if opened is not None:
            fence = (opened[0], opened[1])
            out.append(line)
            continue
        if '|' in raw and '<br' in raw.lower():
            spans = _code_span_ranges(line)
            parts: list[str] = []
            last = 0
            for s, e in spans:
                seg = line[last:s]
                new_seg = _TABLE_BR_RE.sub(sentinel, seg)
                if new_seg != seg:
                    replaced = True
                parts.append(new_seg)
                parts.append(line[s:e])
                last = e
            tail = line[last:]
            new_tail = _TABLE_BR_RE.sub(sentinel, tail)
            if new_tail != tail:
                replaced = True
            parts.append(new_tail)
            out.append(''.join(parts))
        else:
            out.append(line)

    return (''.join(out), sentinel) if replaced else (source, None)


def has_link_reference_definition(source: str) -> bool:
    """Return True when *source* has a Markdown link reference definition outside fences."""
    if ']:' not in source:
        return False
    fence: tuple[int, str] | None = None
    for line in source.splitlines():
        if fence is not None:
            if fence[0] > 0 and _blockquote_depth(line) < fence[0]:
                fence = None
            else:
                if _is_nested_fence_closer(line, fence[0], fence[1]):
                    fence = None
                continue
        opened = _match_nested_fence_opener(line)
        if opened is not None:
            fence = (opened[0], opened[1])
            continue
        if _LINK_REF_DEF.match(line):
            return True
    return False


def _blockquote_depth(raw: str) -> int:
    depth = 0
    probe = raw
    while True:
        m_q = re.match(r'^ {0,3}> ?', probe)
        if not m_q:
            return depth
        depth += 1
        probe = probe[m_q.end():]


def _table_column_words(header_cell: str) -> tuple[str, str]:
    text = header_cell.strip()
    if _TABLE_PASS_HEADER.search(text):
        return '通过', '失败'
    if _TABLE_TASK_HEADER.search(text):
        return '已完成', '未完成'
    if _TABLE_HEALTH_HEADER.search(text):
        return '正常', '异常'
    return '支持', '不支持'


def _mask_code_spans(text: str) -> str:
    spans = _code_span_ranges(text)
    if not spans:
        return text
    out: list[str] = []
    last = 0
    for s, e in spans:
        out.append(text[last:s])
        out.append(' ' * (e - s))
        last = e
    out.append(text[last:])
    return ''.join(out)


def _split_table_cells(line: str) -> list[str]:
    body = line.strip()
    if body.startswith('|'):
        body = body[1:]
    if body.endswith('|'):
        body = body[:-1]
    masked = _mask_code_spans(body)
    cells: list[str] = []
    start = 0
    for m in re.finditer(r'(?<!\\)\|', masked):
        cells.append(body[start:m.start()].strip())
        start = m.end()
    cells.append(body[start:].strip())
    return cells


def _status_words(text, table_headers: tuple[str, ...] | None = None, *, line_closed: bool = True):
    # A status marker must start the line (including its optional list or
    # heading prefix) or a table cell. Avoid scanning the whole paragraph
    # twice for code spans and possible replacements on ordinary prose.
    if '|' not in text and not _STATUS_LABEL.match(text):
        return text

    def _column_for_pos(pos: int) -> int:
        prefix_text = _mask_code_spans(text[:pos])
        pipes = len(re.findall(r'(?<!\\)\|', prefix_text))
        return max(0, pipes - 1) if text.lstrip().startswith('|') else pipes

    # 预先计算所有行内代码区间（含未闭合尾部反引号），整行扫描以保证列号、^ 锚点与后续上下文不错位。
    code_ranges: list[tuple[int, int]] = []
    pos = 0
    while pos < len(text):
        opening = _TICKS.search(text, pos)
        if opening is None:
            break
        begin = opening.start()
        marker = opening.group()
        closing = _code_span_closer(marker).search(text, begin + len(marker))
        finish = len(text) if closing is None else closing.end()
        code_ranges.append((begin, finish))
        pos = finish

    def _in_code(offset: int) -> bool:
        for begin, finish in code_ranges:
            if offset < begin:
                return False
            if begin <= offset < finish:
                return True
        return False

    def replace(match):
        if _in_code(match.start('mark')):
            return match.group(0)
        tail = match.string[match.end():].lstrip()
        content = _BOLD_PREFIX.sub('', tail).split('|', 1)[0].strip()
        mark = match.group('mark')
        # A square root followed by an operand is mathematical notation.
        if mark == '√' and _SQRT_OPERAND.match(content):
            return match.group(0)
        positive = mark in '√✓✔✅☑'
        redundant = _REDUNDANT_POSITIVE if positive else _REDUNDANT_NEGATIVE
        redundant_tail = _REDUNDANT_POSITIVE_ANY if positive else _REDUNDANT_NEGATIVE_ANY
        if redundant.match(content) or (content and redundant_tail.search(content)):
            return match.group('prefix')
        if not line_closed:
            in_table_cell = match.group('prefix').lstrip().startswith('|')
            cell_closed = in_table_cell and '|' in _mask_code_spans(tail)
            if not cell_closed:
                if not content:
                    return match.group(0) if mark == '√' else match.group('prefix')
                if content in (_REDUNDANT_POS_PREFIX if positive else _REDUNDANT_NEG_PREFIX):
                    return match.group('prefix')
        pos_word, neg_word = '支持', '不支持'
        if table_headers and match.group('prefix').lstrip().startswith('|'):
            col = _column_for_pos(match.start('mark'))
            if 0 <= col < len(table_headers):
                pos_word, neg_word = _table_column_words(table_headers[col])
        word = pos_word if positive else neg_word
        if not content:
            # Preserve spacing before the closing pipe in `| ✅ |` -> `| 通过 |`.
            trailing_space = ' ' if match.group(0).endswith((' ', '\t')) and tail.startswith('|') else ''
            return match.group('prefix') + word + trailing_space
        return match.group('prefix') + word + '：'

    return _STATUS_LABEL.sub(replace, text)


def _new_label_state() -> dict:
    return {
        'fence': None,
        'pending_dedent': None,
        'dedent_active': False,
        'top_ol_last': 0,
        'section_ol_offset': 0,
        'awaiting_section_ol': False,
        'table_headers': None,
        'table_pending': None,
    }


def _copy_label_state(state: dict) -> dict:
    return {
        'fence': state['fence'],
        'pending_dedent': state['pending_dedent'],
        'dedent_active': state['dedent_active'],
        'top_ol_last': state['top_ol_last'],
        'section_ol_offset': state['section_ol_offset'],
        'awaiting_section_ol': state['awaiting_section_ol'],
        'table_headers': state['table_headers'],
        'table_pending': state['table_pending'],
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
    if state['fence']:
        if _fence_closer(state['fence'][0], len(state['fence']), keep_newline=True).fullmatch(line):
            state['fence'] = None
        return line
    opened = _match_fence_opener(line.rstrip('\r\n'))
    if opened is not None:
        state['fence'] = opened[0]
        state['pending_dedent'] = None
        state['dedent_active'] = False
        return line
    line = _maybe_dedent_child(line, state)
    if line.startswith(('    ', '\t')) or line.lstrip().startswith('>'):
        state['table_headers'] = None
        state['table_pending'] = None
        return line
    raw_line = line.rstrip('\r\n')
    if not raw_line.strip():
        state['table_headers'] = None
        state['table_pending'] = None
    elif '|' in raw_line:
        if state['table_pending'] is not None and _TABLE_SEP_RE.match(raw_line):
            state['table_headers'] = state['table_pending']
            state['table_pending'] = None
        elif state['table_headers'] is None:
            state['table_pending'] = tuple(_split_table_cells(raw_line))
    else:
        state['table_headers'] = None
        state['table_pending'] = None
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
    line = _status_words(line, state['table_headers'], line_closed=line.endswith(('\n', '\r')))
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
        # 若流式分片刚好停在 CRLF 的 \r 处，不提前冻结该孤立 \r，避免下一帧的 \n 被误判成空行。
        scan = source[:-1] if source.endswith('\r') else source
        cut = max(scan.rfind('\n'), scan.rfind('\r')) + 1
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
    """Split at the final unmatched line-start fence; inline ``` / ~~~ is inert."""
    opened = None
    open_offset = len(source)
    offset = 0
    for line in source.splitlines(keepends=True):
        raw = line.rstrip('\r\n')
        if opened is not None:
            if _fence_closer(opened[0], len(opened)).fullmatch(raw):
                opened = None
        else:
            match = _match_fence_opener(raw)
            if match is not None:
                opened = match[0]
                open_offset = offset
        offset += len(line)
    cut = open_offset if opened is not None else len(source)
    return source[:cut], source[cut:]


def fence_blocks(source: str, *, include_open=False):
    """Fenced code blocks as (language, lines), in source order.

    语言标签和内容行必须来自同一次扫描：早前语言是另用一条正则取
    "每个开围栏行"，一旦有围栏被跳过（比如单行围栏不配卡片），下标就错位了。
    """
    blocks, body, marker, language, indent = [], None, None, '', 0
    for line in source.splitlines():
        if body is None:
            opened = _match_fence_opener_indent(line)
            if opened is not None:
                marker, language, indent = opened
                body = []
        elif _fence_closer(marker[0], len(marker)).fullmatch(line):
            blocks.append((language, body))
            body, marker, language, indent = None, None, '', 0
        else:
            body.append(_strip_fence_indent(line, indent))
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
    opened = _match_fence_opener_indent(first.rstrip('\r'))
    if opened is None:
        return None
    marker, language, indent = opened
    closer = _fence_closer(marker[0], len(marker))
    lines = rest.splitlines(keepends=True) if sep else []
    body = []
    for line in lines:
        if closer.fullmatch(line.rstrip('\r\n')):
            joined = ''.join(body)
            joined = joined[:-2] if joined.endswith('\r\n') else joined.removesuffix('\n')
            return language, joined, True
        body.append(_strip_fence_indent(line, indent))
    joined = ''.join(body)
    joined = joined[:-2] if joined.endswith('\r\n') else joined.removesuffix('\n')
    return language, joined, False


def stream_tail(source: str, previous: str = "", code: tuple[str, str, bool] | None = None
                ) -> tuple[int, tuple[str, str, bool] | None]:
    """Reuse an open top-level fence, falling back on edits or possible closers.

    Only the unfinished line can combine with the new suffix to form a closing
    delimiter. Indented fences require per-line dedenting by the full parser.
    """
    if code is not None and not code[2] and previous.startswith(("```", "~~~")) and source.startswith(previous):
        first = previous.find("\n")
        if first >= 0:
            start = previous.rfind("\n") + 1
            marker = previous[0] * 3
            if marker not in source[start:]:
                body = source[first + 1:]
                body = body[:-2] if body.endswith("\r\n") else body.removesuffix("\n")
                return 0, (code[0], body, False)
    cut = stable_cut(source)
    return cut, fence_tail(source[cut:])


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
        if opened is not None:
            if opened[0] > 0:
                depth = 0
                probe = raw
                while True:
                    m_q = re.match(r'^ {0,3}> ?', probe)
                    if not m_q:
                        break
                    depth += 1
                    probe = probe[m_q.end():]
                if depth < opened[0] and (not raw.strip() or complete):
                    # 引用块遇到更浅层/空行自动结束，随之关闭内部未显式闭合的围栏。
                    opened = None
                else:
                    if _is_nested_fence_closer(raw, opened[0], opened[1]):
                        if complete:
                            opened = None
                    offset += len(line)
                    continue
            else:
                if _is_nested_fence_closer(raw, opened[0], opened[1]):
                    if complete:
                        if not list_group:
                            cut = offset + len(line)
                        opened = None
                offset += len(line)
                continue
        fence_open = _match_fence_opener(raw)
        nested_open = None if fence_open is not None else _match_nested_fence_opener(raw)
        if fence_open is not None and complete:
            if list_group and raw.startswith((' ', '\t')):
                # 列表项内的缩进代码块属于当前列表，不提前切断列表分组。
                opened = (0, fence_open[0])
                blank_after_list = False
            else:
                cut = offset
                opened = (0, fence_open[0])
                list_group = blank_after_list = False
        elif nested_open is not None and complete:
            opened = (nested_open[0], nested_open[1])
            blank_after_list = False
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
