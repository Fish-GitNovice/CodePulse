"""A presentation-only clock for streamed replies; never delays agent events."""

from __future__ import annotations

import time
import unicodedata

from rich.text import Text

from ..terminal_text import strip_terminal_escapes
from .view import DIM, FAINT, assistant_block, thinking_block


FRAME_INTERVAL = 1 / 30
CHARACTERS_PER_SECOND = 36
BURST_SECONDS = 4.0
# 关闭流式动画时的揭示速率：足够大，一帧就把已收到的内容全部铺出来。
INSTANT_CHARACTERS_PER_SECOND = 1_000_000


def _extends_character(char: str) -> bool:
    code = ord(char)
    return (
        unicodedata.category(char).startswith("M")
        or 0xFE00 <= code <= 0xFE0F
        or 0x1F3FB <= code <= 0x1F3FF
        or 0xE0020 <= code <= 0xE007F
    )


def _character_end(text: str, end: int) -> int:
    """Don't reveal half a combining sequence, emoji join, flag or CRLF."""
    while 0 < end < len(text):
        previous, following = text[end - 1], text[end]
        if _extends_character(following) or following == "\u200d" or previous == "\u200d":
            end += 1
        elif previous == "\r" and following == "\n":
            end += 1
        elif 0x1F1E6 <= ord(previous) <= 0x1F1FF and 0x1F1E6 <= ord(following) <= 0x1F1FF:
            start = end - 1
            while start > 0 and 0x1F1E6 <= ord(text[start - 1]) <= 0x1F1FF:
                start -= 1
            if (end - start) % 2:
                end += 1
            else:
                break
        else:
            break
    return end


class TypingReply:
    """Rich renderable with full received text and a separate visible prefix.

    Live frames use literal Text (including incomplete Markdown/code fences).
    A sealed, fully revealed reply builds its final Markdown renderable once.
    """

    def __init__(self, *, instant: bool = False) -> None:
        self.text = ""
        self.visible = 0
        self.sealed = False
        self.cursor = True
        self._last_at = time.monotonic()
        self._credit = 0.0
        self._final = None
        self._cached_key: tuple[int, bool, bool] | None = None
        self._cached_renderable = None
        self._cached_text_vis = 0
        self._cached_body: Text | None = None
        self._grid_table = None
        # instant：关闭流式动画。文本仍然完整保存在 ``text`` 里，只是不再逐字
        # 揭示——收到多少就显示多少，行为与"关掉打字机效果"的预期一致。
        self.characters_per_second = (
            INSTANT_CHARACTERS_PER_SECOND if instant else CHARACTERS_PER_SECOND
        )
        self.burst_seconds = BURST_SECONDS

    @property
    def pending(self) -> bool:
        return self.visible < len(self.text)

    @property
    def finished(self) -> bool:
        return self.sealed and not self.pending

    def append(self, text: str) -> None:
        if not text:
            return
        if not self.pending:
            # Network idle time must not buy an instantaneous burst of letters.
            self._last_at = time.monotonic()
            self._credit = 0.0
        self.text += text

    def advance(self, now: float) -> bool:
        before = (self.visible, self.cursor)
        delta = min(0.1, max(0.0, now - self._last_at))
        self._last_at = now
        if self.pending:
            rate = max(self.characters_per_second, len(self.text) / self.burst_seconds)
            self._credit += delta * rate
            count = int(self._credit)
            self._credit -= count
            if count:
                self.visible = _character_end(self.text, min(len(self.text), self.visible + count))
            if not self.pending:
                self._credit = 0.0
        self.cursor = self.pending or (not self.sealed and int(now * 2) % 2 == 0)
        return before != (self.visible, self.cursor)

    def finish(self) -> None:
        self.visible = len(self.text)
        self.sealed = True
        self.cursor = False

    def restart_clock(self, now: float) -> None:
        """Queued output starts with a fresh frame budget, never idle credit."""
        self._last_at = now
        self._credit = 0.0

    def __rich_console__(self, console, options):
        if self.finished:
            if self._final is None:
                self._final = assistant_block(self.text)
            yield self._final
            return
        key = (self.visible, self.cursor, self.finished)
        if self._cached_key == key and self._cached_renderable is not None:
            yield self._cached_renderable
            return
        # Same two-column geometry as assistant_block. The cursor is styled
        # separately and never enters the received text or saved conversation.
        from rich.table import Table

        if self._cached_body is None or self.visible < self._cached_text_vis:
            self._cached_body = Text(strip_terminal_escapes(self.text[:self.visible]))
            self._cached_text_vis = self.visible
        elif self.visible > self._cached_text_vis:
            self._cached_body.append(strip_terminal_escapes(self.text[self._cached_text_vis:self.visible]))
            self._cached_text_vis = self.visible
        body = self._cached_body.copy()
        body.append("▍" if self.cursor else " ", style=DIM)
        block = self._grid_table
        if block is None:
            block = Table.grid(padding=(0, 0))
            block.add_column(width=2, no_wrap=True)
            block.add_column(ratio=1, overflow="fold")
            block.add_row(Text(""), body)
            self._grid_table = block
        else:
            block.columns[1]._cells[0] = body
        self._cached_key = key
        self._cached_renderable = block
        yield block


