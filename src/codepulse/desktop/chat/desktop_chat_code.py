"""Chat message integration for streaming Markdown, links and code cards.

The mixin owns event dispatch and per-message stream and probe state. Rendering
helpers operate on that same row without adding new widget or mixin layers.
"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path as Path

from PySide6.QtCore import QEvent, QRunnable, QThreadPool, QTimer
from PySide6.QtGui import QTextCursor

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_stream import MarkdownStream
from codepulse.desktop.workspace.desktop_tables import reflow_tables
from codepulse.stream_markdown import _is_nested_fence_closer, _match_nested_fence_opener, PlainLabelStream

from codepulse.desktop.chat import card_overlays, chat_links, code_fences, inline_code, markdown_blocks
from codepulse.desktop.chat.markdown_blocks import (  # noqa: F401
    BOLD_HEADING_MAX_CHARS, BOLD_HEADING_TAIL, CODE_HEADER_HEIGHT, CODE_VERTICAL_PADDING,
    _CSS_QUANTITY_RE, INLINE_PILL_EDGE_INSET, _is_between_code_fragments, _isolated_emphasis,
    MAJOR_DIVIDER_PROP, _NUMBERED_ITEM_PREFIX, original_prose_text, _PRIORITY_HIGH_RE,
    _PRIORITY_LOW_RE, _PRIORITY_MEDIUM_RE, priority_tier, PRIORITY_TIER_PROP, _prose_breaks,
    _PROSE_CONTINUATION, _PROSE_SPLIT, restore_prose_selection, _separate_bold_lead,
    _split_long_prose, _standalone_bold,
)
from codepulse.desktop.chat.chat_links import (  # noqa: F401
    chip_links, _LEADING_CJK_RE, LINK_CHIP_PATH_RE, link_href, link_matches, LINK_PATH_RE,
    LINK_RELATIVE_RE, LINK_TRAILERS, LINK_URL_RE, _PAIRED_CLOSERS, path_is_file, PATH_SUFFIX_LIMIT,
    _PATH_TRAILING_CJK_EXT, _qt_length, relative_file_href, RELATIVE_LINK_TTL, resolved_root,
    _root_resolves, _text_link_spans, _trim_link_trailers,
)
from codepulse.desktop.chat.inline_code import (  # noqa: F401
    chat_font, _normalized_char_format, _NORMALIZED_FORMAT_CACHE, _ORIG_CHAT_FONT,
)
from codepulse.desktop.chat.code_fences import (  # noqa: F401
    _CALL_SUFFIX, CODE_COLORS, CODE_KEYWORDS, CODE_TOKEN_RE, _DIGIT_SHAPE, fence_blocks,
    _KEY_SUFFIX,
)
from codepulse.desktop.chat.card_overlays import (  # noqa: F401
    _copy_action,
)


_PROBE_LOCK = threading.Lock()
_ASYNC_RELATIVE_CACHE: dict[tuple[str, str], tuple[str | None, float]] = {}
_INFLIGHT_RELATIVE_PROBES: set[tuple[str, str]] = set()


class _RelativeProbeTask(QRunnable):
    def __init__(self, root, token: str, cancel_event: threading.Event | None = None):
        super().__init__()
        self.setAutoDelete(True)
        self._root = root
        self._token = token
        self._cancel_event = cancel_event

    def run(self):
        key = (str(self._root), self._token)
        try:
            if self._cancel_event is not None and self._cancel_event.is_set():
                return
            href = relative_file_href(self._root, self._token)
            if self._cancel_event is not None and self._cancel_event.is_set():
                return
            now = time.monotonic()
            with _PROBE_LOCK:
                if len(_ASYNC_RELATIVE_CACHE) > 2048:
                    _ASYNC_RELATIVE_CACHE.clear()
                _ASYNC_RELATIVE_CACHE[key] = (href, now)
        finally:
            with _PROBE_LOCK:
                _INFLIGHT_RELATIVE_PROBES.discard(key)


class CodeCardMixin:
    """Mix-in for :class:`~codepulse.desktop.chat.desktop_chat.ChatMessage`.

    依赖宿主提供的属性：``body``（QTextBrowser）、``font_size``、``font_family``、
    ``_md_text`` / ``_sealed_md_sources``（流式源）、``_code_buttons``、
    ``_code_ranges_scan`` / ``_code_ranges_cache``、``_inline_scan``、
    ``_card_cache``、``_pending_code``、``_defer_depth`` / ``_overlays_dirty``、
    ``_md_pending``、``_markdown_stream``、``_code_bottom_inset``。
    """

    def _append_markdown(self, text, *, done=False, live=False, force_live_rich=False):
        """Append to the unfinished tail; never reparse frozen document ranges."""
        if self._markdown_stream is None:
            self._markdown_stream = MarkdownStream(self)
            start_pos = self.body.document().characterCount()-1
            self._markdown_stream.start_pos = start_pos
            self._markdown_stream.end = start_pos
            self._markdown_stream.tail_position = start_pos
        self._md_text += text
        cursor = QTextCursor(self.body.document())
        # Replacing the live tail involves removal, insertion and block
        # formatting. Publish them together so Qt never lays out the temporary
        # empty paragraph and leaves the final text with no paintable lines.
        self._in_md_append = True
        fit_deferred = False
        # beginEditBlock itself can advance the QTextDocument revision.
        document = self.body.document()
        previous_revision = document.revision()
        if self._markdown_stream.code is not None and self._markdown_stream.code_revision != (
                self.body.document(), previous_revision, theme.current()):
            self._markdown_stream.highlighted_until = None
        # In a single large initial fence, setting root padding and finishing
        # the edit can both force a full layout. Measure only the final state.
        batch_layout = (self.role == 'assistant' and len(text) >= 4096 and document.isLayoutEnabled()
                        and (document.isEmpty() or not self._markdown_stream.tail)
                        and ('```' in text or '~~~' in text))
        if batch_layout:
            # Polishing a populated browser later changes its font metrics
            # and schedules a second complete layout on the next event pass.
            self.body.ensurePolished()
            document.setLayoutEnabled(False)
        cursor.beginEditBlock()
        try:
            if self.role == 'assistant':
                labels = self._plain_labels
                if labels is None:
                    labels = self._plain_labels = PlainLabelStream()
                source = labels.render(self._md_text)
                if labels.revision != self._markdown_stream.label_revision:
                    self._markdown_stream.reset_document()
                    self._markdown_stream.label_revision = labels.revision
                    self._code_ranges_scan.clear()
                    self._code_ranges_cache.clear()
                    self._inline_code_prefix_scan = None
                    self._framed_prefix_cache = None
                    self._inline_scan = None
                    self._inline_codes_cache = None
                    self._card_cache = None
            else:
                source = self._md_text
            plain_tail = self._markdown_stream.render(
                source, done=done, live=live, previous_revision=previous_revision,
                force_live_rich=force_live_rich)
            if not plain_tail:
                if len(text) < 4096 or not self._record_native_card():
                    reflow_tables(self.body.document(), self.body.lineWrapColumnOrWidth(), self._body_font())
                self._style_markdown(self._md_start, self._md_end)
                if self._markdown_stream.code is not None or batch_layout:
                    self._pad_code_first_message()
        finally:
            try:
                cursor.endEditBlock()
            finally:
                if batch_layout:
                    document.setLayoutEnabled(True)
                self._in_md_append = False
                if not self._defer_depth and self._body_fit_dirty:
                    fit_deferred = True
        # Only a plain append leaves the entire frozen prefix untouched.
        # External edits, reparses and restyles must miss the viewport cache.
        if (plain_tail and getattr(self.body, '_prefix_revision', None) == previous_revision):
            self.body._prefix_revision = document.revision()
        if fit_deferred:
            self._body_fit_dirty = False
            self._fit_body()
        # Qt advances an end cursor on insertion. Reinstalling it forces a
        # second layout of a long paragraph and also cancels a user's selection.
        visible = self.body.textCursor()
        move_to_end = not plain_tail if visible.hasSelection() else visible.position() != self._md_end
        if move_to_end:
            cursor.setPosition(self._md_end)
            self.body.setTextCursor(cursor)
        if not plain_tail or not self._generating:
            self._refresh_code_overlays()
        # Padding and wrapping can advance the revision after render().
        # Only this exact document state may reuse the coloured prefix.
        if self._markdown_stream.code is not None:
            document = self.body.document()
            self._markdown_stream.code_revision = (document, document.revision(), theme.current())

    _LIST_START_RE = re.compile(r'^([ \t]*)(?:[-*+]|(\d+)[.)])[ \t]+')
    _ATX_HEADING_RE = re.compile(r'^[ \t]{0,3}#{1,6}[ \t]+')
    _BOLD_LINE_RE = re.compile(r'^[ \t]{0,3}(?:\*\*(?:(?!\*\*).)+\*\*|__(?:(?!__).)+__)[ \t]*$')

    @classmethod
    def _with_hard_breaks(cls, text):
        """CommonMark folds a soft break into a space; keep the model's own lines.

        Two trailing spaces are CommonMark's hard-break syntax, which renders as
        a real line break instead of a space. Fenced code (including inside lists
        and blockquotes) keeps its literal text.
        """
        lines = text.split("\n")
        out = []
        fence = None
        continuation = False
        for index, line in enumerate(lines):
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
            following = lines[index + 1] if index + 1 < len(lines) else ""
            if continuation:
                line = out.pop() + line.lstrip()
                continuation = False
            if line.strip() and following.strip():
                cur_list = cls._LIST_START_RE.match(line)
                next_list = cls._LIST_START_RE.match(following)
                if (cur_list and not next_list and following.startswith(' ' * cur_list.end())
                        and not following.startswith(' ' * (cur_list.end() + 4))
                        and not following.lstrip().startswith(('>', '#', '|', '---', '***', '___'))
                        and not _match_nested_fence_opener(following)):
                    # Qt promotes a hard break inside a list to another numbered
                    # item. Keep indented continuation lines in the same block.
                    out.append(line.rstrip() + '\u2028')
                    continuation = True
                elif cur_list and next_list and len(next_list.group(1)) > len(cur_list.group(1)):
                    out.append(line.rstrip())
                    if next_list.group(2) is not None and int(next_list.group(2)) != 1:
                        out.append("")
                elif cls._BOLD_LINE_RE.match(line) and next_list:
                    out.append(line.rstrip())
                    out.append("")
                elif cls._ATX_HEADING_RE.match(line):
                    out.append(line)
                else:
                    out.append(line.rstrip() + "  ")
            else:
                out.append(line)
        return "\n".join(out)

    def _markdown_fragment(self, text, *, highlight=True, with_formats=False, at_start=True):
        return markdown_blocks.markdown_fragment(
            self, text, highlight=highlight, with_formats=with_formats, at_start=at_start,
        )

    def _style_markdown(self, start, end):
        return markdown_blocks.style_markdown(self, start, end)

    def _format_markdown_blocks(self, document, start, end, *, at_start=True, code_ranges=None):
        return markdown_blocks.format_markdown_blocks(
            self, document, start, end, at_start=at_start, code_ranges=code_ranges,
        )

    @staticmethod
    def _important_code_occurrences(text: str) -> set[tuple[str, int]]:
        return inline_code.important_code_occurrences(text)

    def _style_inline_code(self, document, *, important=(), code_ranges=None):
        return inline_code.style_inline_code(self, document, important=important, code_ranges=code_ranges)

    def _relative_link(self, token):
        """相对路径在这个项目里落在哪：命中过就照抄，否掉的过一会儿重问。

        流式渲染每追加一段都会重扫一遍正文，逐个 token 去打盘不行。缓存按
        ``RELATIVE_LINK_TTL`` 过期：这一轮才写出来的产物，两秒内就能变成链接。
        """
        cache = getattr(self, '_link_cache', None)
        if cache is None:
            cache = self._link_cache = {}
        root = getattr(self, 'artifact_root', None)
        if getattr(self, '_link_cache_root', None) != root:
            # 换项目/换根之后旧的落点全失效（正负都算）。
            cache.clear()
            self._link_cache_root = root
        now = time.monotonic()
        entry = cache.get(token)
        if entry is not None:
            ttl = RELATIVE_LINK_TTL if entry[0] is not None else RELATIVE_LINK_TTL * 4.0
            if now - entry[1] < ttl:
                return entry[0]
        if root is None:
            return None
        probe_key = (str(root), token)
        with _PROBE_LOCK:
            probed = _ASYNC_RELATIVE_CACHE.get(probe_key)
        if probed is not None and now - probed[1] < RELATIVE_LINK_TTL:
            if len(cache) > 512:
                cache.clear()
            cache[token] = probed
            return probed[0]
        if getattr(self, '_generating', False):
            deferred = getattr(self, '_deferred_relative_tokens', None)
            if deferred is None:
                deferred = self._deferred_relative_tokens = set()
            is_new = token not in deferred
            deferred.add(token)
            unannotated = getattr(self, '_unannotated_relative_tokens', None)
            if unannotated is None:
                unannotated = self._unannotated_relative_tokens = set()
            unannotated.add(token)
            with _PROBE_LOCK:
                should_start = probe_key not in _INFLIGHT_RELATIVE_PROBES
                if should_start:
                    _INFLIGHT_RELATIVE_PROBES.add(probe_key)
            if should_start:
                host_window = self.window() if hasattr(self, 'window') else None
                cancel_event = getattr(host_window, '_shutdown_event', None) if host_window is not None else None
                QThreadPool.globalInstance().start(_RelativeProbeTask(root, token, cancel_event))
            self._schedule_live_link_poll(reset_retries=is_new)
            return None
        href = relative_file_href(root, token)
        if len(cache) > 512:
            cache.clear()
        cache[token] = (href, now)
        return href

    def _schedule_live_markdown_flush(self, wait_ms: int) -> None:
        timer = getattr(self, '_live_markdown_timer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._flush_deferred_live_markdown)
            self._live_markdown_timer = timer
        if not timer.isActive():
            timer.start(max(16, int(wait_ms)))

    def _cancel_live_markdown_timer(self) -> None:
        timer = getattr(self, '_live_markdown_timer', None)
        if timer is not None and timer.isActive():
            timer.stop()

    def _flush_deferred_live_markdown(self) -> None:
        if (not getattr(self, '_generating', False)
                or getattr(self, '_body', None) is None
                or self._markdown_stream is None
                or not getattr(self._markdown_stream, '_live_rich_deferred', False)):
            return
        with self._stream_frame(), self._render_batch():
            self._append_markdown('', done=False, live=True, force_live_rich=True)

    def _schedule_live_link_poll(self, *, reset_retries: bool = False) -> None:
        if reset_retries:
            self._link_poll_retries = 0
        timer = getattr(self, '_link_probe_timer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(35)
            timer.timeout.connect(self._poll_deferred_links)
            self._link_probe_timer = timer
        if not timer.isActive():
            timer.start()

    def _cancel_live_link_poll(self) -> None:
        timer = getattr(self, '_link_probe_timer', None)
        if timer is not None and timer.isActive():
            timer.stop()

    def _poll_deferred_links(self) -> None:
        if not getattr(self, '_generating', False) or getattr(self, '_body', None) is None:
            return
        deferred = getattr(self, '_deferred_relative_tokens', None)
        if not deferred:
            return
        root = getattr(self, 'artifact_root', None)
        if root is None:
            return
        cache = getattr(self, '_link_cache', None)
        if cache is None:
            cache = self._link_cache = {}
        unannotated = getattr(self, '_unannotated_relative_tokens', None)
        if unannotated is None:
            unannotated = self._unannotated_relative_tokens = set()
        now = time.monotonic()
        still_inflight = False
        need_annotate = False
        for token in list(deferred):
            probe_key = (str(root), token)
            with _PROBE_LOCK:
                probed = _ASYNC_RELATIVE_CACHE.get(probe_key)
                inflight = probe_key in _INFLIGHT_RELATIVE_PROBES
            if probed is not None and now - probed[1] < RELATIVE_LINK_TTL:
                cache[token] = probed
                if probed[0] is not None and token in unannotated:
                    need_annotate = True
                elif probed[0] is None:
                    unannotated.discard(token)
            elif inflight:
                still_inflight = True
        if need_annotate:
            self._annotate_links(self.body.document())
            for token in list(unannotated):
                entry = cache.get(token)
                if entry is not None and now - entry[1] < RELATIVE_LINK_TTL:
                    unannotated.discard(token)
            self._overlay_key = None
            self._refresh_code_overlays()
        if still_inflight:
            retries = getattr(self, '_link_poll_retries', 0) + 1
            self._link_poll_retries = retries
            if retries < 20:
                self._schedule_live_link_poll()

    def _flush_deferred_links(self):
        """Resolve any relative file links deferred during active streaming and re-annotate if valid."""
        self._cancel_live_link_poll()
        deferred = getattr(self, '_deferred_relative_tokens', None)
        unannotated = getattr(self, '_unannotated_relative_tokens', None)
        if not deferred:
            if unannotated:
                unannotated.clear()
            return
        tokens = list(deferred)
        deferred.clear()
        root = getattr(self, 'artifact_root', None)
        cache = getattr(self, '_link_cache', None)
        if cache is None:
            cache = self._link_cache = {}
        found_any = False
        now = time.monotonic()
        for token in tokens:
            entry = cache.get(token)
            if entry is not None and now - entry[1] < RELATIVE_LINK_TTL:
                if entry[0] is not None and (unannotated is None or token in unannotated):
                    found_any = True
                continue
            probe_key = (str(root), token) if root is not None else None
            probed = None
            if probe_key is not None:
                with _PROBE_LOCK:
                    probed = _ASYNC_RELATIVE_CACHE.get(probe_key)
            if probed is not None and now - probed[1] < RELATIVE_LINK_TTL:
                href = probed[0]
            else:
                href = relative_file_href(root, token)
            cache[token] = (href, now)
            if href is not None and (unannotated is None or token in unannotated):
                found_any = True
        if unannotated is not None:
            unannotated.clear()
        if found_any and hasattr(self, 'body'):
            self._annotate_links(self.body.document())

    def _annotate_links(self, document, *, code_ranges=None):
        return chat_links.annotate_links(self, document, code_ranges=code_ranges)

    def _normalize_text_fonts(self, start, end, *, document=None, imported=False):
        return inline_code.normalize_text_fonts(self, start, end, document=document, imported=imported)

    def _apply_inline_code_margins(self, document, start, end, *, code_ranges=None):
        return inline_code.apply_inline_code_margins(self, document, start, end, code_ranges=code_ranges)

    def _record_native_card(self):
        return code_fences.record_native_card(self)

    def _code_block_ranges(self, *, document=None):
        return code_fences.code_block_ranges(self, document=document)

    def _scan_fence_state(self):
        return code_fences.scan_fence_state(self)

    def _fence_blocks(self, *, include_open=False):
        return code_fences.row_fence_blocks(self, include_open=include_open)

    def _fence_contents(self, *, include_open=False):
        return code_fences.fence_contents(self, include_open=include_open)

    def _framed_code_blocks(self, ranges=None):
        return code_fences.framed_code_blocks(self, ranges)

    @staticmethod
    def _match_fence(blocks, used, lines, start):
        return code_fences.match_fence(blocks, used, lines, start)

    def _framed_ranges(self, ranges=None):
        return code_fences.framed_ranges(self, ranges)

    def _pad_stream_card(self, begin, cursor):
        return code_fences.pad_stream_card(self, begin, cursor)

    def _wrap_code_blocks(self, ranges):
        return code_fences.wrap_code_blocks(self, ranges)

    @staticmethod
    def _range_has_card_padding(document, begin, finish) -> bool:
        return code_fences.range_has_card_padding(document, begin, finish)

    @staticmethod
    def _code_lines(document, begin, finish, literal):
        return code_fences.code_lines(document, begin, finish, literal)

    def _highlight_code_blocks(self, ranges, *, document=None, literal=None):
        return code_fences.highlight_code_blocks(self, ranges, document=document, literal=literal)

    def _apply_code_reveal(self, *, focused_button=None, unfocused_button=None):
        return card_overlays.apply_code_reveal(self, focused_button=focused_button, unfocused_button=unfocused_button)

    def _set_hovered_code(self, index):
        return card_overlays.set_hovered_code(self, index)

    def _sync_code_hover(self, point):
        return card_overlays.sync_code_hover(self, point)

    def _sync_code_hover_from_cursor(self):
        return card_overlays.sync_code_hover_from_cursor(self)

    def eventFilter(self, obj, event):
        body = getattr(self, "_body", None)
        if body is None:
            return super().eventFilter(obj, event)
        if obj is body.viewport():
            if event.type() == QEvent.Type.MouseMove:
                self._sync_code_hover(event.position().toPoint())
            elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
                self._set_hovered_code(-1)
        elif obj in self._code_buttons and event.type() in (
            QEvent.Type.Enter, QEvent.Type.Leave,
            QEvent.Type.FocusIn, QEvent.Type.FocusOut,
        ):
            self._sync_code_hover_from_cursor()
            self._apply_code_reveal(
                focused_button=obj if event.type() == QEvent.Type.FocusIn else None,
                unfocused_button=obj if event.type() == QEvent.Type.FocusOut else None,
            )
        return super().eventFilter(obj, event)

    def _pad_code_first_message(self):
        return card_overlays.pad_code_first_message(self)

    def _refresh_code_overlays(self, *_):
        return card_overlays.refresh_code_overlays(self, *_)

    def _copy_code_block(self, button):
        return card_overlays.copy_code_block(self, button)
