"""Real subprocess coverage: blocked host, handoff, failure and cancellation."""
import time
import os
from pathlib import Path
import sys

import pytest
from PySide6.QtCore import QProcess, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.shell.desktop_startup_process import IndependentWallpaperReveal


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait_until(predicate, timeout=16000):
    deadline = time.monotonic() + timeout / 1000
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(30)
    assert predicate()


def renderer(**kwargs):
    splash = IndependentWallpaperReveal(**kwargs)
    env = splash._process.processEnvironment()
    env.insert("QT_QPA_PLATFORM", "offscreen")
    splash._process.setProcessEnvironment(env)
    return splash


@pytest.mark.parametrize("windowed_python", [False, pytest.param(True, marks=pytest.mark.skipif(
    os.name != "nt", reason="Windows shortcut interpreter"))])
def test_animation_keeps_advancing_while_host_gui_is_blocked_then_exits(app, monkeypatch, windowed_python):
    if windowed_python:
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.exists():
            pytest.skip("No windowed interpreter installed")
        monkeypatch.setattr(sys, "executable", str(pythonw))
    splash = renderer()
    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    calls = []

    def build():
        began = time.monotonic()
        time.sleep(2.5)  # deliberately no host event processing
        calls.append((began, time.monotonic()))
        splash.finish(window)

    try:
        splash.when_ready(build)
        splash.show()
        wait_until(lambda: splash._done)
        assert not splash._failed, splash._diagnostic.decode(errors="replace")
        assert len(calls) == 1 and window.isVisible()
        during = [sample for sample in splash.samples if calls[0][0] <= sample["clock"] <= calls[0][1]]
        assert len(during) >= 10
        assert any(0 < sample["entrance"] < 1 for sample in during)
        assert max(sample["video_ms"] for sample in during) > 1600
        assert max(b["clock"] - a["clock"] for a, b in zip(during, during[1:])) < 1.5
        wait_until(lambda: splash._process.state() == QProcess.ProcessState.NotRunning, 3000)
        assert splash._process.exitCode() == 0
    finally:
        window.close()
        splash.close()
        splash._shutdown()


def test_renderer_import_failure_still_opens_main_once(app):
    splash = renderer(worker_module="codepulse.missing_startup_worker")
    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    calls = []

    def build():
        calls.append(True)
        splash.finish(window)

    try:
        splash.show()
        wait_until(lambda: splash._failed, 5000)
        splash.when_ready(build)  # late registration must not lose the launch
        wait_until(lambda: splash._done, 3000)
        assert calls == [True] and window.isVisible()
        splash._fallback()
        assert calls == [True]
    finally:
        window.close()
        splash.close()
        splash._shutdown()


def test_cancel_during_startup_does_not_build_or_leave_a_process(app):
    splash = renderer()
    calls = []
    splash.when_ready(lambda: calls.append(True))
    splash.show()
    splash.close()
    try:
        wait_until(lambda: splash._process.state() == QProcess.ProcessState.NotRunning, 4000)
        assert not calls
    finally:
        splash._shutdown()


def test_decoder_exit_before_color_recovers_the_deferred_wallpaper(app):
    from codepulse.desktop.theme.desktop_wallpaper_motion import WallpaperMotion
    from codepulse.desktop.theme.desktop_wallpaper_reveal import REVEAL_POSTER

    splash = renderer()
    windows = []

    def build():
        window = QWidget()
        windows.append(window)
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window._wallpaper_effects_active = True
        window.background_image_path = str(REVEAL_POSTER)
        window._wallpaper_motion = WallpaperMotion(window)
        assert window._wallpaper_motion._player.source().isEmpty()
        splash.finish(window)
        splash._process.kill()

    try:
        splash.when_ready(build)
        splash.show()
        wait_until(lambda: splash._done)
        assert splash._failed and windows[0].isVisible()
        motion = windows[0]._wallpaper_motion
        wait_until(lambda: motion._player.position() > 6700)
        assert motion._stream is None and motion._active
    finally:
        for window in windows:
            window.close()
        splash.close()
        splash._shutdown()


