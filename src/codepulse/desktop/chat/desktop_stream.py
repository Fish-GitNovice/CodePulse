"""Qt port of the canonical adapter -> reducer -> frame renderer pipeline."""
from __future__ import annotations

import json
import base64
import time
from dataclasses import replace
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QTextBlockFormat, QTextCharFormat, QTextCursor
from PySide6.QtGui import QTextDocument, QTextFormat

from codepulse.stream_contract import initialState, reduce
from codepulse.stream_markdown import (
    UTF8Stream, _is_nested_fence_closer, _match_nested_fence_opener, ensure_table_blank_line,
    stream_tail, has_link_reference_definition, prepare_cjk_markdown, prepare_table_line_breaks,
)
from codepulse.stream.adapt import adapt
from codepulse.render.batcher import FrameBatcher
from codepulse.render.typewriter import advance
from codepulse.desktop.theme.desktop_typography import BODY_SIZE, chat_line_height, list_indent_width
from codepulse.desktop.desktop_tools import tool_display, tool_summary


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
    document.setMarkdown(prepared, features)
    if space_sentinel is None and br_sentinel is None:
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
        if br_sentinel is not None:
            found = document.find(br_sentinel)
            while not found.isNull():
                pos = found.selectionStart()
                found.insertText('\u2028')
                found = document.find(br_sentinel, pos + 1)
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
            prefix = {'awaiting_approval': '等待你的授权 · ', 'approved': '已授权 · ', 'denied': '已拒绝 · '}.get(event.approval_status, '')
            title = prefix + event.name
            events.append({'t': 'tool.update', 'id': key, 'title': title,
                           'status': 'pending' if event.approval_status == 'awaiting_approval' else
                                     'failed' if event.approval_status == 'denied' else 'in_progress'})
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


