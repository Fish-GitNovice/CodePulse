"""A slow context summary must leave the desktop responsive and cancellable."""
import asyncio
from copy import deepcopy
import threading

from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest

from codepulse.desktop.shell import desktop_loop
from codepulse.llm import StreamEnd, TextDelta
from test_desktop_commands import qapp, window, wait_until  # noqa: F401
from test_desktop_commands import wait_until


def test_slow_checkpoint_does_not_block_gui_timer_or_outlive_turn(window, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    history = window.file_history
    original = history.make_snapshot
    def held(*args):
        entered.set()
        assert release.wait(5)
        original(*args)

    class Provider:
        name = model = "offline"
        context_window = 200000
        async def stream(self, request):
            yield TextDelta("done")
            yield StreamEnd()

    monkeypatch.setattr(history, "make_snapshot", held)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda config: Provider())
    pulses = []
    timer = QTimer(window)
    timer.setInterval(5)
    timer.timeout.connect(lambda: pulses.append(True))
    timer.start()
    try:
        window.input.setPlainText("save checkpoint")
        window.send()
        assert wait_until(window, entered.is_set)
        before = len(pulses)
        QTest.qWait(60)
        assert len(pulses) > before and window.busy
        window.stop()
        QTest.qWait(30)
        assert window.busy  # Cancellation must wait for the checkpoint worker.
        release.set()
        assert wait_until(window, lambda: not window.busy)
        assert len(history.snapshots) == 1
    finally:
        release.set()
        timer.stop()
        if window.busy:
            window.stop()
            wait_until(window, lambda: not window.busy)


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
