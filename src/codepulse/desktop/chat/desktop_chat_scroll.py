"""Short wheel easing for chat; drag, keyboard and touchpad input remain direct."""
from __future__ import annotations

from time import monotonic

from codepulse.desktop.theme import desktop_smooth_scroll as _smooth_scroll
from codepulse.desktop.theme.desktop_smooth_scroll import (
    MAX_GC_HOLD_SECONDS as MAX_GC_HOLD_SECONDS,
    SmoothWheelScroll as SmoothWheelScroll,
    _acquire_scroll_gc_hold as _acquire_scroll_gc_hold,
    _prune_expired_scroll_gc_holds as _prune_expired_scroll_gc_holds,
    _release_scroll_gc_hold as _release_scroll_gc_hold,
)


class TranscriptWheelScroll(SmoothWheelScroll):
    """Short wheel easing for chat; drag, keyboard and touchpad input remain direct."""

    def _frame_interval(self) -> int:
        # When a live HTML preview is visible in the same window, cap transcript
        # wheel ticks to ~60Hz (16-28ms) so Chromium rAF swaps can interleave
        # cleanly instead of getting starved by 120Hz (8ms) full-viewport paints.
        base = super()._frame_interval()
        win = self.view.window() if hasattr(self.view, "window") else None
        ws = getattr(win, "file_workspace", None) if win is not None else None
        preview = getattr(ws, "_html_preview_page", None) if ws is not None else None
        if preview is not None and preview.isVisible() and not getattr(preview, "_unloaded", True):
            view = getattr(preview, "view", None)
            if view is not None and getattr(view, "_scroll_raf_paused", False):
                return base
            ema = getattr(self, "_cycle_ema_ms", 0.0)
            if ema > 20.0:
                return min(28, max(16, base, round(ema)))
            return max(16, base)
        return base

    def advance(self):
        now = monotonic()
        prev = getattr(self, "_last_tick_at", 0.0)
        if prev > 0.0 and self.timer.isActive():
            dt_ms = (now - prev) * 1000.0
            if 4.0 < dt_ms < 120.0:
                prev_ema = getattr(self, "_cycle_ema_ms", 0.0)
                self._cycle_ema_ms = dt_ms if prev_ema <= 0.0 else (prev_ema * 0.7 + dt_ms * 0.3)
        self._last_tick_at = now
        super().advance()
        if self.timer.isActive():
            interval = self._frame_interval()
            if self.timer.interval() != interval:
                self.timer.setInterval(interval)

    def stop(self):
        self._last_tick_at = 0.0
        self._cycle_ema_ms = 0.0
        super().stop()

    def _before_start(self):
        # Only upward scrolling intends to leave bottom-follow mode. Scrolling
        # downward near the bottom while streaming must not turn follow_bottom
        # off and let the next stream frame cancel the downward motion.
        if self.target < self.start:
            self.view.follow_bottom = False
            self.view._scroll_timer.stop()
        pause_hook = getattr(self.view, "_begin_scroll_preview_hold", None)
        if callable(pause_hook):
            pause_hook()


def __getattr__(name: str):
    if name in {"_SCROLL_GC_HOLDERS", "_SCROLL_GC_PRIOR_ENABLED"}:
        return getattr(_smooth_scroll, name)
    raise AttributeError(name)
