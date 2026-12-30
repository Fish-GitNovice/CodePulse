"""Qt port of the canonical adapter -> reducer -> frame renderer pipeline."""
from __future__ import annotations

import json
import base64
import re
import time
from dataclasses import replace
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QFont, QTextBlockFormat, QTextCharFormat, QTextCursor
from PySide6.QtGui import QTextDocument, QTextFormat

from codepulse.stream_contract import initialState, reduce
from codepulse.stream_markdown import (
    UTF8Stream, _MD_SPACE_SENTINELS, _pick_sentinel, _is_nested_fence_closer, _match_fence_opener,
    _match_nested_fence_opener, ensure_table_blank_line,
    fence_tail, stream_tail, has_link_reference_definition, prepare_cjk_markdown, prepare_table_line_breaks,
)
from codepulse.stream.adapt import adapt
from codepulse.desktop.chat.frame_batcher import FrameBatcher
from codepulse.desktop.workspace.desktop_tables import TABLE_CELL_BLOCK
from codepulse.render.typewriter import advance
from codepulse.desktop.theme.desktop_typography import BODY_SIZE, chat_line_height, list_indent_width
from codepulse.desktop.desktop_tools import quiet_tool_activity, tool_display, tool_summary
from codepulse.toolnames import canonical_tool_name


def is_non_sealing_tool(name: str, arguments: dict | None = None) -> bool:
    """`ask_user` and hidden quiet tools must not seal user-facing prose into the activity timeline."""
    canonical = canonical_tool_name(name or '')
    if canonical == 'ask_user':
        return True
    return quiet_tool_activity(canonical, arguments if isinstance(arguments, dict) else {}, 'requested')


def set_prepared_markdown(document: QTextDocument, source: str, features=None) -> None:
    """Import Markdown with CJK delimiter compatibility and ``<br>`` table line breaks."""
    if features is None:
        features = (
            QTextDocument.MarkdownFeature.MarkdownDialectGitHub
            | QTextDocument.MarkdownFeature.MarkdownNoHTML
        )
    prepared = ensure_table_blank_line(source)
    prepared, space_sentinel = prepare_cjk_markdown(prepared)
    prepared, br_sentinel = prepare_table_line_breaks(prepared)
    # MD4C needs a space delimiter after closing emphasis next to punctuation.
    # Restore the visual break inside its list item after Markdown import.
    line_sentinel = _pick_sentinel(prepared, _MD_SPACE_SENTINELS) if '\u2028' in prepared else None
    if line_sentinel:
        prepared = prepared.replace('\u2028', line_sentinel)
    document.setMarkdown(prepared, features)
    if space_sentinel is None and br_sentinel is None and line_sentinel is None:
        return
    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    try:
        if space_sentinel is not None:
            found = document.find(space_sentinel)
            while not found.isNull():
                pos = found.selectionStart()
                found.removeSelectedText()
                found = document.find(space_sentinel, pos)
        for marker in (br_sentinel, line_sentinel):
            if marker is None:
                continue
            found = document.find(marker)
            while not found.isNull():
                pos = found.selectionStart()
                found.insertText('\u2028')
                found = document.find(marker, pos + 1)
    finally:
        cursor.endEditBlock()


class StreamAdapter:
    """Translate existing semantic events, without changing model/tool calls."""

    def __init__(self, turnId=None):
        self.turnId = turnId or uuid4().hex
        self.channels = {}
        self.tools = {}
        self.titles = {}
        self.results = set()
        self.completed_results = set()
        self.started = False
        self.stopped = False
        self.sequence = 0
        self.decoder = UTF8Stream()
        self.notices = {}

    def start(self, at=0):
        if self.started:
            return []
        self.started = True
        return [{'t': 'phase', 'phase': 'preparing'}]

    def close(self, kind):
        self.channels.pop(kind, None)
        return []

    def delta(self, kind, text):
        if self.stopped or not text:
            return []
        events = self.start()
        if kind not in self.channels:
            self.sequence += 1
            self.channels[kind] = f'{kind}:{self.sequence}'
        events.append({'t': 'text.delta' if kind == 'text' else 'thought.delta',
                       'itemId': self.channels[kind], 'text': text})
        return events

    def bytes(self, chunk):
        return self.delta('text', self.decoder.feed(chunk))

    def tool(self, event):
        from codepulse.agent.contracts import ToolPhase
        if self.stopped:
            return []
        events = self.start()+self.close('text')+self.close('thinking')
        key = event.tool_id
        if key not in self.tools:
            self.tools[key] = event.name
            self.titles[key] = event.name
            events.append({'t': 'tool.start', 'id': key, 'title': event.name,
                           'kind': native_tool_kind(event.name), 'status': 'pending'})
        elif event.phase == ToolPhase.REQUESTED and event.arguments:
            # The canonical block only changes when the title changes; the UI
            # reads the latest native arguments from native_tools. This makes
            # a streaming path/query appear before the tool starts executing.
            summary = tool_summary(event.arguments)
            title = f'{event.name} {summary}'.strip()
            if title != self.titles.get(key):
                self.titles[key] = title
                events.append({'t': 'tool.update', 'id': key, 'title': title})
        if event.phase != ToolPhase.REQUESTED:
            self.results.add(key)
            events.append({'t': 'tool.update', 'id': key, 'status': 'in_progress'})
            if event.phase == ToolPhase.END:
                self.completed_results.add(key)
                result = event.result
                events.append({'t': 'tool.update', 'id': key,
                               'output': result.content if result else '',
                               'status': 'failed' if result and result.is_error else 'completed'})
                if event.name == 'update_plan' and result and not result.is_error:
                    from codepulse.agent.contracts import PlanDoc
                    try:
                        events.append(PlanDoc.parse(json.loads(result.content)).to_event())
                    except (ValueError, TypeError, KeyError):
                        pass  # A malformed historical receipt is not a plan.
        if event.approval_status:
            prefix = {
                'awaiting_approval': '等待你的授权 · ',
                'approved': '已授权 · ',
                'allow_once': '已授权（本次） · ',
                'allow_session': '已授权（本会话） · ',
                'allow_always': '已授权（永久） · ',
                'reuse': '会话授权复用 · ',
                'legacy_broad_rule': '宽规则放行 · ',
                'denied': '已拒绝 · ',
                'expired': '审批超时 · ',
                'unavailable': '无法授权 · ',
            }.get(event.approval_status, '')
            title = prefix + event.name
            # A denial describes the approval decision. Only the END receipt
            # can seal the block, or the reducer will discard its error text.
            approved_states = {'approved', 'allow_once', 'allow_session', 'allow_always', 'reuse', 'legacy_broad_rule'}
            events.append({'t': 'tool.update', 'id': key, 'title': title,
                           'status': 'in_progress' if event.approval_status in approved_states else 'pending'})
        return events

    def notice(self, text, name='meta'):
        if self.stopped:
            return []
        events = self.start()+self.close('text')
        self.sequence += 1
        blockId = f'notice:{self.sequence}'
        self.notices[blockId] = name
        return events+[{'t': 'text.delta', 'itemId': blockId, 'text': text}]

    def stop(self, reason='end', error=None):
        if self.stopped:
            return []
        events = self.start()+self.delta('text', self.decoder.finish())
        for kind in tuple(self.channels):
            events += self.close(kind)
        self.stopped = True
        if error:
            msg = error.get('message', '') if isinstance(error, dict) else str(error)
            events.append({'t': 'error', 'message': msg})
        return events+[{'t': 'turn.end', 'reason': {'end': 'end_turn', 'cancel': 'interrupted', 'error': 'error'}.get(reason, 'error')}]


def native_tool_kind(name):
    return {'read': 'read', 'read_image': 'read', 'generate_image': 'edit', 'generate_video': 'edit', 'write': 'edit', 'edit': 'edit',
            'find': 'search', 'search': 'search', 'web_search': 'search',
            'web_fetch': 'read', 'get_weather': 'search', 'run': 'execute'}.get(name, 'other')


_LIVE_MD_BLOCK_RE = re.compile(
    r'(?:^|\n)[ \t]{0,3}(?:#{1,6}[ \t]+\S|[-*+][ \t]+\S|\d+[.)][ \t]+\S|>[ \t]+\S)',
)
_LIVE_MD_RULE_RE = re.compile(r'(?:^|\n)[ \t]{0,3}(?:---+|===+|\*\*\*+|___+)[ \t]*\n')
_LIVE_MD_TABLE_SEP_RE = re.compile(
    r'(?:^|\n)[ \t]{0,3}\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?[ \t]*(?:\n|$)'
)
_LIVE_MD_URL_RE = re.compile(r'https?://\S+\s')
_LIVE_MD_STRONG_RE = re.compile(
    r'\*\*[^\s*](?:[^*\n]*?[^\s*])?\*\*'
    r'|(?<![A-Za-z0-9_])__[^\s_](?:[^_\n]*?[^\s_])?__(?![A-Za-z0-9_])'
)
_LIVE_MD_ITALIC_RE = re.compile(
    r'(?<!\*)\*[^\s*](?:[^*\n]{0,120}?[^\s*])?\*(?!\*)'
    r'|(?<![A-Za-z0-9_])_[^\s_](?:[^_\n]{0,120}?[^\s_])?_(?![A-Za-z0-9_])'
)


