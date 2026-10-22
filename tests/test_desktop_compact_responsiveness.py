"""A slow context summary must leave the desktop responsive and cancellable."""
import asyncio
from copy import deepcopy
import threading

from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest

from codepulse import desktop_loop
from test_desktop_commands import qapp, window, wait_until


def test_summary_wait_keeps_gui_timer_running_and_stop_preserves_history(window, monkeypatch):
    entered, closed = threading.Event(), threading.Event()

    class HeldProvider:
        name = model = "offline"
        context_window = 200_000

        async def stream(self, request):
            entered.set()
            try:
                await asyncio.Event().wait()
                yield  # The stream is intentionally pending until cancelled.
            finally:
                closed.set()

    monkeypatch.setattr(desktop_loop, "new_provider", lambda config: HeldProvider())
    for index in range(20):
        window.conversation.add_user(f"turn-{index}:" + "x" * 6000)
    raw = deepcopy(window.conversation.history)
    pulses = []
    timer = QTimer(window)
    timer.setInterval(5)
    timer.timeout.connect(lambda: pulses.append(True))
    timer.start()
    try:
        window._start_compact()
        assert wait_until(window, entered.is_set)
        assert wait_until(window, lambda: window._turn_stage == "正在压缩上下文")
        before = len(pulses)
        QTest.qWait(60)
        assert len(pulses) > before and window.busy
        assert window.send_controls.currentWidget() is window.stop_button
        window.stop_button.click()
        assert wait_until(window, lambda: not window.busy)
        assert closed.is_set()
        assert window.conversation.history == raw
        assert window.send_controls.currentWidget() is window.send_button
        assert not (window.context_runtime.session_dir / "compactions").exists()
    finally:
        timer.stop()
        if window.busy:
            window.stop()
            wait_until(window, lambda: not window.busy)