class TypingText(TypingReply):
    """Preserve styled tool summaries, or indent live reasoning, while typing."""

    def __init__(self, content: Text | None = None, *, thinking: bool = False,
                 instant: bool = False) -> None:
        super().__init__(instant=instant)
        self.thinking = thinking
        self.content = content if content is not None else Text(style=DIM)
        if content is not None:
            # Dense JSON/tool summaries should take a few small frames, without
            # making the eventual answer wait behind many seconds of metadata.
            self.characters_per_second = (
                INSTANT_CHARACTERS_PER_SECOND if instant else 180
            )
            self.burst_seconds = 1.0
            self.append(content.plain)

    def finish(self) -> None:
        super().finish()
        if self.thinking:
            self._cached_body = thinking_block(self.text)
            self._cached_text_vis = self.visible
        self._cached_key = None
        self._cached_renderable = None

    def __rich_console__(self, console, options):
        key = (self.visible, self.cursor, self.finished)
        if self._cached_key == key and self._cached_renderable is not None:
            yield self._cached_renderable
            return
        if self.thinking:
            if self.finished:
                self._cached_body = thinking_block(self.text)
                self._cached_text_vis = self.visible
            elif (self._cached_body is None or self.visible < self._cached_text_vis
                    or self._cached_text_vis == 0 or not self.text[:self._cached_text_vis].strip()):
                self._cached_body = thinking_block(self.text[:self.visible])
                self._cached_text_vis = self.visible
            elif self.visible > self._cached_text_vis:
                delta = self.text[self._cached_text_vis:self.visible]
                prev_char = self.text[self._cached_text_vis - 1]
                if not delta.strip() or delta.endswith(("\r", "\n", " ", "\t")) or prev_char in ("\r", "\n", " ", "\t"):
                    self._cached_body = thinking_block(self.text[:self.visible])
                else:
                    body_text = self._cached_body
                    if body_text.plain.endswith("\n"):
                        body_text = body_text[:-1]
                    indented = strip_terminal_escapes(delta).replace("\n", "\n  ")
                    body_text.append(indented + "\n", style=FAINT)
                    self._cached_body = body_text
                self._cached_text_vis = self.visible
            body = self._cached_body.copy()
            if not self.finished:
                body = body[:-1] if body.plain.endswith("\n") else Text("  ※ 思考过程\n  ", style=FAINT)
                body.append("▍" if self.cursor else " ", style=FAINT)
                body.append("\n")
        else:
            body = self.content[:self.visible]
            if not self.finished:
                body.append("▍" if self.cursor else " ", style=DIM)
        self._cached_key = key
        self._cached_renderable = body
        yield body
