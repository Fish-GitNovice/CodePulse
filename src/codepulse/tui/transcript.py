"""History and the active response share one scrolling content flow."""

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.message import Message
from textual.widgets import Static


class Transcript(VerticalScroll):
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
        if self.scroll_y < anchor:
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
        if getattr(event.widget, "id", None) == "earlier" and self.query("#earlier"):
            marker = self.query_one("#earlier", Static)
            if marker.display:
                self.post_message(self.LoadEarlierRequested())

    def clear(self) -> None:
        """移除全部已定型的消息块，保留流式动态区（恢复会话回放用）。"""
        for block in self.query(".transcript-block"):
            block.remove()
        self.set_earlier_count(0)

    def write(self, renderable) -> None:
        was_at_end = self.is_vertical_scroll_end
        self.mount(
            Static(renderable, classes="transcript-block", markup=False),
            before=self.query_one("#streaming", Static),
        )
        self._follow(was_at_end)

    def write_many(self, renderables) -> None:
        """Mount one restored page without following every single block.

        `write` decides "did the reader stay at the bottom?" per block, which is
        pointless during a restore: the page is appended in one batch and the
        follow decision is the same for all of them. More importantly, skipping
        the per-block `call_after_refresh` keeps a large page from queueing
        dozens of redundant scroll callbacks that each re-run after the next
        layout pass.
        """
        was_at_end = self.is_vertical_scroll_end
        streaming = self.query_one("#streaming", Static)
        for renderable in renderables:
            self.mount(Static(renderable, classes="transcript-block", markup=False), before=streaming)
        self._follow(was_at_end)

    def mount_prompt(self, widget) -> None:
        """把交互组件（如权限确认条）挂到流式区上方，同样跟随滚动。"""
        was_at_end = self.is_vertical_scroll_end
        self.mount(widget, before=self.query_one("#streaming", Static))
        self._follow(was_at_end)

    def update_stream(self, renderable=None) -> None:
        was_at_end = self.is_vertical_scroll_end
        active = self.query_one("#streaming", Static)
        active.display = renderable is not None
        active.update(renderable if renderable is not None else "")
        self._follow(was_at_end)