class MarkdownStream:
    """Freeze stable document ranges; append a plain-text tail in place."""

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
        self.tail_position = self.start_pos
        self._ref_done_source = None
        for attr in ('_code_ranges_scan', '_code_ranges_cache'):
            mapping = getattr(self.row, attr, None)
            if isinstance(mapping, dict):
                mapping.clear()
        for attr in (
            '_inline_code_prefix_scan', '_framed_prefix_cache', '_inline_scan',
            '_inline_codes_cache', '_card_cache', '_framed_blocks_cache',
        ):
            if hasattr(self.row, attr):
                setattr(self.row, attr, None)

    def _cursor(self):
        return QTextCursor(self.row.body.document())

    def _remove_tail(self):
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
        self.parses += 1
        position = cursor.position()
        fragment, layout, marker = self.row._markdown_fragment(
            self.row._with_hard_breaks(source), highlight=highlight, with_formats=True,
            at_start=position == 0)
        cursor.insertFragment(fragment)
        block = self.row.body.document().findBlock(position)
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

    def render(self, source, *, done=False, live=False):
        row = self.row
        if done and has_link_reference_definition(source):
            if self._ref_done_source == source:
                return False
            if self.frozen or self.tail or self.code is not None:
                self.reset_document()
            cursor = self._remove_tail()
            if source:
                self._separate(cursor)
                self.tail_position = cursor.position()
                self._rich(cursor, source)
            self.end = cursor.position()
            self.frozen = len(source)
            self.tail = ''
            self.code = None
            self._ref_done_source = source
            row._md_pending = False
            row._md_start = 0
            row._md_end = row.body.document().characterCount() - 1
            return False
        self._ref_done_source = None
        advance_by, fence = stream_tail(source[self.frozen:], self.tail, self.code)
        cut = self.frozen + advance_by
        froze = cut > self.frozen
        if froze:
            cursor = self._remove_tail()
            self._separate(cursor)
            self._rich(cursor, source[self.frozen:cut])
            self.end = cursor.position()
            self.frozen = cut
            self.tail = ''
            self.code = None
        tail = source[self.frozen:]
        # Plain append never reparses any existing content, including long
        # unterminated paragraphs. Code closure changes ink only, not geometry.
        incremental = live and not done and tail.startswith(self.tail) and self.code is None and fence is None
        code_append = (fence is not None and self.code is not None
                       and fence[0] == self.code[0] and fence[1].startswith(self.code[1]))
        plain_tail = False
        if incremental and self.tail:
            cursor = self._cursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText(tail[len(self.tail):], row._plain_stream_format())
            plain_tail = not froze
        elif code_append:
            cursor = self._cursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText(fence[1][len(self.code[1]):], row._plain_stream_format(code=True))
            if fence[2] and not self.code[2]:
                row._highlight_code_blocks([(self.tail_position, cursor.position()+1)])
        else:
            cursor = self._remove_tail()
            if tail:
                self._separate(cursor)
                self.tail_position = cursor.position()
                if fence:
                    # Native code metrics are identical while pending and done.
                    cursor.setCharFormat(row._plain_stream_format(code=True))
                    block = QTextBlockFormat()
                    block.setProperty(QTextFormat.Property.BlockCodeLanguage, fence[0])
                    block.setLineHeight(row.font_size+10, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
                    block.setLeftMargin(14)
                    block.setRightMargin(14)
                    block.setTopMargin(30)
                    block.setBottomMargin(12)
                    cursor.setBlockFormat(block)
                    cursor.insertText(fence[1], row._plain_stream_format(code=True))
                    if fence[2]:
                        row._highlight_code_blocks([(self.tail_position, cursor.position()+1)])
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
    cursor.select(QTextCursor.SelectionType.Document)
    style = QTextCharFormat()
    style.setFontWeight(400)
    style.setFontStyleName('')
    cursor.mergeCharFormat(style)
    block = document.firstBlock()
    while block.isValid():
        QTextCursor(block).mergeBlockCharFormat(style)
        block = block.next()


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
        self.decoders = {}
        self.presented = None
        self.animated = False
        self.finishing = False
        self.settling = False
        self.replaying_history = False
        self.defer_history_details = False
        self.finish_timer = QTimer(self)
        self.finish_timer.setSingleShot(True)
        self.finish_timer.setInterval(250)
        self.finish_timer.timeout.connect(self._settled)
        self.requesting = QTimer(self)
        self.requesting.setSingleShot(True)
        self.requesting.setInterval(600)
        self.requesting.timeout.connect(lambda: self.apply({'t': 'phase', 'phase': 'model_requesting'}))
        self._hydrate_timer = QTimer(self)
        self._hydrate_timer.setSingleShot(True)
        self._hydrate_timer.setInterval(0)
        self._hydrate_timer.timeout.connect(self._hydrate_next_batch)
        self._hydrate_state = None
        self._hydrating = False
        self._pending_events = []
        self._pending_ids = set()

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
            self.requesting.stop()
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

    def thinking(self, text):
        self.animated = self.animated or self.live()
        self.feed(self.adapter.delta('thinking', text), immediate=not self.live())

    def tool(self, event, *, immediate=False):
        self.native_tools[event.tool_id] = event
        self.row.observe_artifact(event)
        self.feed(self.adapter.tool(event), immediate=immediate)

    def notification(self, notification):
        """Called on the GUI thread after transport/scope filtering."""
        method = notification.get('method', '')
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
            self.finish_timer.stop()
            self.flush()

    def transport_error(self, message):
        self._finish_decoders()
        if self.adapter.stopped:
            self.finishing = self.settling = False
            self.finish_timer.stop()
            self.feed([{'t': 'error', 'message': message}, {'t': 'turn.end', 'reason': 'error'}])
            self.marker = False
            self.flush()
        else:
            self.finish('error', {'code': 'transport', 'message': message})

    def finish(self, reason='end', error=None):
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
        self.requesting.stop()
        self.feed(self.adapter.stop(reason, error))
        if not self.replaying_history:
            self._drain_pending(track_deliveries=not self.defer_history_details)
        if error:
            self.state = replace(self.state, error=error)
        if self.finishing and revealed:
            self.flush()
        if not self.finishing:
            self.finish_timer.stop()
            self.settling = False
            self.flush()

    def _finish_decoders(self):
        for (key, stream), decoder in self.decoders.items():
            tail = decoder.finish()
            if tail:
                self.apply({'t': 'tool.update', 'id': key, 'output': tail})
        self.decoders.clear()

    def reset(self):
        self._hydrate_timer.stop()
        self._hydrate_state = None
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
        self.decoders.clear()
        self.requesting.stop()
        self.finish_timer.stop()
        self.animated = self.finishing = self.settling = False
        self.replaying_history = self.defer_history_details = False
        if self.row.activity is not None:
            self.row.activity._deferred_stream = None

    def _finish_history_hydration(self, state):
        outcome, elapsed, paused, saved_error, full_text = state
        activity = self.row.activity
        self._hydrate_state = None
        error_message = (
            (saved_error.get('message') if isinstance(saved_error, dict) else '')
            or '请求失败'
        ) if outcome == '请求失败' else ''
        if activity is not None:
            activity.finish(error=error_message,
                            stopped=outcome == '已停止', needs_input=paused or outcome == '等待你回答',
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
            self.flush(max_blocks=4)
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
        self._hydrate_timer.stop()
        if not self.defer_history_details and self._hydrate_state is None:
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
            self.rendered.clear()
            self.active_text = None
            self.marker = False
            self.presented = None
            row.reset_body(keep_stream=True)
        self._hydrating = True
        try:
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
            if row.activity is not None:
                row.activity._deferred_stream = None
            raise
        finally:
            self._hydrating = False

    def flush(self, *, animate=False, max_blocks=None):
        if self.replaying_history:
            return
        self._drain_pending(track_deliveries=not self.defer_history_details)
        self.timer.stop()
        row = self.row
        hidden = set()
        if self.defer_history_details:
            last_tool = max((i for i, block in enumerate(self.state.blocks)
                             if block.kind in {'tool', 'tool_use'}), default=-1)
            hidden = {block.id for i, block in enumerate(self.state.blocks)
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
            if self.finishing and not self.settling and not self.finish_timer.isActive():
                self.settling = True
                self.finish_timer.start()
            return
        if not dirty and presentation == self.presented and (self.state.phase not in {'cancelled', 'error'} or self.marker):
            # Finishing an already revealed answer still needs the settle tick.
            if self.finishing and not self.settling and not self.finish_timer.isActive():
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
                    row._render_text(block.buf[len(before):], done=block.done, live=live_reveal)
                elif block.kind == 'thinking':
                    before = previous.buf if previous else ''
                    if len(block.buf) > len(before):
                        activity = row.add_activity()
                        activity._render_reasoning(block.buf[len(before):], block_id=block.id)
                    if block.done and row.activity is not None:
                        thought = row.activity._thought_rows.get(block.id)
                        if thought is not None:
                            thought.set_completed()
                elif block.kind == 'tool':
                    if previous is None:
                        row.seal_before_tool()
                    self._canonical_tool(block, previous)
                else:
                    if previous is None and block.kind == 'tool_use':
                        row.seal_before_tool()
                    self._tool(block, previous)
                self.rendered[block.id] = block
                if animate and block.kind in {'text', 'thinking'} and len(block.buf) >= full_len:
                    unrevealed.discard(block_index[block.id])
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
            self.timer.schedule()
        elif self.finishing and not self.finish_timer.isActive() and not self.settling:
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
        activity._render_tool_event(ToolEvent(block.id, name, arguments, phase, result, status, approval))
        record = activity.records[block.id]
        kind = tool_display(name)[1] if native else {
            'read': '读取', 'edit': '编辑', 'search': '搜索',
            'execute': '运行', 'other': '工具'}.get(block.tool_kind, '工具')
        if getattr(record, 'source_count', None) is not None:
            kind = f'{record.source_count} 个来源'
        record.kind.setText(kind)
        record.kind.hide()
        if not native:
            record.canonical_title = block.title
            record._render_title()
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