def test_startup_pauses_before_cold_frame_readback(app, monkeypatch):
    from types import SimpleNamespace
    from codepulse.desktop.shell.desktop_startup_worker import StartupRenderer
    from codepulse.desktop.theme.desktop_wallpaper_reveal import REVEAL_START_MS, WallpaperReveal

    splash = StartupRenderer()
    events = []
    real_player = splash._player

    def convert(self, frame):
        events.append("readback")
        self._awaiting_first_frame = False

    try:
        splash._player = SimpleNamespace(pause=lambda: events.append("pause"))
        monkeypatch.setattr(WallpaperReveal, "_frame", convert)
        monkeypatch.setattr(splash, "show", lambda: None)
        frame = SimpleNamespace(isValid=lambda: True, startTime=lambda: REVEAL_START_MS * 1000)
        splash._frame(frame)
        assert events[:2] == ["pause", "readback"]
        assert splash._prepared
        splash._frame(frame)
        assert events.count("readback") == 1, "Hold the warmed frame until drawing finishes"
    finally:
        splash._player = real_player
        splash._done = True
        splash._report.stop()
        splash.close()


def test_delayed_main_handoff_survives_the_first_video_loop(app):
    from codepulse.desktop.theme.desktop_wallpaper_motion import WallpaperMotion
    from codepulse.desktop.theme.desktop_wallpaper_reveal import LOOP_START_MS, REVEAL_POSTER

    splash = renderer()
    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window._wallpaper_effects_active = True
    window.background_image_path = str(REVEAL_POSTER)
    motion = window._wallpaper_motion = WallpaperMotion(window)
    presented = []
    motion.framePresented.connect(presented.append)

    def build():
        time.sleep(17)  # renderer must wrap while the host is still constructing
        splash.finish(window)

    try:
        splash.when_ready(build)
        splash.show()
        wait_until(lambda: splash._done, 24000)
        assert not splash._failed, splash._diagnostic.decode(errors="replace")
        assert presented and min(presented) >= LOOP_START_MS
        positions = [sample["video_ms"] for sample in splash.samples]
        assert any(b < a for a, b in zip(positions, positions[1:])), "Exercise a real renderer loop"
        before = len(presented)
        wait_until(lambda: len(presented) >= before + 3, 3000)
        assert splash._process.state() == QProcess.ProcessState.Running
        assert motion._stream is splash and motion._player.source().isEmpty()
    finally:
        window.close()
        splash.close()
        splash._shutdown()


