"""History and the active response share one scrolling content flow."""

import time

from rich.text import Text

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.message import Message
from textual.timer import Timer
from textual.widgets import Static

from .typewriter import FRAME_INTERVAL, TypingReply, TypingText
from .view import assistant_block, status_line


class Transcript(VerticalScroll):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # 关闭流式动画：收到即显示，不做逐字揭示（设置 → 对话行为 → 流式动画）。
        self.instant = False
        self.typing_reply: TypingReply | None = None
        self.typing_thinking: TypingText | None = None
        self._typing_widget: Static | None = None
        self._typing_timer: Timer | None = None
        self._animations: dict[TypingReply, Static] = {}
        self._playing: TypingReply | None = None
        self._playback_only = False
        self._playback_frame = -1
        self._playback_frame_char = "⠋"
        self._playback_meta = ""
        self._completion_widgets: list[Static] = []
        self._streaming_widget: Static | None = None

    def _streaming(self) -> Static:
        widget = self._streaming_widget
        if widget is None or not widget.is_attached:
            widget = self.query_one("#streaming", Static)
            self._streaming_widget = widget
        return widget

    def on_mount(self) -> None:
        # One render clock, independent of provider throughput and turn status.
        self._streaming_widget = self.query_one("#streaming", Static)
        self._typing_timer = self.set_interval(FRAME_INTERVAL, self._animate_reply, pause=True)

    def append_reply(self, text: str) -> None:
        if not text:
            return
        if self.typing_reply is None or self.typing_reply.sealed:
            self.typing_reply = TypingReply(instant=self.instant)
            self._typing_widget = self._streaming()
            self._track(self.typing_reply, self._typing_widget)
        self.typing_reply.append(text)

    def _track(self, reply: TypingReply, widget: Static) -> None:
        reply.cursor = False
        self._animations[reply] = widget
        if self._typing_timer is not None:
            self._typing_timer.resume()

    def append_thinking(self, text: str) -> None:
        if not text:
            return
        if self.typing_thinking is None:
            self.typing_thinking = TypingText(thinking=True, instant=self.instant)
            self._track(self.typing_thinking, self._streaming())
        self.typing_thinking.append(text)

    def commit_thinking(self) -> None:
        reply = self.typing_thinking
        if reply is None:
            return
        reply.sealed = True
        self._animations[reply] = self.write(reply)
        self.typing_thinking = None

    def write_animated(self, content: Text) -> Static:
        reply = TypingText(content, instant=self.instant)
        reply.sealed = True
        widget = self.write(reply)
        self._track(reply, widget)
        return widget

    def write_completion(self, content) -> None:
        widget = self.write(content)
        if self._animations:
            widget.display = False
            self._completion_widgets.append(widget)

    def _reveal_completion(self) -> None:
        for widget in self._completion_widgets:
            widget.display = True
        self._completion_widgets.clear()

    def _animate_reply(self) -> None:
        if not self._animations:
            return
        now = time.monotonic()
        # Only one pending block advances per frame. Tool handoffs and the next
        # model response may enqueue more blocks without finishing earlier ones.
        selected = next((reply for reply in self._animations if reply.pending), None)
        if selected is None:
            selected = next((reply for reply in reversed(self._animations) if not reply.sealed), None)
        if selected is not self._playing and selected is not None:
            selected.restart_clock(now - FRAME_INTERVAL)
        self._playing = selected
        changed: set[Static] = set()
        for reply, widget in list(self._animations.items()):
            if reply is selected:
                if reply.advance(now):
                    changed.add(widget)
            elif reply.cursor:
                reply.cursor = False
                changed.add(widget)
            if reply.finished:
                changed.add(widget)
                del self._animations[reply]
                if reply is self.typing_reply:
                    self.typing_reply = None
                    self._typing_widget = None
        was_at_end = self.is_vertical_scroll_end
        if not self._animations:
            self._reveal_completion()
        for widget in changed:
            widget.update(widget.content)
        if changed:
            self._follow(was_at_end)
        if not self._animations and self._typing_timer is not None:
            self._typing_timer.pause()
        if self._playback_only:
            if not self._animations:
                self._playback_only = False
                self._playback_meta = ""
                self.update_stream()
            elif int(now * 10) != self._playback_frame:
                self._playback_frame = int(now * 10)
                frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
                if self._playback_frame_char in frames:
                    self._playback_frame_char = frames[(frames.index(self._playback_frame_char) + 1) % len(frames)]
                else:
                    self._playback_frame_char = frames[self._playback_frame % len(frames)]
                self.update_stream(status_line(
                    self._playback_frame_char, "Writing", meta=self._playback_meta,
                    indent=2, muted=True,
                ))

    def end_stream(self, *, frame: str | None = None, meta: str | None = None) -> None:
        """Keep visible feedback until presentation, as well as I/O, is done."""
        if frame is not None:
            self._playback_frame_char = frame
        if meta is not None:
            self._playback_meta = meta
        self._playback_only = bool(self._animations)
        if self._playback_only:
            self.update_stream(
                status_line(
                    self._playback_frame_char, "Writing", meta=self._playback_meta,
                    indent=2, muted=True,
                )
            )
        else:
            self._playback_meta = ""
            self.update_stream(None)

    def begin_stream(self) -> None:
        """An automatic follow-up keeps earlier queued output, without its footer."""
        self._playback_only = False
        self._playback_meta = ""

    def discard_animation(self, renderable) -> None:
        """Retire a hidden widget's pending animation so the queue never stalls."""
        if not isinstance(renderable, TypingReply):
            return
        if renderable in self._animations:
            renderable.finish()
            del self._animations[renderable]
            if self._playing is renderable:
                self._playing = None
            if renderable is self.typing_reply:
                self.typing_reply = None
                self._typing_widget = None
            if not self._animations:
                self._reveal_completion()
                if self._typing_timer is not None:
                    self._typing_timer.pause()
                if self._playback_only:
                    self._playback_only = False
                    self._playback_meta = ""
                    self.update_stream()

    def reset_typing(self) -> None:
        """Discard an active attempt (retry/reset) and its animation clock."""
        if self.typing_reply is not None:
            self._animations.pop(self.typing_reply, None)
        if not self._animations and self._typing_timer is not None:
            self._typing_timer.pause()
        self.typing_reply = None
        self._typing_widget = None

    def finish_typing(self) -> None:
        """Explicitly flush on cancellation/new submission, never tool handoff."""
        was_at_end = self.is_vertical_scroll_end
        was_playing = self._playback_only
        widgets = set(self._animations.values())
        for reply in self._animations:
            reply.finish()
        for widget in widgets:
            widget.update(widget.content)
        self._reveal_completion()
        if widgets:
            self._follow(was_at_end)
        self.cancel_typing()
        if was_playing:
            self.update_stream()

    def cancel_typing(self) -> None:
        if self._typing_timer is not None:
            self._typing_timer.pause()
        self._animations.clear()
        self._completion_widgets.clear()
        self._playing = None
        self._playback_only = False
        self.typing_reply = None
        self.typing_thinking = None
        self._typing_widget = None

    def commit_reply(self, text: str, *, animate: bool = True,
                     frame: str | None = None, meta: str | None = None) -> None:
        """Move the presentation to history without blocking stream completion."""
        reply = self.typing_reply
        if frame is not None:
            self._playback_frame_char = frame
        if meta is not None:
            self._playback_meta = meta
        if reply is None:
            self.update_stream()
            self.write(assistant_block(text))
            return
        reply.sealed = True
        if not animate or not reply.pending:
            reply.finish()
        self._typing_widget = self.write(reply)
        self._animations[reply] = self._typing_widget
        if reply.finished:
            self.reset_typing()
        if animate and self._animations:
            self.update_stream(status_line(
                self._playback_frame_char, "Writing", meta=self._playback_meta,
                indent=2, muted=True,
            ))
        else:
            self.update_stream()

    class LoadEarlierRequested(Message):
        """The reader asked for the page that precedes the current first record.

        Mirrors the desktop transcript's ``loadEarlierRequested`` signal: the
        widget only announces the intent, the app decides how much history the
        next page holds.
        """

    @property
    def allow_vertical_scroll(self) -> bool:
        # Scrolling must stay enabled even with a zero-width scrollbar.
        return self.is_scrollable and not self.disabled

    def compose(self) -> ComposeResult:
        yield Static(id="earlier")
        yield Static(id="streaming", markup=False)

    def _follow(self, was_at_end: bool) -> None:
        if was_at_end:
            self.call_after_refresh(self._follow_after_refresh, self.scroll_y)

    def _follow_after_refresh(self, anchor: int) -> None:
        """回调落地时再确认一次用户仍停在底部。

        `call_after_refresh` 只是把回调排到下次刷新之后，从排队到落地之间用户完全
        可能已经手动上滚。那时若照旧滚到底，不只是这一次被拽回去——`scroll_y` 回到
        末端会让 `is_vertical_scroll_end` 重新变真，后续每次流式更新都会再次自动
        跟随，用户的上滚等于永久失效。内容只会变长、滚动位置不会自己上移，所以
        「落地时的位置比排队时更靠上」就只可能是用户手动上滚。
        """
        if self.scroll_y < anchor and not self.is_vertical_scroll_end:
            return
        self.scroll_end(animate=False, immediate=True, x_axis=False)

    def set_earlier_count(self, count: int) -> None:
        """Show "还有 N 条更早的记录" above the transcript, or hide the affordance."""
        try:
            marker = self.query_one("#earlier", Static)
        except Exception:
            return
        if count > 0:
            from .view import earlier_block

            marker.display = True
            marker.update(earlier_block(count))
        else:
            marker.display = False
            marker.update("")

    def on_click(self, event) -> None:
        # Aliasing the marker makes the whole row clickable without a button
        # widget, which keeps the flow visually identical to a normal block.
        if getattr(event.widget, "id", None) == "earlier":
            marker = self.query_one("#earlier", Static)
            if marker.display:
                self.post_message(self.LoadEarlierRequested())

    def clear(self) -> None:
        """移除全部已定型的消息块，保留流式动态区（恢复会话回放用）。"""
        self.cancel_typing()
        for block in self.query(".transcript-block"):
            block.remove()
        self.set_earlier_count(0)

    def write(self, renderable) -> Static:
        was_at_end = self.is_vertical_scroll_end
        widget = Static(renderable, classes="transcript-block", markup=False)
        self.mount(
            widget,
            before=self._streaming(),
        )
        self._follow(was_at_end)
        return widget

    def write_many(self, renderables) -> None:
        """Mount one restored page without following every single block.

        `write` decides "did the reader stay at the bottom?" per block, which is
        pointless during a restore: the page is appended in one batch and the
        follow decision is the same for all of them. More importantly, skipping
        the per-block `call_after_refresh` keeps a large page from queueing
        dozens of redundant scroll callbacks that each re-run after the next
        layout pass.
        """
        widgets = [Static(renderable, classes="transcript-block", markup=False) for renderable in renderables]
        if not widgets:
            return
        was_at_end = self.is_vertical_scroll_end
        self.mount_all(widgets, before=self._streaming())
        self._follow(was_at_end)

    def prepend_many(self, renderables, *, before) -> None:
        widgets = [Static(renderable, classes="transcript-block", markup=False) for renderable in renderables]
        if widgets:
            self.mount_all(widgets, before=before)

    def mount_prompt(self, widget) -> None:
        """把交互组件（如权限确认条）挂到流式区上方，同样跟随滚动。"""
        was_at_end = self.is_vertical_scroll_end
        self.mount(widget, before=self._streaming())
        self._follow(was_at_end)

    def update_stream(self, renderable=None) -> None:
        was_at_end = self.is_vertical_scroll_end
        active = self._streaming()
        active.display = renderable is not None
        active.update(renderable if renderable is not None else "")
        self._follow(was_at_end)
