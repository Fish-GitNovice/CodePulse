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

    def _has_live_web_preview(self) -> bool:
        cached = getattr(self, "_live_web_cache", None)
        if cached is not None and self.timer.isActive():
            return cached
        win = self.view.window() if hasattr(self.view, "window") else None
        ws = getattr(win, "file_workspace", None) if win is not None else None
        if ws is None:
            return False
        preview = getattr(ws, "_html_preview_page", None)
        if preview is not None and preview.isVisible() and not getattr(preview, "_unloaded", True):
            return True
        for browser in getattr(ws, "_browser_pages", ()) or ():
            if browser is not None and browser.isVisible() and getattr(browser, "view", None) is not None:
                return True
        return False

    def _frame_interval(self) -> int:
        # When a live HTML/browser preview is visible in the same window, cap transcript
        # wheel ticks to ~60Hz (16ms) so Chromium rAF swaps can interleave cleanly
        # instead of getting starved by 120Hz (8ms) paints. Track only actual
        # tick overshoot above the scheduled interval so a single transient stall
        # never ratchets the timer permanently to 28ms.
        base = super()._frame_interval()
        if self._has_live_web_preview():
            floor = max(16, base)
            overshoot = getattr(self, "_overshoot_ema_ms", 0.0)
            if overshoot > 6.0:
                return min(22, floor + round(overshoot * 0.5))
            return floor
        return base

    def advance(self):
        now = monotonic()
        prev = getattr(self, "_last_tick_at", 0.0)
        if prev > 0.0 and self.timer.isActive():
            dt_ms = (now - prev) * 1000.0
            scheduled = float(max(8, self.timer.interval()))
            if 4.0 < dt_ms < 120.0:
                excess = max(0.0, dt_ms - scheduled)
                prev_ema = getattr(self, "_overshoot_ema_ms", 0.0)
                self._overshoot_ema_ms = prev_ema * 0.65 + excess * 0.35
        self._last_tick_at = now
        super().advance()
        if self.timer.isActive():
            interval = self._frame_interval()
            if self.timer.interval() != interval:
                self.timer.setInterval(interval)

    def stop(self):
        self._last_tick_at = 0.0
        self._overshoot_ema_ms = 0.0
        self._live_web_cache = None
        super().stop()

    def _before_start(self):
        self._live_web_cache = None
        self._live_web_cache = self._has_live_web_preview()
        # Only upward scrolling intends to leave bottom-follow mode. Scrolling
        # downward near the bottom while streaming must not turn follow_bottom
        # off and let the next stream frame cancel the downward motion.
        if self.target < self.start:
            self.view.follow_bottom = False
            self.view._scroll_timer.stop()


def __getattr__(name: str):
    if name in {"_SCROLL_GC_HOLDERS", "_SCROLL_GC_PRIOR_ENABLED"}:
        return getattr(_smooth_scroll, name)
    raise AttributeError(name)
