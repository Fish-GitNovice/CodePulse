"""History and the active response share one scrolling content flow."""

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Static


class Transcript(VerticalScroll):
    @property
    def allow_vertical_scroll(self) -> bool:
        # Scrolling must stay enabled even with a zero-width scrollbar.
        return self.is_scrollable and not self.disabled

    def compose(self) -> ComposeResult:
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

    def clear(self) -> None:
        """移除全部已定型的消息块，保留流式动态区（恢复会话回放用）。"""
        for block in self.query(".transcript-block"):
            block.remove()

    def write(self, renderable) -> None:
        was_at_end = self.is_vertical_scroll_end
        self.mount(
            Static(renderable, classes="transcript-block", markup=False),
            before=self.query_one("#streaming", Static),
        )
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