def test_oversized_frames_fall_back_once_without_repeating_failures(app, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.shell import desktop_startup_worker as worker_module
    from codepulse.desktop.shell.desktop_startup_worker import StartupRenderer
    from codepulse.desktop.theme.desktop_wallpaper_reveal import REVEAL_START_MS, WallpaperReveal

    splash = StartupRenderer()
    events = []
    try:
        monkeypatch.setattr(worker_module, "send",
                            lambda event, **values: events.append(event))
        monkeypatch.setattr(splash, "_channel",
                            SimpleNamespace(publish=lambda *_args: False))
        monkeypatch.setattr(splash, "_player", SimpleNamespace(pause=lambda: None))
        monkeypatch.setattr(splash, "show", lambda: None)

        def convert(self, _frame):
            self._awaiting_first_frame = False
            self._image = QImage(19, 11, QImage.Format.Format_RGB32)
            self._image.fill(QColor(len(events) * 20 + 40, 8, 9))
            self._frame_position = REVEAL_START_MS

        monkeypatch.setattr(WallpaperReveal, "_frame", convert)
        frame = SimpleNamespace(isValid=lambda: True,
                                startTime=lambda: REVEAL_START_MS * 1000)
        splash._frame(frame)
        splash._frame(frame)
        # The host must be told once, so it switches to its own decoder instead
        # of waiting out the whole handoff watchdog.
        assert events.count("failed") == 1
        assert splash._oversize
    finally:
        splash._done = True
        splash._report.stop()
        splash.close()


def test_finished_handoff_returns_visibility_control_to_the_main_window(app):
    splash = renderer()
    try:
        splash._motion = None
        assert not splash._renderer_released
        splash._finish_handoff()
        assert splash._done and splash._renderer_released
        splash.set_stream_playing(False)
        assert splash._stream_playing is False
    finally:
        splash.close()
        splash._shutdown()


@pytest.mark.parametrize("exit_during_fade", [None, "close", "disable"])
def test_native_startup_hands_off_to_one_decoder_after_cold_readback(app, monkeypatch, exit_during_fade):
    from codepulse.desktop.theme.desktop_wallpaper_motion import WallpaperMotion
    from codepulse.desktop.theme.desktop_wallpaper_reveal import REVEAL_POSTER, WallpaperContinuation

    splash = renderer()
    window = QWidget()
    window.resize(640, 410)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window._wallpaper_effects_active = True
    window.background_image_path = str(REVEAL_POSTER)
    motion = window._wallpaper_motion = WallpaperMotion(window)
    real_paint = WallpaperContinuation._paint_surface
    warmed = []

    def cold_readback(self, surface):
        if not warmed:
            warmed.append(True)
            time.sleep(.4)  # the real first GPU readback can block this long
        return real_paint(self, surface)

    monkeypatch.setattr(WallpaperContinuation, "_paint_surface", cold_readback)
    splash.when_ready(lambda: splash.finish(window))
    alphas = []
    try:
        splash.show()
        wait_until(lambda: splash._renderer_released)
        assert warmed
        # Fresh shared frames bound the wait; no second decoder/seek chase.
        assert time.monotonic() - splash._color["clock"] < 2.5
        assert motion._stream is splash and motion._player.source().isEmpty()
        continuation = splash._continuation
        assert continuation._player is motion._player
        assert continuation._sink is motion._sink
        if exit_during_fade:
            wait_until(lambda: 0 < continuation._alpha < 1)
            if exit_during_fade == "close":
                window.close()
            else:
                window._wallpaper_effects_active = False
                motion.sync_source()
                splash._complete()  # settings' disable-reveal contract
            wait_until(lambda: splash._process.state() == QProcess.ProcessState.NotRunning, 3000)
            assert continuation._done and not continuation._timer.isActive()
            assert not motion._active
            assert motion._closed == (exit_during_fade == "close")
            assert not splash._pinned
            return
        while not splash._done:
            QTest.qWait(30)
            alphas.append(continuation._alpha)
            if 0 < continuation._alpha < 1:
                # The fade uses the worker's existing composed image, without
                # another readback, grading pass or asynchronous composition.
                assert continuation._pixmap.cacheKey() == window._background_scaled.cacheKey()
        assert any(0 < alpha < 1 for alpha in alphas)
        assert all(b <= a for a, b in zip(alphas, alphas[1:]))
        assert all(sample["alpha"] == 1 for sample in splash.samples)
        assert not motion._revealing
        before = motion._presented_position
        wait_until(lambda: motion._presented_position > before + 100)
        assert splash._process.state() == QProcess.ProcessState.Running
        window.hide()
        QTest.qWait(250)
        paused = motion._presented_position
        QTest.qWait(200)
        assert motion._presented_position == paused
        window.show()
        wait_until(lambda: motion._presented_position > paused + 100)
        # A renderer crash after handoff recovers local playback, without intro.
        splash._process.kill()
        wait_until(lambda: motion._stream is None)
        wait_until(lambda: not motion._player.source().isEmpty())
        wait_until(lambda: motion._player.position() > 6700)
    finally:
        window.close()
        splash.close()
        splash._shutdown()