PROSE_MIN_WIDTH = 116
PROSE_BOUNDARY = re.compile(r'[。！？；]')


def _needs_live_markdown(tail: str) -> bool:
    """Return True once an unfrozen tail carries completed/block Markdown worth previewing live."""
    if not tail:
        return False
    # Use the same paragraph breaks before and after freezing. Switching
    # from a plain tail only at completion shifts the reader's scroll anchor.
    if (PROSE_BOUNDARY.search(tail)
            and any(len(line) >= PROSE_MIN_WIDTH for line in tail.splitlines())):
        return True
    if tail.count('~~') >= 2 or tail.count('`') >= 2 or '](' in tail:
        return True
    if ('**' in tail or '__' in tail) and _LIVE_MD_STRONG_RE.search(tail):
        return True
    if ('*' in tail or '_' in tail) and _LIVE_MD_ITALIC_RE.search(tail):
        return True
    if _LIVE_MD_BLOCK_RE.search(tail):
        return True
    if _LIVE_MD_RULE_RE.search(tail):
        return True
    if '|' in tail and _LIVE_MD_TABLE_SEP_RE.search(tail):
        return True
    if '://' in tail and _LIVE_MD_URL_RE.search(tail):
        return True
    return False


class MarkdownStream:
    """Freeze stable document ranges; live-preview Markdown tails and append plain prose in place."""

    def __init__(self, row):
        self.row = row
        self.start_pos = 0
        self.label_revision = 0
        self.frozen = 0
        self.end = 0
        self.tail = ''
        self.code = None
        self.tail_position = 0
        self.parses = 0
        self._ref_done_source = None
        self.highlighted_until = None
        self.code_revision = None
        self._live_rich_tail = False
        self._live_rich_cost = 0.0
        self._live_rich_at = 0.0
        self._live_rich_deferred = False

    def _clear_row_caches(self):
        for attr in ('_code_ranges_scan', '_code_ranges_cache'):
            mapping = getattr(self.row, attr, None)
            if isinstance(mapping, dict):
                mapping.clear()
        for attr in (
            '_inline_code_prefix_scan', '_framed_prefix_cache', '_inline_scan',
            '_inline_codes_cache', '_card_cache', '_framed_blocks_cache',
            '_overlay_key',
        ):
            if hasattr(self.row, attr):
                setattr(self.row, attr, None)

    def reset_document(self):
        if self.start_pos == 0:
            self.row.body.clear()
        else:
            cursor = self._cursor()
            cursor.setPosition(self.start_pos)
            cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            cursor.setBlockFormat(QTextBlockFormat())
            cursor.setBlockCharFormat(QTextCharFormat())
        self.frozen = 0
        self.end = self.start_pos
        self.tail = ''
        self.code = None
        self.highlighted_until = None
        self.code_revision = None
        self.tail_position = self.start_pos
        self._ref_done_source = None
        self._live_rich_tail = False
        self._live_rich_cost = 0.0
        self._live_rich_at = 0.0
        self._live_rich_deferred = False
        cancel = getattr(self.row, '_cancel_live_markdown_timer', None)
        if callable(cancel):
            cancel()
        self._clear_row_caches()

    def _cursor(self):
        return QTextCursor(self.row.body.document())

    def _remove_tail(self, *, clear_caches=False):
        if clear_caches:
            self._clear_row_caches()
        if self._live_rich_tail and self.end == self.start_pos:
            if self.start_pos == 0:
                self.row.body.clear()
                return self._cursor()
            cursor = self._cursor()
            cursor.setPosition(self.start_pos)
            cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            cursor.setBlockFormat(QTextBlockFormat())
            cursor.setBlockCharFormat(QTextCharFormat())
            return cursor
        cursor = self._cursor()
        cursor.setPosition(self.end)
        block = cursor.block()
        block_format, marker_format = block.blockFormat(), block.charFormat()
        cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
        if self.frozen:
            # Removing the tail can invalidate/reassign an empty QTextBlock
            # handle (notably after a thematic break). Restore by position so
            # its format cannot migrate onto the preceding frozen paragraph.
            keep = self._cursor()
            keep.setPosition(self.end)
            keep.setBlockFormat(block_format)
            keep.setBlockCharFormat(marker_format)
        return cursor

    def _separate(self, cursor):
        if cursor.position():
            cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())

    def _rich(self, cursor, source, *, highlight=True):
        # Large literal paragraphs (e.g. pasted logs without Markdown
        # delimiters) need only one insertion. Keep all links, whitespace
        # rules, Markdown syntax and control characters on the importer path.
        long_answer = len(source) >= 8192 and getattr(self.row, 'role', None) == 'assistant'
        han_only = long_answer and re.fullmatch(r'[\u4e00-\u9fff]+', source)
        if han_only or (long_answer and '_' not in source and re.fullmatch(r'[\w，。！？、；：“”（）]+', source)):
            from codepulse.desktop.theme.desktop_typography import CHAT_PARAGRAPH_GAP_RATIO
            layout = QTextBlockFormat()
            layout.setLineHeight(chat_line_height(self.row.font_size),
                                 QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
            layout.setBottomMargin(round(self.row.font_size * CHAT_PARAGRAPH_GAP_RATIO))
            cursor.setBlockFormat(layout)
            style = self.row._plain_stream_format()
            # Basic Han ideographs need no contextual shaping. Keep the
            # selected font stack, metrics and fallbacks, and leave mixed
            # scripts, variation selectors and combining marks to Qt.
            if han_only:
                style.setFontStyleStrategy(style.font().styleStrategy() | QFont.StyleStrategy.PreferNoShaping)
            cursor.insertText(source, style)
            return
        self.parses += 1
        position = cursor.position()
        fragment, layout, marker = self.row._markdown_fragment(
            self.row._with_hard_breaks(source), highlight=highlight, with_formats=True,
            at_start=position == 0)
        cursor.insertFragment(fragment)
        block = self.row.body.document().findBlock(position)
        # A table imported on its own starts with an empty frame boundary.
        # Reuse the preceding paragraph boundary just like a single import.
        # Never merge into a list, quote, code card or another table.
        if (not block.text() and block.next().isValid() and block.previous().isValid()
                and block.previous().text() and block.next().blockFormat().boolProperty(TABLE_CELL_BLOCK)
                and not layout.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
                and layout.topMargin() == 0):
            prev = block.previous()
            fmt = prev.blockFormat()
            if (prev.textList() is None and not fmt.boolProperty(TABLE_CELL_BLOCK)
                    and not fmt.intProperty(QTextFormat.Property.BlockQuoteLevel)
                    and not fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                    and not fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
                QTextCursor(block).deletePreviousChar()
                return
        if not block.text() and block.next().isValid() and block.next().textList() is not None:
            trim = QTextCursor(block)
            trim.deleteChar()
        first = self.row.body.document().findBlock(position)
        layout.clearProperty(QTextFormat.Property.ObjectIndex)
        if first.textList() is not None:
            layout.setObjectIndex(first.textList().objectIndex())
        formatted = QTextCursor(first)
        formatted.setBlockFormat(layout)
        formatted.setBlockCharFormat(marker)

    def _highlight_tail(self, cursor, *, closed, newline=False, previous_revision=None, inserted=None):
        """Colour complete lines once. The unfinished line can still change."""
        row = self.row
        doc = row.body.document()
        finish = cursor.position() + 1 if closed or newline else cursor.block().position()
        begin = self.highlighted_until if self.highlighted_until is not None else self.tail_position
        cached = row._code_ranges_cache.get(id(doc))
        reuse = cached is not None and cached[0] is doc and cached[1] == previous_revision
        if finish > begin:
            # A provider may send a whole file in the first delta. Keep the
            # initial burst of syntax work bounded, then drain at closure.
            if not closed:
                limit = doc.findBlock(begin).blockNumber() + 512
                if cursor.blockNumber() >= limit:
                    finish = doc.findBlockByNumber(limit).position()
            need_ink = False
            if closed and inserted is None and self.code is not None and begin >= self.tail_position:
                code_body = self.code[1]
                if (len(code_body) == finish - self.tail_position - 1
                        and not any(ch in code_body for ch in ('\r', '\u2028', '\u2029'))):
                    inserted = code_body[begin - self.tail_position:finish - self.tail_position - 1]
                    need_ink = True
            if (closed and inserted is not None and len(inserted) >= 4096
                    and len(inserted) == finish - begin - 1
                    and not any(ch in inserted for ch in ('\r', '\u2028', '\u2029'))):
                if need_ink:
                    from codepulse.desktop.theme import desktop_theme as theme
                    from codepulse.desktop.theme.desktop_typography import text_brush
                    ink = QTextCharFormat()
                    ink.setForeground(text_brush(theme.token_color('code_ink')))
                    paint = QTextCursor(doc)
                    paint.setPosition(begin)
                    paint.setPosition(finish - 1, QTextCursor.MoveMode.KeepAnchor)
                    paint.mergeCharFormat(ink)
                # Only fresh literal text with a uniform code format. Qt uses
                # UTF-16 positions, so a length mismatch needs the block path.
                self._highlight_literal(doc, begin, inserted)
            else:
                row._highlight_code_blocks([(begin, finish)])
            self.highlighted_until = finish
        if reuse:
            row._code_ranges_cache[id(doc)] = (doc, doc.revision(), cached[2])

    def _highlight_literal(self, doc, begin, text):
        """Colour both visible ends first for a large, final literal card.

        Line offsets here have already been checked against Qt's UTF-16
        positions. The text and copy range are complete before the first
        paint. Only token colours may be pending between event loop turns.
        """
        row = self.row
        stream = row.stream
        if (not stream.adapter.stopped or not stream.state.blocks
                or stream.state.blocks[-1].id != stream.active_text
                or text.count('\n') < 1024):
            row._highlight_code_blocks([(begin, begin + len(text) + 1)], literal=text)
            return

        # Each slice contains complete lines. Keep the usual synchronous
        # path for a live fence that might be sealed into a process run.
        offsets = [0]
        for i, match in enumerate(re.finditer('\n', text), 1):
            if i % 128 == 0:
                offsets.append(match.end())
        offsets.append(len(text) + 1)

        def colour(index):
            start, end = offsets[index:index + 2]
            row._highlight_code_blocks([(begin + start, begin + end)], literal=text[start:end - 1])

        last = len(offsets) - 2
        colour(0)
        colour(last)
        source = row._md_text

        def resume(index=1):
            # A reset, new answer or browser pool reuse invalidates the job.
            if (row._markdown_stream is not self or row._md_text is not source
                    or row._body is None or row._body.document() is not doc):
                return
            cursor = QTextCursor(doc)
            cursor.beginEditBlock()
            try:
                colour(index)
            finally:
                cursor.endEditBlock()
            if index + 1 < last:
                QTimer.singleShot(1, row, lambda: resume(index + 1))

        QTimer.singleShot(1, row, resume)

    def _split_closed_code_suffix(self, segment):
        """Return trailing Markdown after a live fence closes in the same segment."""
        if (not self.code or self.code[2] or self.highlighted_until is None
                or '\n' not in self.code[1] or not self.tail.endswith('\n')
                or not segment.startswith(self.tail)):
            return None
        added = segment[len(self.tail):]
        closer_line, sep, after = added.partition('\n')
        if not sep or '\r' in closer_line:
            return None
        marker = self.tail.lstrip(' ')[:3]
        if marker not in ('```', '~~~') or not closer_line.lstrip(' ').startswith(marker):
            return None
        closed = fence_tail(self.tail + closer_line + sep)
        if closed != (self.code[0], self.code[1], True):
            return None
        # Only reuse the live card when it already matches normal Markdown import.
        if not self._literal_matches_import(self.code[1]):
            return None
        return after

    def _can_freeze_code(self, segment):
        # A newline can freeze several *different* Markdown blocks at once.
        # Reuse only a standalone, unchanged, multiline code card for which
        # the additional input completes just the closing delimiter line.
        if (not self.code or self.highlighted_until is None or '\n' not in self.code[1]
                or not segment.startswith(self.tail)):
            return False
        added = segment[len(self.tail):].strip(' \t\r\n')
        if not segment.endswith('\n') or '\n' in added or '\r' in added or (self.code[2] and added):
            return False
        closed = fence_tail(segment)
        return closed == (self.code[0], self.code[1], True)

    @staticmethod
    def _single_closed_card(source):
        """Recognize an unambiguous whole card without two per-line fence scans."""
        marker = source[:3]
        if marker not in ('```', '~~~'):
            return None
        closer = '\n' + marker + ('\n' if source.endswith('\n') else '')
        if not source.endswith(closer):
            return None
        header, _, rest = source.partition('\n')
        opened = _match_fence_opener(header)
        if not opened or opened[0] != marker:
            return None
        # With no internal marker there cannot be an earlier closer. Leave
        # non-LF line endings and ambiguous or single-line cards to stream_tail.
        if any(ch in source for ch in '\r\v\f\x1c\x1d\x1e\x85\u2028\u2029'):
            return None
        body = rest[:-len(closer)]
        if marker in body:
            return None
        first, _, remaining = body.partition('\n')
        if not first.strip() or not remaining.strip():
            return None
        return opened[1], body, True

    @staticmethod
    def _standalone_fence(source):
        # A complete card in a single delta should take the same literal-text
        # path as a card whose last newline arrives in a separate delta.
        marker = source[:3]
        if marker not in ('```', '~~~') or not source.endswith(marker + '\n'):
            return None
        parsed = fence_tail(source)
        if not parsed or not parsed[2]:
            return None
        first, _, rest = parsed[1].partition('\n')
        if not first.strip() or not rest.strip():
            return None
        # fence_tail stops at the first closer. Do not lose trailing prose,
        # another card, or a paragraph that needs the normal Markdown parser.
        if source.partition('\n')[2] != parsed[1] + '\n' + marker + '\n':
            return None
        return parsed

    @staticmethod
    def _literal_matches_import(body):
        # The Markdown importer expands tabs and gives blank paragraphs
        # their own character format. Preserve that path for mixed content.
        return (not any(ch in body for ch in ('\t', '\r', '\x00', '\u2028', '\u2029'))
                and all(line.strip() for line in body.split('\n')))

    def _can_append_paragraph(self, segment):
        if (self.frozen or self.start_pos or not self.code or not self.code[2]
                or not self.tail.endswith('\n') or not segment.startswith(self.tail)):
            return False
        # Only split off ordinary paragraphs. A divider, list, second fence
        # or reference definition can depend on the surrounding Markdown.
        extra = segment[len(self.tail):].strip('\n')
        return (bool(extra) and all(line.removeprefix('**')[:1].isalnum() for line in extra.split('\n'))
                and self._literal_matches_import(self.code[1]) and self._can_freeze_code(self.tail))

    def _insert_fence(self, cursor, fence, *, stream_code, newline):
        row = self.row
        # Native code metrics are identical while pending and done.
        style = row._plain_stream_format(code=True)
        cursor.setCharFormat(style)
        block = QTextBlockFormat()
        block.setProperty(QTextFormat.Property.BlockCodeLanguage, fence[0])
        height_type = (QTextBlockFormat.LineHeightTypes.MinimumHeight if stream_code
                       else QTextBlockFormat.LineHeightTypes.FixedHeight)
        block.setLineHeight(row.font_size+10, height_type.value)
        block.setLeftMargin(14)
        block.setRightMargin(14)
        card = stream_code and '\n' in fence[1] and bool(fence[1].strip())
        if not card:
            # Match desktop_chat_code.CODE_VERTICAL_PADDING (12) so single-line
            # streaming fences don't jump -18px upward when line 2 arrives.
            block.setTopMargin(12 if stream_code else 30)
            block.setBottomMargin(12)
        cursor.setBlockFormat(block)
        if stream_code and fence[2] and len(fence[1]) >= 4096:
            # Use the final grayscale brush from the first insert.
            # Reformatting every gap after insertion splits the run.
            from codepulse.desktop.theme import desktop_theme as theme
            from codepulse.desktop.theme.desktop_typography import text_brush
            style.setForeground(text_brush(theme.token_color('code_ink')))
        cursor.insertText(fence[1], style)
        if card:
            row._pad_stream_card(self.tail_position, cursor)
        if stream_code:
            self._highlight_tail(cursor, closed=fence[2], newline=newline,
                                 inserted=fence[1])
        elif fence[2]:
            row._highlight_code_blocks([(self.tail_position, cursor.position()+1)])

    def render(self, source, *, done=False, live=False, previous_revision=None, force_live_rich=False):
        row = self.row
        stream_code = getattr(row, 'role', None) == 'assistant'
        if done and has_link_reference_definition(source):
            if self._ref_done_source == source:
                return False
            if self.frozen or self.tail or self.code is not None:
                self.reset_document()
            cursor = self._remove_tail(clear_caches=self._live_rich_tail)
            if source:
                self._separate(cursor)
                self.tail_position = cursor.position()
                self._rich(cursor, source)
            self.end = cursor.position()
            self.frozen = len(source)
            self.tail = ''
            self.code = None
            self._live_rich_tail = False
            self._live_rich_deferred = False
            self._ref_done_source = source
            cancel = getattr(row, '_cancel_live_markdown_timer', None)
            if callable(cancel):
                cancel()
            row._md_pending = False
            row._md_start = 0
            row._md_end = row.body.document().characterCount() - 1
            return False
        self._ref_done_source = None
        initial = stream_code and not self.frozen and not self.tail and not self.start_pos
        fence = self._single_closed_card(source) if initial and len(source) >= 4096 else None
        # The last delta can contain both more code and its closer. Reuse the
        # literal prefix (including its syntax colours) even after a paragraph
        # has already frozen. Ambiguous mixed Markdown still uses the importer.
        if (not fence and stream_code and len(source) - self.frozen >= 4096
                and source.endswith(('```', '~~~', '```\n', '~~~\n'))
                and (self.code or (not self.tail and self.frozen))
                and (not self.frozen or source.endswith('\n\n', 0, self.frozen))):
            candidate = self._single_closed_card(source[self.frozen:])
            if (candidate and self._literal_matches_import(candidate[1])
                    and (not self.code or candidate[1].startswith(self.code[1]))):
                fence = candidate
        if fence is None:
            advance_by, fence = stream_tail(source[self.frozen:], self.tail, self.code)
        else:
            advance_by = 0
        initial_card = None
        introduction = ''
        if initial and advance_by >= 4096:
            # Only inspect the stable prefix. Trailing blank lines belong to
            # the source offsets, but not to the code copied from the card.
            prefix = source[:advance_by]
            if prefix.endswith('\n\n'):
                prefix = prefix.rstrip('\n') + '\n'
            # A single introductory paragraph separated by a blank line is
            # independent of the top-level fence. Keep the Markdown importer
            # for that paragraph, including link and image filtering.
            if prefix.removeprefix('**')[:1].isalpha():
                intro, separator, rest = prefix.partition('\n\n')
                if (separator and '\n' not in intro and '\r' not in intro
                        and rest.startswith(('```', '~~~')) and len(rest) >= 4096):
                    introduction = intro + separator
                    prefix = rest
            initial_card = self._standalone_fence(prefix)
            if (initial_card is not None and prefix != source
                    and not self._literal_matches_import(initial_card[1])):
                initial_card = None
            if initial_card is not None and not introduction and advance_by == len(source):
                advance_by, fence = 0, initial_card
        cut = self.frozen + advance_by
        froze = cut > self.frozen
        if froze:
            segment = source[self.frozen:cut]
            if initial_card is not None:
                cursor = self._remove_tail(clear_caches=self._live_rich_tail)
                if introduction:
                    self._rich(cursor, introduction)
                    self._separate(cursor)
                    self.tail_position = cursor.position()
                self._insert_fence(cursor, initial_card, stream_code=True, newline=True)
            elif self._can_freeze_code(segment):
                cursor = self._cursor()
                cursor.movePosition(QTextCursor.MoveOperation.End)
                self._highlight_tail(cursor, closed=True, previous_revision=previous_revision)
            elif stream_code and (suffix_md := self._split_closed_code_suffix(segment)) is not None:
                # Reuse the already rendered & highlighted live card when the
                # closing delimiter arrives in the same chunk as following prose.
                cursor = self._cursor()
                cursor.movePosition(QTextCursor.MoveOperation.End)
                has_suffix = bool(suffix_md.strip())
                self._highlight_tail(
                    cursor, closed=True,
                    previous_revision=None if has_suffix else previous_revision,
                )
                if has_suffix:
                    row._code_ranges_cache.pop(id(row.body.document()), None)
                    self._separate(cursor)
                    self._rich(cursor, suffix_md)
            elif stream_code and self._can_append_paragraph(segment):
                # A one-shot card with a closing newline was already rendered.
                # stable_cut can include later paragraphs in the same segment.
                # Keep the complete card and import only the new Markdown.
                cursor = self._cursor()
                cursor.movePosition(QTextCursor.MoveOperation.End)
                self._separate(cursor)
                self._rich(cursor, segment[len(self.tail):])
            else:
                cursor = self._remove_tail(clear_caches=self._live_rich_tail)
                self._separate(cursor)
                self._rich(cursor, segment)
            self.end = cursor.position()
            self.frozen = cut
            self.tail = ''
            self.code = None
            self.highlighted_until = None
            self._live_rich_tail = False
            self._live_rich_deferred = False
            cancel = getattr(row, '_cancel_live_markdown_timer', None)
            if callable(cancel):
                cancel()
        tail = source[self.frozen:]
        # Plain prose appends in place without reparsing. Once the unfrozen tail
        # holds lists, tables or completed Markdown (which stable_cut keeps open
        # until EOF), preview it richly while streaming with adaptive throttling.
        want_live_rich = (
            stream_code and live and not done and fence is None and bool(tail)
            and (self._live_rich_tail or _needs_live_markdown(tail))
        )
        incremental = (
            live and not done and not want_live_rich
            and tail.startswith(self.tail) and self.code is None and fence is None
        )
        code_append = (fence is not None and self.code is not None
                       and fence[0] == self.code[0] and fence[1].startswith(self.code[1]))
        plain_tail = False
        if want_live_rich:
            if not force_live_rich and self._live_rich_tail and tail == self.tail:
                self._live_rich_deferred = False
                row._md_pending = False
                row._md_start = 0
                row._md_end = row.body.document().characterCount() - 1
                return True
            added = tail[len(self.tail):] if tail.startswith(self.tail) else tail
            now = time.monotonic()
            interval = min(0.22, max(0.032, self._live_rich_cost * 4.0))
            newline_fast = '\n' in added and self._live_rich_cost < 0.025
            should_render = (
                force_live_rich
                or not self._live_rich_tail
                or newline_fast
                or (now - self._live_rich_at) >= interval
            )
            if not should_render:
                self._live_rich_deferred = True
                schedule = getattr(row, '_schedule_live_markdown_flush', None)
                if callable(schedule):
                    wait_ms = max(16, int((interval - (now - self._live_rich_at)) * 1000) + 4)
                    schedule(wait_ms)
                row._md_pending = False
                row._md_start = 0
                row._md_end = row.body.document().characterCount() - 1
                return True
            t0 = time.perf_counter()
            cursor = self._remove_tail(clear_caches=self._live_rich_tail)
            self._separate(cursor)
            self.tail_position = cursor.position()
            self._rich(cursor, tail)
            self._live_rich_tail = True
            self._live_rich_cost = time.perf_counter() - t0
            self._live_rich_at = time.monotonic()
            self._live_rich_deferred = False
            cancel = getattr(row, '_cancel_live_markdown_timer', None)
            if callable(cancel):
                cancel()
        elif done and not froze and fence is None and self._live_rich_tail and tail == self.tail:
            # The live-rich tail already matches the final Markdown; freeze it
            # in place so completion produces zero reparse or visual jump.
            self.end = row.body.document().characterCount() - 1
            self.frozen = len(source)
            tail = ''
            self._live_rich_tail = False
            self._live_rich_deferred = False
            cancel = getattr(row, '_cancel_live_markdown_timer', None)
            if callable(cancel):
                cancel()
        elif incremental and self.tail:
            cursor = row.body.textCursor()
            end = row.body.document().characterCount() - 1
            if cursor.hasSelection() or cursor.position() != end:
                cursor.setPosition(end)
            cursor.insertText(tail[len(self.tail):], row._plain_stream_format())
            plain_tail = not froze
        elif code_append:
            cursor = self._cursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            suffix = fence[1][len(self.code[1]):]
            if suffix:
                # insertText inherits the old tail block's bottom margin for
                # every new line. Move the card padding to the new last line.
                padding = cursor.blockFormat().bottomMargin() if stream_code and '\n' in suffix else 0
                if padding:
                    layout = QTextBlockFormat()
                    layout.setBottomMargin(0)
                    cursor.mergeBlockFormat(layout)
                cursor.insertText(suffix, row._plain_stream_format(code=True))
                if padding:
                    layout.setBottomMargin(padding)
                    cursor.mergeBlockFormat(layout)
            if stream_code and not self.code[2]:
                self._highlight_tail(cursor, closed=fence[2], newline=tail.endswith('\n'),
                                     previous_revision=None if suffix else previous_revision)
        else:
            self.highlighted_until = None
            was_rich = self._live_rich_tail
            cursor = self._remove_tail(clear_caches=was_rich)
            self._live_rich_tail = False
            self._live_rich_deferred = False
            cancel = getattr(row, '_cancel_live_markdown_timer', None)
            if callable(cancel):
                cancel()
            if tail:
                self._separate(cursor)
                self.tail_position = cursor.position()
                if fence:
                    self._insert_fence(cursor, fence, stream_code=stream_code, newline=tail.endswith('\n'))
                elif live and not done:
                    layout = QTextBlockFormat()
                    layout.setLineHeight(chat_line_height(row.font_size), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
                    cursor.setBlockFormat(layout)
                    cursor.insertText(tail, row._plain_stream_format())
                else:
                    self._rich(cursor, tail)
        self.tail, self.code = tail, fence
        row._md_pending = bool(fence and not fence[2] and not done)
        row._md_start = 0
        row._md_end = row.body.document().characterCount()-1
        return plain_tail


def regular_process_text(document):
    """Remove emphasis faces from process text without losing links or code."""
    cursor = QTextCursor(document)
    style = QTextCharFormat()
    style.setFontWeight(400)
    style.setFontStyleName('')
    # Batch char and block-char edits so Qt relayouts instead of leaving
    # modified blocks stuck at lineCount() == 0 after font size changes.
    cursor.beginEditBlock()
    try:
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.mergeCharFormat(style)
        block = document.firstBlock()
        while block.isValid():
            cursor.setPosition(block.position())
            cursor.mergeBlockCharFormat(style)
            block = block.next()
    finally:
        cursor.endEditBlock()


class ReasoningMarkdown:
    """A small MarkdownStream host using the answer's reading font."""
    font_size = BODY_SIZE

    def __init__(self, browser, font, ink):
        self.body, self.font, self.ink = browser, font, ink
        self.source = ''
        self._streaming = False
        self.renderer = MarkdownStream(self)
        self._md_start = self._md_end = 0
        self._md_pending = False
        self.font_size = font.pixelSize()
        browser.setFont(font)
        browser.document().setDefaultFont(font)
        browser.document().setIndentWidth(list_indent_width(self.font_size))

    def set_font(self, font):
        if self.font == font:
            return
        self.font, self.font_size = font, font.pixelSize()
        self.body.setFont(font)
        self.body.document().setDefaultFont(font)
        self.body.document().setIndentWidth(list_indent_width(self.font_size))
        # Appearance changes are rare; rebuild once so already frozen Markdown
        # and future stream fragments use the same font and line metrics.
        self.body.clear()
        self.renderer = MarkdownStream(self)
        self.renderer.render(self.source, done=not self._streaming, live=self._streaming)

    def set_ink(self, ink):
        self.ink = ink
        document = self.body.document()
        cursor = QTextCursor(document)
        style = QTextCharFormat()
        style.setForeground(ink)
        cursor.beginEditBlock()
        try:
            cursor.select(QTextCursor.SelectionType.Document)
            cursor.mergeCharFormat(style)
            block = document.firstBlock()
            while block.isValid():
                if block.textList() is not None and block.charFormat().foreground().color() != ink:
                    cursor.setPosition(block.position())
                    cursor.mergeBlockCharFormat(style)
                block = block.next()
        finally:
            cursor.endEditBlock()

    @staticmethod
    def _with_hard_breaks(text):
        out = []
        fence = None
        for line in text.split('\n'):
            if fence is not None:
                out.append(line)
                if _is_nested_fence_closer(line, fence[0], fence[1]):
                    fence = None
                continue
            opened = _match_nested_fence_opener(line)
            if opened is not None:
                fence = (opened[0], opened[1])
                out.append(line)
                continue
            out.append(line.rstrip() + '  ' if line.strip() else line)
        return '\n'.join(out)

    def _plain_stream_format(self, *, code=False):
        style = QTextCharFormat()
        style.setFont(self.font)
        style.setForeground(self.ink)
        return style

    def _markdown_fragment(self, source, *, highlight=True, with_formats=False, at_start=True):
        # 思考区每段都从块首排起（下面统一把 TopMargin 压成 0），`at_start`
        # 在这里只为与 `ChatMessage._markdown_fragment` 保持同一签名：`MarkdownStream._rich`
        # 对两种宿主都传这个关键字，漏收就是整帧渲染抛 TypeError、正文再也画不出来。
        document = QTextDocument()
        document.setUndoRedoEnabled(False)
        document.setLayoutEnabled(False)
        document.setDefaultFont(self.font)
        document.setIndentWidth(list_indent_width(self.font_size))
        set_prepared_markdown(document, source)
        cursor = QTextCursor(document)
        cursor.select(QTextCursor.SelectionType.Document)
        style = QTextCharFormat()
        style.setFontFamilies(self.font.families())
        style.clearProperty(QTextFormat.Property.FontSizeAdjustment)
        style.clearProperty(QTextFormat.Property.FontPointSize)
        style.setProperty(QTextFormat.Property.FontPixelSize, self.font_size)
        style.setFontStyleName(self.font.styleName())
        style.setFontLetterSpacingType(self.font.letterSpacingType())
        style.setFontLetterSpacing(self.font.letterSpacing())
        style.setFontHintingPreference(self.font.hintingPreference())
        style.setFontStyleStrategy(self.font.styleStrategy())
        style.setFontWeight(400)
        style.setForeground(self.ink)
        cursor.mergeCharFormat(style)
        from codepulse.public_http import is_safe_markdown_href

        block = document.firstBlock()
        unsafe_images = []
        while block.isValid():
            layout = block.blockFormat()
            layout.clearProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
            layout.setNonBreakableLines(False)
            layout.setTopMargin(0)
            layout.setBottomMargin(4)
            layout.setLineHeight(chat_line_height(self.font_size), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
            block_cursor = QTextCursor(block)
            block_cursor.setBlockFormat(layout)
            if block.textList() is not None:
                block_cursor.mergeBlockCharFormat(style)
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid():
                    fmt = frag.charFormat()
                    href = fmt.anchorHref()
                    if href and not is_safe_markdown_href(href):
                        clean_fmt = QTextCharFormat(fmt)
                        clean_fmt.setAnchor(False)
                        clean_fmt.setAnchorHref("")
                        link_cursor = QTextCursor(document)
                        link_cursor.setPosition(frag.position())
                        link_cursor.setPosition(frag.position() + frag.length(), QTextCursor.MoveMode.KeepAnchor)
                        link_cursor.setCharFormat(clean_fmt)
                    if fmt.isImageFormat():
                        unsafe_images.append((frag.position(), frag.length()))
                it += 1
            block = block.next()
        for position, length in reversed(unsafe_images):
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        cursor.select(QTextCursor.SelectionType.Document)
        fragment = cursor.selection()
        first = document.firstBlock()
        return (fragment, first.blockFormat(), first.charFormat()) if with_formats else fragment

    def _highlight_code_blocks(self, ranges):
        pass  # Reasoning stays muted; executable examples belong in the answer.

    def append(self, text='', *, done=False, live=True):
        self._streaming = bool(live and not done)
        self.source += text
        cursor = QTextCursor(self.body.document())
        cursor.beginEditBlock()
        try:
            self.renderer.render(self.source, done=done, live=live)
        finally:
            cursor.endEditBlock()


class StreamRenderer(QObject):
    """Consumes canonical events only; at most one scheduled commit per frame."""

    def __init__(self, row):
        super().__init__(row)
        self.row = row
        self.adapter = StreamAdapter()
        self.state = initialState
        self.rendered = {}
        self.active_text = None
        self.marker = False
        self.flushes = 0
        self.timer = FrameBatcher(self, self.flush)
        self.native_tools = {}
        self._full_sealed_texts = {}
        self._sealed_times = {}
        self._thought_durations = {}
        self.decoders = {}
        self.presented = None
        self.animated = False
        self.finishing = False
        self.settling = False
        self.replaying_history = False
        self.defer_history_details = False
        self._finish_timer_obj: QTimer | None = None
        self._requesting_timer_obj: QTimer | None = None
        self._hydrate_timer_obj: QTimer | None = None
        self._hydrate_state = None
        self._hydrate_skip_ids = set()
        self._hydrating = False
        self._pending_events = []
        self._pending_ids = set()
        self.deferred_tool_ids: set[str] = set()

    @property
    def finish_timer(self) -> QTimer:
        timer = self._finish_timer_obj
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(250)
            timer.timeout.connect(self._settled)
            self._finish_timer_obj = timer
        return timer

    @property
    def requesting(self) -> QTimer:
        timer = self._requesting_timer_obj
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(600)
            timer.timeout.connect(lambda: self.apply({'t': 'phase', 'phase': 'model_requesting'}))
            self._requesting_timer_obj = timer
        return timer

    @property
    def _hydrate_timer(self) -> QTimer:
        timer = self._hydrate_timer_obj
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(0)
            timer.timeout.connect(self._hydrate_next_batch)
            self._hydrate_timer_obj = timer
        return timer

    def _stop_finish_timer(self) -> None:
        if self._finish_timer_obj is not None:
            self._finish_timer_obj.stop()

    def _stop_requesting_timer(self) -> None:
        if self._requesting_timer_obj is not None:
            self._requesting_timer_obj.stop()

    def _stop_hydrate_timer(self) -> None:
        if self._hydrate_timer_obj is not None:
            self._hydrate_timer_obj.stop()

    def _finish_timer_active(self) -> bool:
        return bool(self._finish_timer_obj is not None and self._finish_timer_obj.isActive())

    def _settled(self):
        self.settling = False
        self.finishing = False
        self.apply({'t': 'phase', 'phase': 'idle'})

    @property
    def animation(self):
        """设置里的「流式显示动效」；关掉时正文一次性显示已收到的内容。

        帧批处理（FrameBatcher）照旧保留——那是每帧最多提交一次的性能约束，
        不是动效；被关掉的只是逐字揭示（`advance`）。
        """
        return getattr(self.row, 'stream_animation', True)

    def pending(self):
        return bool(self._pending_events) or any(self.rendered.get(b.id) != b for b in self.state.blocks)

    def _drain_pending(self, *, track_deliveries: bool = True):
        if not self._pending_events:
            return
        events = self._pending_events
        self._pending_events = []
        self._pending_ids.clear()
        state = self.state
        i = 0
        n = len(events)
        while i < n:
            event = events[i]
            t = event.get('t')
            # A completed receipt can be buffered behind normal turn completion.
            # Commit the pair atomically, never publishing a running block after
            # the turn has closed. Interrupted or failed turns ignore both events.
            if t == 'tool.start' and state.phase == 'done' and i + 1 < n:
                receipt = events[i + 1]
                if (receipt.get('t') == 'tool.update' and receipt.get('id') == event['id']
                        and receipt.get('status') in {'completed', 'failed'}
                        and not any(b.id == event['id'] for b in state.blocks)):
                    tool = reduce(initialState, event, track_delivery=False)
                    tool = reduce(tool, receipt, track_delivery=False)
                    deliveries = state.deliveries
                    if track_deliveries:
                        deliveries = deliveries.add(event).add(receipt)
                    state = replace(state, blocks=state.blocks + tool.blocks, deliveries=deliveries)
                    i += 2
                    continue
            if t in {'text.delta', 'thought.delta'}:
                item_id = event.get('itemId')
                j = i + 1
                if j < n and events[j].get('t') == t and events[j].get('itemId') == item_id:
                    parts = [event.get('text') or '']
                    while j < n and events[j].get('t') == t and events[j].get('itemId') == item_id:
                        parts.append(events[j].get('text') or '')
                        j += 1
                    merged = dict(event)
                    merged['text'] = ''.join(parts)
                    updated = reduce(state, merged, track_delivery=False)
                    if track_deliveries and updated is not state:
                        deliveries = state.deliveries
                        for original in events[i:j]:
                            deliveries = deliveries.add(original)
                        updated = replace(updated, deliveries=deliveries)
                    state = updated
                    i = j
                    continue
            state = reduce(state, event, track_delivery=track_deliveries)
            i += 1
        self.state = state

    def apply(self, event):
        if id(event) in self._pending_ids or id(event) in self.state.deliveries:
            return
        self._pending_events.append(event)
        self._pending_ids.add(id(event))
        if self.replaying_history:
            return
        if event['t'] == 'phase' and event['phase'] == 'preparing':
            self.requesting.start()
        elif event['t'] in {'text.delta', 'thought.delta', 'tool.start', 'tool.update', 'turn.end'}:
            self._stop_requesting_timer()
        if not self.timer.isActive():
            self.timer.start()

    def feed(self, events, *, immediate=False):
        for event in events:
            self.apply(event)
        if immediate:
            self.flush()

    def live(self):
        return self.row._generating or bool(self.row.activity and self.row.activity.running)

    def begin_history(self):
        """Accumulate one archived turn before projecting its visible answer."""
        if self.row._body is None and getattr(self.row, "_dehydrated", False):
            self.row.ensure_hydrated()
        self.replaying_history = self.defer_history_details = True

    def text(self, text):
        self.animated = self.animated or self.live()
        self.feed(self.adapter.delta('text', text), immediate=not self.live())

    def notice(self, text, name='meta'):
        self.feed(self.adapter.notice(text, name), immediate=not self.live())

    def thinking(self, text, *, duration_s=None, close=False):
        self.animated = self.animated or self.live()
        events = self.adapter.delta('thinking', text)
        if duration_s is not None:
            for ev in events:
                if ev.get('t') == 'thought.delta' and ev.get('itemId') is not None:
                    self._thought_durations[ev['itemId']] = float(duration_s)
        if close:
            self.adapter.close('thinking')
        self.feed(events, immediate=not self.live())

    def tool(self, event, *, immediate=False):
        from codepulse.agent_events import ToolPhase
        previous = self.native_tools.get(event.tool_id)
        if previous and previous.phase == ToolPhase.END and previous.result is not None:
            return
        self.native_tools[event.tool_id] = event
        self.row.observe_artifact(event)
        self.feed(self.adapter.tool(event), immediate=immediate)

    def notification(self, notification):
        """Called on the GUI thread after transport/scope filtering."""
        method = notification.get('method', '')
        if method == 'item/reasoning/textDelta':
            return
        raw_params = notification.get('params')
        p = raw_params if isinstance(raw_params, dict) else {}
        decoded = ''
        if method in {'process/outputDelta', 'command/exec/outputDelta'}:
            key = p.get('processHandle', p.get('processId')), p.get('stream', 'stdout')
            decoder = self.decoders.setdefault(key, UTF8Stream())
            try:
                raw_chunk = base64.b64decode(p.get('deltaBase64') or '', validate=True)
            except ValueError:
                raw_chunk = b''
            decoded = decoder.feed(raw_chunk)
        terminal = method == 'turn/completed' or (method == 'error' and not p.get('willRetry'))
        if method == 'process/exited' or terminal:
            for key, decoder in list(self.decoders.items()):
                if terminal or key[0] == p.get('processHandle'):
                    tail = decoder.finish()
                    if tail:
                        self.apply({'t': 'tool.update', 'id': key[0], 'output': tail})
                    del self.decoders[key]
        self.animated = True
        self._drain_pending()
        events = adapt(notification, self.state, decoded_output=decoded)
        self.feed(events)
        if terminal:
            self.finishing = True
            self.adapter.stopped = True
        if any(e['t'] == 'turn.end' and e['reason'] != 'end_turn' for e in events):
            self.finishing = False
            self.settling = False
            self._stop_finish_timer()
            self.flush()

    def transport_error(self, message):
        self._finish_decoders()
        if self.adapter.stopped:
            self.finishing = self.settling = False
            self._stop_finish_timer()
            self.feed([{'t': 'error', 'message': message}, {'t': 'turn.end', 'reason': 'error'}])
            self.marker = False
            self.flush()
        else:
            self.finish('error', {'code': 'transport', 'message': message})

    _DEFER_TOOL_THRESHOLD = 5
    _TOOL_REPLAY_BATCH = 2

    def _defer_completed_tools(self):
        """Leave the unpainted tail of a completed turn as native receipts.

        Existing rows, including in-flight approvals, must still be updated.
        Only defer a consecutive group before the final answer so expanding
        later never reorders thoughts, commentary or previously visible rows.
        """
        if (self.replaying_history or self.defer_history_details
                or len(self.native_tools) < self._DEFER_TOOL_THRESHOLD):
            return
        from codepulse.agent.contracts import ToolPhase
        pending = set()
        for block in reversed(self.state.blocks):
            if not pending and block.kind == 'text':
                continue
            if block.kind != 'tool' or block.id in self.rendered:
                break
            event = self.native_tools.get(block.id)
            if (event is None or event.phase != ToolPhase.END or event.result is None
                    or event.approval_status or not block.done):
                break
            pending.add(block.id)
        if len(pending) >= self._DEFER_TOOL_THRESHOLD:
            self.deferred_tool_ids = pending

    def finish(self, reason='end', error=None, *, defer_tools=False):
        if self.row._body is None and getattr(self.row, "_dehydrated", False):
            if reason == 'end' and not error:
                return
            self.row.ensure_hydrated()
        if self.adapter.stopped:
            return
        self._finish_decoders()
        # 动效关掉时没有"逐字追上"的过程，收尾就没什么可等的——直接落屏。
        revealed = not self.pending()
        self.finishing = reason == 'end' and self.animated and self.animation
        self._stop_requesting_timer()
        self.feed(self.adapter.stop(reason, error))
        if not self.replaying_history:
            self._drain_pending(track_deliveries=not self.defer_history_details)
        if error:
            self.state = replace(self.state, error=error)
        if defer_tools:
            self._defer_completed_tools()
        if self.finishing and revealed:
            self.flush()
        if not self.finishing:
            self._stop_finish_timer()
            self.settling = False
            self.flush()

    def _finish_decoders(self):
        for (key, _stream), decoder in self.decoders.items():
            tail = decoder.finish()
            if tail:
                self.apply({'t': 'tool.update', 'id': key, 'output': tail})
        self.decoders.clear()

    def reset(self):
        self.deferred_tool_ids.clear()
        self._stop_hydrate_timer()
        self._hydrate_state = None
        self._hydrate_skip_ids = set()
        self._hydrating = False
        self._pending_events.clear()
        self._pending_ids.clear()
        self.timer.stop()
        self.adapter = StreamAdapter()
        self.state = initialState
        self.rendered.clear()
        self.active_text = None
        self.marker = False
        self.presented = None
        self.native_tools.clear()
        self._full_sealed_texts.clear()
        self._thought_durations.clear()
        self.decoders.clear()
        self._stop_requesting_timer()
        self._stop_finish_timer()
        self.animated = self.finishing = self.settling = False
        self._hydrate_skip_ids.clear()
        self.replaying_history = self.defer_history_details = False
        if self.row.activity is not None:
            self.row.activity._deferred_stream = None

    def _finish_history_hydration(self, state):
        outcome, elapsed, paused, saved_error, full_text = state
        activity = self.row.activity
        self._hydrate_state = None
        self._hydrate_skip_ids.clear()
        self.deferred_tool_ids.clear()
        error_message = (
            (saved_error.get('message') if isinstance(saved_error, dict) else '')
            or '请求失败'
        ) if outcome == '请求失败' else ''
        if activity is not None:
            task_outcome = 'blocked' if outcome == '未完成' else 'partial' if outcome == '部分完成' else ''
            activity.finish(error=error_message,
                            stopped=outcome == '已停止',
                            needs_input=paused or outcome == '等待你回答',
                            blocked=task_outcome == 'blocked',
                            task_outcome=task_outcome,
                            elapsed_seconds=elapsed)
            activity._deferred_stream = None
            activity._sync_turn_resolutions()
            activity._refresh_summary(not activity.process_content.isHidden())
        if full_text is not None:
            self.row.set_body_preview(full_text)

    def _hydrate_next_batch(self):
        if self._hydrate_state is None or self._hydrating:
            return
        self._hydrating = True
        try:
            self.flush(max_blocks=self._TOOL_REPLAY_BATCH if self.deferred_tool_ids else 4)
        except Exception:
            self._hydrate_state = None
            if self.row.activity is not None:
                self.row.activity._deferred_stream = None
            raise
        finally:
            self._hydrating = False
        if self._has_unrendered_blocks():
            self._hydrate_timer.start()
            return
        self._finish_history_hydration(self._hydrate_state)

    def _has_unrendered_blocks(self):
        return any(self.rendered.get(b.id) != b for b in self.state.blocks)

    def materialize_history(self, *, batch_limit=None):
        """Replay hidden process widgets only when their disclosure is opened."""
        if self._hydrating:
            return
        self._stop_hydrate_timer()
        if not self.defer_history_details and not self.deferred_tool_ids and self._hydrate_state is None:
            return
        row = self.row
        activity = row.activity
        if self._hydrate_state is None:
            # Disable deferred replay first so callbacks through records/width/footer
            # cannot re-enter hydration; keep its metadata pointer until completion.
            self.defer_history_details = False
            self._hydrate_state = (
                activity._outcome if activity is not None else '',
                activity.elapsed if activity is not None else 0.0,
                getattr(activity, '_paused_for_input', False) if activity is not None else False,
                self.state.error,
                row._full_body_text,
            )
            if self.deferred_tool_ids:
                # Live prose was already sealed before the first deferred tool.
                # Preserve the final document, selection and existing records.
                for key in self.deferred_tool_ids:
                    self.rendered.pop(key, None)
            else:
                self.rendered.clear()
                self.active_text = None
                self.marker = False
                self.presented = None
                last_tool = self._last_sealing_tool_index()
                has_sealed_prose = any(
                    i < last_tool and b.kind == 'text' and b.buf
                    and self.adapter.notices.get(b.id, b.name) not in {'meta', 'error', 'command'}
                    for i, b in enumerate(self.state.blocks)
                )
                if not has_sealed_prose and row._md_text:
                    self._hydrate_skip_ids = {
                        b.id for i, b in enumerate(self.state.blocks)
                        if i > last_tool and b.kind == 'text'
                        and self.adapter.notices.get(b.id, b.name) not in {'meta', 'error', 'command'}
                    }
                else:
                    self._hydrate_skip_ids.clear()
                    row.reset_body(keep_stream=True)
        self._hydrating = True
        try:
            if self.deferred_tool_ids and batch_limit is not None:
                batch_limit = min(batch_limit, self._TOOL_REPLAY_BATCH)
            use_batch = batch_limit is not None and len(self.state.blocks) > batch_limit
            if use_batch:
                self.flush(max_blocks=batch_limit)
                if self._has_unrendered_blocks():
                    self._hydrate_timer.start()
                    return
            else:
                self.flush()
            self._finish_history_hydration(self._hydrate_state)
        except Exception:
            self._hydrate_state = None
            self._hydrate_skip_ids.clear()
            if row.activity is not None:
                row.activity._deferred_stream = None
            raise
        finally:
            self._hydrating = False

    def record_full_sealed_text(self, full_text: str, *, at=None) -> None:
        """Keep original timing and any truncated prose across deferred history restore."""
        block_id = self.adapter.channels.get('text')
        if block_id and at is not None:
            self._sealed_times[block_id] = at
        if block_id and full_text:
            self._full_sealed_texts[block_id] = full_text

    def _seal_before_tool(self):
        full_sealed = self._full_sealed_texts.get(self.active_text) if self.active_text else None
        if full_sealed is not None:
            self.row._pending_seal_text = full_sealed
        self.row.seal_before_tool(at=self._sealed_times.get(self.active_text))

    def _block_tool_name(self, block) -> str:
        if block.kind == 'tool':
            native = self.native_tools.get(block.id)
            if native is not None and native.name:
                return native.name
            return self.adapter.tools.get(block.id) or block.name or block.title
        if block.kind == 'tool_use':
            return block.name or ''
        return ''

    def _block_tool_args(self, block) -> dict:
        if block.kind == 'tool':
            native = self.native_tools.get(block.id)
            if native is not None and isinstance(native.arguments, dict):
                return native.arguments
        if block.kind == 'tool_use' and block.done and block.buf:
            try:
                parsed = json.loads(block.buf)
                if isinstance(parsed, dict):
                    return parsed
            except (ValueError, TypeError):
                pass
        return {}

    def _seals_preceding_text(self, block) -> bool:
        """`ask_user` and hidden quiet tools must not seal user-facing prose into the activity timeline."""
        if block.kind not in {'tool', 'tool_use'}:
            return False
        return not is_non_sealing_tool(self._block_tool_name(block), self._block_tool_args(block))

    def _last_sealing_tool_index(self) -> int:
        return max(
            (i for i, block in enumerate(self.state.blocks) if self._seals_preceding_text(block)),
            default=-1,
        )

    def discard_unsealed_text(self):
        """Reset the active unsealed prose attempt without wiping earlier tool history in this row."""
        if self._pending_events and not self.replaying_history:
            self._drain_pending(track_deliveries=False)
        last_tool = self._last_sealing_tool_index()
        if last_tool < 0 and not any(b.kind in {'tool', 'tool_use', 'tool_result'} for b in self.state.blocks):
            self.row.reset_body()
            return
        kept = []
        dropped = set()
        for i, block in enumerate(self.state.blocks):
            if i > last_tool and block.kind in {'text', 'thinking'}:
                dropped.add(block.id)
                continue
            kept.append(block)
        if dropped:
            self.state = replace(self.state, blocks=tuple(kept), error=None)
            for block_id in dropped:
                self.rendered.pop(block_id, None)
                self._thought_durations.pop(block_id, None)
            if self.row.activity is not None and hasattr(self.row.activity, 'drop_thought_rows'):
                self.row.activity.drop_thought_rows(dropped)
        self.active_text = None
        self.adapter.channels.pop('text', None)
        self.adapter.channels.pop('thinking', None)
        self.timer.stop()
        self.row.reset_body(keep_stream=True)
        return dropped

    def _reveal_fence(self, buf, previous_length, shown):
        """Keep a buffered closing fence together so a partial marker
        doesn't become literal code and force a full card rebuild.
        """
        stream = getattr(self.row, '_markdown_stream', None)
        if not stream or not stream.code or stream.code[2]:
            return shown
        marker = stream.tail[:3]
        if marker not in ('```', '~~~') or stream.tail[3:4] == marker[0]:
            return shown
        start = buf.rfind('\n', max(0, shown - 3), shown) + 1
        end = start + 3
        if (start >= previous_length and start > 0 and start < shown < end
                and buf.startswith(marker, start) and (end == len(buf) or buf[end] == '\n')):
            return end
        return shown

    def flush(self, *, animate=False, max_blocks=None):
        if self.replaying_history or (self._hydrate_state is not None and not self._hydrating):
            return
        self._drain_pending(track_deliveries=not self.defer_history_details)
        self.timer.stop()
        row = self.row
        hidden = set(self._hydrate_skip_ids)
        if self.defer_history_details:
            last_tool = self._last_sealing_tool_index()
            hidden |= {block.id for i, block in enumerate(self.state.blocks)
                       if block.kind in {'thinking', 'tool', 'tool_use', 'tool_result'}
                       or (block.kind == 'text' and i < last_tool)}
            if hidden:
                row.add_activity()._deferred_stream = self
        dirty = [(b, self.rendered.get(b.id)) for b in self.state.blocks
                 if self.rendered.get(b.id) != b]
        presentation = self.state.agent_phase, self.state.plan, self.state.usage, self.state.title, self.state.error
        if (
            not animate
            and self.defer_history_details
            and presentation == self.presented
            and self.state.phase not in {'cancelled', 'error'}
            and (not dirty or all(b.id in hidden for b, _ in dirty))
        ):
            for block, _ in dirty:
                self.rendered[block.id] = block
            if self.finishing and not self.settling and not self._finish_timer_active():
                self.settling = True
                self.finish_timer.start()
            return
        if not dirty and presentation == self.presented and (self.state.phase not in {'cancelled', 'error'} or self.marker):
            # Finishing an already revealed answer still needs the settle tick.
            if self.finishing and not self.settling and not self._finish_timer_active():
                self.settling = True
                self.finish_timer.start()
            return
        self.flushes += 1
        if (animate and not self.finishing and self.flushes > 1
                and max_blocks is None and time.monotonic() - getattr(self, '_last_scroll_flush', 0.0) < 0.065):
            transcript = row.parentWidget()
            while transcript is not None and not hasattr(transcript, 'is_scrolling'):
                transcript = transcript.parentWidget()
            if (transcript is not None and transcript.is_scrolling()
                    and not getattr(transcript, 'follow_bottom', True)):
                self.timer.schedule()
                return
        self._last_scroll_flush = time.monotonic()
        deadline = time.monotonic() + .006 if animate else None
        if animate:
            block_index = {b.id: i for i, b in enumerate(self.state.blocks)}
            unrevealed = {
                i for i, b in enumerate(self.state.blocks)
                if b.kind in {'text', 'thinking'}
                and len(self.rendered[b.id].buf if b.id in self.rendered else '') < len(b.buf)
            }
        else:
            block_index = None
            unrevealed = ()
        with row._stream_frame(), row._render_batch():
            for index, (block, previous) in enumerate(dirty):
                if max_blocks is not None and index >= max_blocks:
                    break
                # One large tool batch must not hold up clicks until every row
                # is built. Keep prose/thinking moving in the first frame, and
                # let explicit final/history flushes drain it all.
                if (index and deadline is not None
                        and block.kind in {'tool', 'tool_use', 'tool_result'}
                        and time.monotonic() >= deadline):
                    break
                if block.id in hidden:
                    self.rendered[block.id] = block
                    continue
                if animate and block.kind == 'tool':
                    idx = block_index[block.id]
                    if unrevealed and min(unrevealed) < idx:
                        break
                full_len = len(block.buf)
                if animate and self.animation and self.animated and block.kind in {'text', 'thinking'} and self.state.phase not in {'error', 'cancelled'}:
                    shown = advance(len(previous.buf) if previous else 0, len(block.buf))
                    if (block.kind == 'text' and previous and self.active_text == block.id
                            and shown < full_len and block.buf[shown] in ('`', '~')):
                        shown = self._reveal_fence(block.buf, len(previous.buf), shown)
                    block = replace(block, buf=block.buf[:shown], done=block.done and shown == len(block.buf))
                if block.kind == 'text':
                    tag = self.adapter.notices.get(block.id, block.name)
                    if tag == 'meta':
                        row.add_activity().add_notice(block.buf, key=block.id)
                        self.rendered[block.id] = block
                        continue
                    if tag in {'error', 'command'}:
                        before = previous.buf if previous else ''
                        row._append_plain(block.buf[len(before):], tag)
                        row.body.show()
                        self.rendered[block.id] = block
                        continue
                    live_reveal = self.live() or (animate and not block.done)
                    if self.active_text != block.id:
                        if previous is None and row._md_text and block.buf and not row._md_text.endswith('\n\n') and not block.buf.startswith('\n\n'):
                            row._render_text('\n\n', live=live_reveal)
                        self.active_text = block.id
                    before = previous.buf if previous else ''
                    row._render_text(block.buf[len(before):], done=block.done, live=live_reveal,
                                     force_live_rich=not animate)
                elif block.kind == 'thinking':
                    before = previous.buf if previous else ''
                    if len(block.buf) > len(before):
                        activity = row.add_activity()
                        activity._render_reasoning(
                            block.buf[len(before):],
                            block_id=block.id,
                            duration_s=self._thought_durations.get(block.id),
                        )
                    if block.done and row.activity is not None:
                        thought = row.activity._thought_rows.get(block.id)
                        if thought is not None:
                            thought.set_completed()
                elif block.kind == 'tool':
                    deferred = block.id in self.deferred_tool_ids
                    if (previous is None and not self._hydrate_skip_ids and not (deferred and self._hydrating)
                            and self._seals_preceding_text(block)):
                        self._seal_before_tool()
                    if deferred and not self._hydrating:
                        activity = row.add_activity()
                        activity._deferred_stream = self
                        activity._observe_tool_progress(self.native_tools[block.id])
                    else:
                        self._canonical_tool(block, previous)
                else:
                    if previous is None and not self._hydrate_skip_ids and block.kind == 'tool_use' and self._seals_preceding_text(block):
                        self._seal_before_tool()
                    self._tool(block, previous)
                self.rendered[block.id] = block
                if animate and block.kind in {'text', 'thinking'} and len(block.buf) >= full_len:
                    unrevealed.discard(block_index[block.id])
            if row.activity is not None and not self.pending():
                row.activity.note_text_revealed()
            if presentation != self.presented:
                row.render_presentation(self.state)
                self.presented = presentation
            if not self.marker and self.state.phase in {'cancelled', 'error'}:
                self.marker = True
                if self.state.phase == 'cancelled':
                    # 活动栏头部已明确展示「已停止，用时 Xs」；不再往正文硬塞
                    # 「已中断，可随时继续」，避免无正文时出现多余假回复和复制栏，
                    # 也避免污染已有半截回答的复制内容。
                    if not row.body.toPlainText().strip():
                        row.body.hide()
                        if row.activity is None and not row.suppress_footer:
                            row.add_activity()
                else:
                    error = self.state.error or {'code': 'stream_error', 'message': '请求失败'}
                    row.show_failure(error)
                if row.body.toPlainText().strip():
                    row.body.show()
                if row.activity:
                    row.activity._waiting_for_response = False
                    row.activity._streaming_response = True
                    row.activity.phase_label.show_status('已停止' if self.state.phase == 'cancelled' else '请求失败')
            needs_width = (
                row._available_width and not row.defer_width and (
                    row.role != 'assistant'
                    or row.image_strip is not None
                    or row.column.minimumWidth() != row._available_width
                    or row.column.maximumWidth() != row._available_width
                    or row.body.lineWrapColumnOrWidth() <= 0
                )
            )
            if needs_width:
                row.set_width(row._available_width)
            else:
                row._fit_body()
            row._refresh_footer()
            row.changed.emit()
        if self.pending():
            # Disclosure replay has its own timer. A simultaneous live frame
            # would bypass the batch limit and skip still-deferred receipts.
            if not self._hydrating:
                self.timer.schedule()
        elif self.finishing and not self._finish_timer_active() and not self.settling:
            self.settling = True
            self.finish_timer.start()

    def _canonical_tool(self, block, previous):
        from codepulse.agent.contracts import ToolEvent, ToolPhase
        from codepulse.tool import Result
        activity = self.row.add_activity()
        native = self.native_tools.get(block.id)
        name = native.name if native else block.title
        arguments = native.arguments if native else {}
        phase = {'pending': ToolPhase.REQUESTED, 'in_progress': ToolPhase.START,
                 'completed': ToolPhase.END, 'failed': ToolPhase.END}.get(block.status, ToolPhase.START)
        content = block.buf+'\n'.join(path+'\n'+diff for path, diff in block.diff)
        if native and native.result is not None:
            result = native.result
        elif block.done:
            # Never fabricate a successful tool receipt when a turn ended while the tool was
            # still pending/in_progress (e.g., stream truncated mid-argument before execution).
            is_error = block.status != 'completed'
            fallback_text = content or ('本轮结束，未收到执行结果' if is_error else '')
            result = Result(fallback_text, is_error, 'not_applied' if is_error else 'ok')
            if is_error:
                phase = ToolPhase.END
        else:
            result = None
        status = native.execution_status if native else (
            'not_applied' if (block.done and block.status != 'completed') else ''
        )
        approval = native.approval_status if native else ''
        if approval:
            # Awaiting/denied are approval metadata; a synthetic canonical
            # failure is not a tool execution receipt.
            phase, result = native.phase, native.result
        activity._render_tool_event(ToolEvent(block.id, name, arguments, phase, result, status, approval,
                                               duration_ms=native.duration_ms if native else None))
        record = activity._records[block.id]
        kind = tool_display(name)[1] if native else {
            'read': '读取', 'edit': '编辑', 'search': '搜索',
            'execute': '运行', 'other': '工具'}.get(block.tool_kind, '工具')
        if getattr(record, 'source_count', None) is not None:
            kind = f'{record.source_count} 个来源'
        record.kind.setText(kind)
        record.kind.hide()
        if not native:
            record.canonical_title = block.title
            record.activity_name = {'execute': 'run', 'read': 'read', 'edit': 'edit',
                                    'search': 'search'}.get(block.tool_kind, record.name)
            record._render_title()
            if activity.timeline:
                activity.timeline.by_id[record.tool_id].refresh()
        if content and not block.done:
            record.output = content
            record._set_content(record._format_arguments(), content)

    def _tool(self, block, previous):
        from codepulse.agent.contracts import ToolEvent, ToolPhase
        from codepulse.tool import Result
        key = block.id.removeprefix('tool:').rsplit(':', 1)[0]
        activity = self.row.add_activity()
        if block.kind == 'tool_use':
            arguments = {}
            if block.done:
                try:
                    arguments = json.loads(block.buf)
                    if not isinstance(arguments, dict):
                        raise ValueError('工具参数应为 JSON 对象')
                except (ValueError, TypeError):
                    arguments = {'无效 JSON': block.buf}
            activity._render_tool_event(ToolEvent(key, block.name or '', arguments, ToolPhase.REQUESTED))
            if not block.done:
                activity.records[key].content.setPlainText(block.buf)
        elif not block.done:
            if previous is None:
                record = activity.records.get(key)
                args = record.arguments if record else {}
                activity._render_tool_event(ToolEvent(key, block.name or '', args, ToolPhase.START))
        else:
            try:
                parsed = json.loads(block.buf)
            except (ValueError, TypeError):
                parsed = None
            result = parsed if isinstance(parsed, dict) and 'content' in parsed else {'content': block.buf, 'is_error': True}
            record = activity.records.get(key)
            args = record.arguments if record else {}
            activity._render_tool_event(ToolEvent(key, block.name or '', args, ToolPhase.END,
                                                Result(str(result.get('content', '')), bool(result.get('is_error', False)), str(result.get('code', 'ok'))),
                                                str(result.get('execution_status', ''))))
