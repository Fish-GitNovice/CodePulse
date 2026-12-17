"""A small startup renderer with its own event loop, independent of UI loading."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import sys
import time

from PySide6.QtCore import QEvent, QProcess, QProcessEnvironment, Qt, QTimer
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.shell.desktop_startup_geometry import prepare_startup_geometry
from codepulse_transparent_theme.reveal import (LOOP_START_MS, REVEAL_START_MS,
                                      WallpaperContinuation)

from codepulse.desktop.workspace.desktop_video_channel import VideoChannel

RENDERER_EXIT_GRACE_MS = 1500


class IndependentWallpaperReveal(QWidget):
    """The normal splash contract; only the animation runs in the child."""

    def __init__(self, settings=None, *, worker_module="codepulse_transparent_theme.startup_worker"):
        super().__init__()
        self.resize(1280, 820)
        prepare_startup_geometry(self, settings)
        self._worker_module = worker_module
        self._process = QProcess(self)
        environment = QProcessEnvironment.systemEnvironment()
        import codepulse
        roots = [
            str(Path(__file__).resolve().parents[1]),
            str(Path(codepulse.__file__).resolve().parents[1]),
        ]
        previous = environment.value("PYTHONPATH")
        if previous:
            roots.append(previous)
        environment.insert("PYTHONPATH", os.pathsep.join(dict.fromkeys(roots)))
        self._process.setProcessEnvironment(environment)
        self._process.readyReadStandardOutput.connect(self._read)
        self._process.readyReadStandardError.connect(self._read_errors)
        self._process.errorOccurred.connect(self._process_error)
        self._process.finished.connect(self._exited)
        self._buffer = b""
        self._diagnostic = b""
        self._window = None
        self._motion = None
        self._motion_connected = False
        self._continuation = None
        self._renderer_released = False
        self._channel = VideoChannel()
        environment.insert("CODEPULSE_VIDEO_CHANNEL", self._channel.name)
        self._process.setProcessEnvironment(environment)
        self._pump = QTimer(self)
        self._pump.setInterval(8)
        self._pump.timeout.connect(self._pump_frame)
        self._stream_playing = True
        self._stream_stopped = False
        self._callback = None
        self._ready = False
        self._ready_called = False
        self._started = False
        self._done = False
        self._cancelled = False
        self._failed = False
        self._color = None
        self._handoff = False
        self._fade_requested = False
        self._pinned = False
        self._worker_hwnd = 0
        self._frame_position = REVEAL_START_MS
        self._alpha = 1.0
        self._entrance = 0.0
        self._guard_released = False
        self.samples = []
        self._guard = QTimer(self)
        self._guard.setSingleShot(True)
        self._guard.timeout.connect(self._fallback)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._shutdown)

    def bump(self, *_):
        pass

    def set_message(self, *_):
        pass

    def show(self):
        if self._started or self._cancelled:
            return
        self._started = True
        geometry = ",".join(map(str, self.geometry().getRect()))
        self._process.setProgram(sys.executable)
        self._process.setArguments(["-u", "-m", self._worker_module, "--geometry", geometry])
        self._process.start()
        self._guard.start(25000)

    def isVisible(self):
        return self._started and not self._done and not self._failed and not self._cancelled

    def when_ready(self, callback):
        self._callback = callback
        if self._ready or self._failed:
            QTimer.singleShot(0, self, self._build)

    def _build(self):
        if self._ready_called or self._callback is None or self._cancelled:
            return
        self._ready_called = True
        app = QApplication.instance()
        app.setProperty("codepulse.startup_stream", not self._failed)
        try:
            self._callback()
        finally:
            app.setProperty("codepulse.startup_stream", False)

    def _read_errors(self):
        self._diagnostic = (self._diagnostic + bytes(self._process.readAllStandardError()))[-4096:]

    def _read(self):
        self._buffer += bytes(self._process.readAllStandardOutput())
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            try:
                payload = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            self._message(payload)

    def _message(self, payload):
        if self._cancelled:
            return
        kind = payload.get("event")
        if kind == "visible":
            self._ready = True
            self._worker_hwnd = int(payload.get("hwnd", 0))
            self._build()
        elif kind == "progress":
            self._frame_position = payload["video_ms"]
            self._entrance = payload["entrance"]
            self._alpha = payload["alpha"]
            self.samples.append(payload)
            self.samples = self.samples[-600:]
        elif kind == "color":
            self._color = payload
            self._begin_handoff()
        elif kind == "finished":
            self._finish_handoff()
        elif kind == "failed":
            self._fallback()

    def finish(self, window, *, minimum_ms=0):
        if self._window is not None or self._cancelled:
            return
        self._window = window
        window._wallpaper_reveal = self
        window.installEventFilter(self)
        if self._failed:
            self._motion = getattr(window, "_wallpaper_motion", None)
            self._recover_motion()
            self._show_window()
            self._finish_handoff()
        else:
            self._begin_handoff()

    def _show_window(self, *, activate=True):
        self._window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not activate)
        self._window.show()
        if activate:
            self._window.raise_()
            self._window.activateWindow()

    def _begin_handoff(self):
        if self._window is None or self._color is None or self._handoff or self._cancelled:
            return
        self._handoff = True
        self._motion = getattr(self._window, "_wallpaper_motion", None)
        # Keep the startup opaque and in front while the main window paints.
        # Raising/activating the main window here can expose it for one native
        # compositor frame before the splash has been raised again.
        self._show_window(activate=False)
        if self._motion is None or not self._motion._active:
            QTimer.singleShot(50, self, self._request_fade)
            return
        self._motion.framePresented.connect(self._presented)
        self._motion_connected = True
        self._motion.attach_stream(self)
        self._pump.start()
        self._pump_frame()
        QTimer.singleShot(1200, self, self._request_fade)

    def _pump_frame(self):
        if self._stream_stopped or self._motion is None or not self._motion._active:
            return
        frame = self._channel.read()
        if frame is not None:
            self._motion._frame(frame)

    def set_stream_playing(self, playing):
        if not self._renderer_released or playing == self._stream_playing:
            return
        self._stream_playing = playing
        self._send({"command": "play" if playing else "pause"})

    def stop_stream(self):
        if self._stream_stopped:
            return
        self._stream_stopped = True
        self._pump.stop()
        self._send({"command": "close"})
        QTimer.singleShot(RENDERER_EXIT_GRACE_MS, self._process, self._terminate)

    def _presented(self, position):
        if self._continuation is None and not self._fade_requested and position >= LOOP_START_MS:
            self._continuation = WallpaperContinuation(self._window, self._transfer_guard, position)
            self._continuation.finished.connect(self._finish_handoff)

    def _transfer_guard(self):
        if self._done or self._cancelled:
            return False
        # The first backing-store paint can be expensive. Consume a genuinely
        # new frame after it, without seeking or chasing another video clock.
        painted_at = self._continuation._surface_painted_at
        if (self._motion._presented_clock < painted_at
                and time.monotonic() - painted_at < .5):
            self._pump_frame()
            return False
        self._fade_requested = True
        self._guard_released = True
        self._renderer_released = True
        self._pin(True)
        self._show_window()
        self._send({"command": "live"})
        return True

    def _request_fade(self):
        if self._fade_requested or self._done or self._cancelled or self._window is None:
            return
        if self._continuation is not None:
            return  # its painted surface owns the fade and its watchdog
        handle = self._window.windowHandle()
        if (not self._window.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
                and handle is not None and not handle.isExposed()):
            QTimer.singleShot(16, self, self._request_fade)
            return
        self._fade_requested = True
        self._guard_released = True
        self._send({"command": "fade"})
        QTimer.singleShot(2500, self, self._finish_handoff)

    @staticmethod
    def _place_native(hwnd, after):
        if os.name != "nt" or not hwnd:
            return False
        from ctypes import wintypes
        place = ctypes.WinDLL("user32", use_last_error=True).SetWindowPos
        place.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, wintypes.UINT)
        place.restype = wintypes.BOOL
        return bool(place(hwnd, after, 0, 0, 0, 0, 0x13))

    def _pin(self, enabled):
        if self._window is not None and self._window.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
            return
        if self._window is not None and (enabled or self._pinned):
            if self._place_native(int(self._window.winId()), -1 if enabled else -2):
                self._pinned = enabled

    def _finish_handoff(self):
        if self._done:
            return
        self._done = True
        # Handoff is over even when a watchdog ended it: from here window
        # visibility may pause or resume the renderer again.
        self._renderer_released = True
        self._alpha = 0.0
        self._guard.stop()
        if self._continuation is not None and not self._continuation._done:
            self._continuation._complete()
        self._pin(False)
        if self._motion_connected:
            self._motion.framePresented.disconnect(self._presented)
            self._motion_connected = False
        if self._window is not None:
            self._window.removeEventFilter(self)
            editor = getattr(self._window, "input", None)
            if editor is not None:
                editor.setFocus()
        if self._motion is None or self._motion._stream is not self:
            self.stop_stream()

    def _complete(self, *_):
        """Match the reveal contract used when animation theme is disabled."""
        if self._done or self._cancelled:
            return
        if self._window is None:
            self._fallback()
        else:
            self._show_window()
            self._finish_handoff()
            if self._motion is None or not self._motion._active:
                self.stop_stream()

    def _process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._fallback()

    def _exited(self, *_):
        if not self._cancelled and not self._stream_stopped:
            self._recover_motion()
        if self._cancelled or self._done or self._renderer_released:
            return
        if self._fade_requested:
            self._finish_handoff()
        else:
            self._fallback()

    def _recover_motion(self):
        """A decoder crash must leave a usable UI and a normal wallpaper."""
        self.stop_stream()
        if self._motion is None and self._window is not None:
            self._motion = getattr(self._window, "_wallpaper_motion", None)
        if self._motion is not None and (self._motion._stream is self
                                        or self._motion._player.source().isEmpty()):
            self._motion._stream = None
            self._motion._signature = None
            app = QApplication.instance()
            pending = app.property("codepulse.startup_stream")
            app.setProperty("codepulse.startup_stream", False)
            try:
                self._motion.sync_source()
            finally:
                app.setProperty("codepulse.startup_stream", pending)

    def _fallback(self):
        if self._done or self._cancelled:
            return
        self._failed = True
        self._recover_motion()
        self._build()
        if self._window is not None:
            self._show_window()
            self._finish_handoff()

    def _send(self, payload):
        if self._process.state() == QProcess.ProcessState.Running:
            self._process.write((json.dumps(payload) + "\n").encode("utf-8"))

    def _terminate(self):
        if self._process.state() != QProcess.ProcessState.NotRunning:
            self._process.terminate()
            QTimer.singleShot(500, self._process, self._process.kill)

    def _shutdown(self):
        self._cancelled = True
        self.stop_stream()
        if self._continuation is not None and not self._continuation._done:
            self._continuation._complete()
        self._send({"command": "close"})
        if self._process.state() != QProcess.ProcessState.NotRunning:
            if not self._process.waitForFinished(200):
                self._process.kill()
                self._process.waitForFinished(200)
        self._channel.close()

    def eventFilter(self, watched, event):
        if watched is self._window and event.type() == QEvent.Type.Close:
            self.close()
        return False

    def closeEvent(self, event):
        self._cancelled = True
        self.stop_stream()
        if self._continuation is not None and not self._continuation._done:
            self._continuation._complete()
        self._guard.stop()
        self._pin(False)
        if self._motion_connected:
            self._motion.framePresented.disconnect(self._presented)
            self._motion_connected = False
        if self._window is not None:
            self._window.removeEventFilter(self)
        self._send({"command": "close"})
        QTimer.singleShot(RENDERER_EXIT_GRACE_MS, self._process, self._terminate)
        super().closeEvent(event)
