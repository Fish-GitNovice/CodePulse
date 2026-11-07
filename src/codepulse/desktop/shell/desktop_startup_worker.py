"""Isolated startup renderer. Stdout is a newline-delimited control protocol."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import threading
import time

from PySide6.QtCore import QObject, QPropertyAnimation, QRect, QTimer, QUrl, Signal
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication

from codepulse.desktop.theme import desktop_wallpaper_reveal as reveal_module
from codepulse.desktop.theme.desktop_wallpaper_reveal import FADE_DURATION_MS, REVEAL_POSTER, WallpaperReveal
from codepulse.desktop.workspace.desktop_video_channel import VideoChannel


def send(event, **values):
    try:
        print(json.dumps({"event": event, **values}), flush=True)
    except (BrokenPipeError, OSError):
        QApplication.instance().quit()


class Commands(QObject):
    received = Signal(object)

    @staticmethod
    def chunks():
        if os.name == "nt":
            # A blocking CRT stdin read holds the fd lock. Native media/DLL
            # initialization also inspects that fd and can wait on it forever.
            # Read the anonymous pipe directly, without owning a CRT fd lock.
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetStdHandle.argtypes = (wintypes.DWORD,)
            kernel.GetStdHandle.restype = wintypes.HANDLE
            kernel.ReadFile.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
            kernel.ReadFile.restype = wintypes.BOOL
            handle = kernel.GetStdHandle(-10 & 0xffffffff)
            buffer = ctypes.create_string_buffer(4096)
            count = wintypes.DWORD()
            while kernel.ReadFile(handle, buffer, len(buffer), ctypes.byref(count), None) and count.value:
                yield buffer.raw[:count.value]
        else:
            while chunk := os.read(sys.stdin.fileno(), 4096):
                yield chunk

    def read(self):
        pending = b""
        try:
            for chunk in self.chunks():
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    try:
                        self.received.emit(json.loads(line))
                    except (ValueError, UnicodeError):
                        continue
        finally:
            self.received.emit({"command": "close"})


class StartupRenderer(WallpaperReveal):
    def __init__(self):
        super().__init__()
        self._announced = False
        self._colored = False
        self._fading = False
        self._prepared = False
        self._streaming = False
        self._oversize = False
        name = os.environ.get("CODEPULSE_VIDEO_CHANNEL")
        self._channel = VideoChannel(name) if name else None
        self._shortcut.activated.disconnect()
        self._shortcut.activated.connect(self._skip)
        self._report = QTimer(self)
        self._report.setInterval(33)
        self._report.timeout.connect(self._progress)
        self._report.start()
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(FADE_DURATION_MS)
        self._fade.setStartValue(1.0)
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self._finished)

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._announced:
            self._announced = True
            send("visible", hwnd=int(self.winId()))

    def prepare(self):
        self._player.setSource(QUrl.fromLocalFile(str(self._video.resolve())))
        QTimer.singleShot(15000, self, self._preparation_timeout)

    def _preparation_timeout(self):
        if not self._announced:
            self._complete()

    def _start(self):
        if self._started or self._done:
            return
        self._started = True
        self._clock.start()
        self._timer.start()

    def _status(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._loop()
            return
        super()._status(status)
        if status == QMediaPlayer.MediaStatus.LoadedMedia and not self._prepared:
            # Decode the first clean frame during drawing, then hold it. Decoder
            # initialization must not add a still interval after the last line.
            self._player.play()

    def _frame(self, frame):
        if self._prepared and not self._playback_started:
            return
        if (not self._prepared and frame.isValid()
                and reveal_module.REVEAL_START_MS * 1000 <= frame.startTime()
                <= (reveal_module.REVEAL_START_MS + 500) * 1000):
            # Pause before the first GPU readback. That conversion can take
            # 100-200ms on a cold decoder; pausing afterwards discards all of
            # those already-timed frames and makes the finished tracing jump.
            self._player.pause()
        previous = self._image.cacheKey()
        super()._frame(frame)
        if (self._channel is not None and not self._awaiting_first_frame
                and self._image.cacheKey() != previous and not self._image.isNull()
                and not self._oversize):
            if not self._channel.publish(self._image, self._frame_position):
                # The host must not wait for frames that can never arrive.
                self._oversize = True
                send("failed")
        if not self._awaiting_first_frame and not self._prepared:
            self._prepared = True
            if not self._playback_started:
                self._player.pause()
            # Native decoder initialization can take hundreds of milliseconds.
            # Finish it before the first blank frame starts the drawing clock.
            QTimer.singleShot(0, self, self.show)
        if self._frame_position >= reveal_module.LOOP_END_MS:
            self._loop()

    def _loop(self):
        self._frame_position = reveal_module.LOOP_RESTART_MS
        self._player.setPosition(reveal_module.LOOP_RESTART_MS)
        self._player.play()

    def _progress(self):
        if self._done or not self._announced:
            return
        values = dict(video_ms=self._frame_position, entrance=self._entrance,
                      alpha=self.windowOpacity(), clock=time.monotonic())
        send("progress", **values)
        if self._frame_position >= reveal_module.LOOP_START_MS and not self._colored:
            self._colored = True
            send("color", **values)

    def _skip(self):
        self._build_pending = True
        self._entrance = 1.0
        self._playback_started = True
        self._prepared = True
        self._awaiting_first_frame = False
        self._frame_position = reveal_module.LOOP_START_MS
        self._image = QImage(str(REVEAL_POSTER))
        self._player.setPosition(reveal_module.LOOP_START_MS)
        self._player.play()
        self.update()
        self._progress()

    def command(self, payload):
        if payload.get("command") == "close":
            self._done = True
            self._timer.stop()
            self.close()
            QApplication.instance().quit()
        elif payload.get("command") == "live":
            self._streaming = True
            self._timer.stop()
            self._report.stop()
            self._shortcut.setEnabled(False)
            self.hide()  # keep the same decoder and timeline for the wallpaper
        elif payload.get("command") == "pause":
            self._player.pause()
        elif payload.get("command") == "play":
            self._player.play()
        elif payload.get("command") == "fade" and not self._fading:
            self._fading = True
            self._fade.start()

    def _finished(self):
        send("finished")
        self._done = True
        self._timer.stop()
        self.close()
        QApplication.instance().quit()

    def _complete(self, *_):
        # Used by decoder failures and the watchdog; always notify the host so
        # its hidden main window can still become usable.
        if not self._done:
            send("failed")
        super()._complete()
        QApplication.instance().quit()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--geometry", required=True)
    args = parser.parse_args()
    geometry = QRect(*map(int, args.geometry.split(",")))
    # The host has a shorter watchdog and closes stdin on exit. A slow machine
    # may need more than the intro's duration; keep the colored wallpaper moving.
    reveal_module.WATCHDOG_MS = 45000
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("CodePulse Startup")
    renderer = StartupRenderer()
    renderer.setGeometry(geometry)
    commands = Commands()
    commands.received.connect(renderer.command)
    renderer.prepare()
    threading.Thread(target=commands.read, daemon=True).start()
    app.exec()
    if renderer._channel is not None:
        renderer._channel.close()
    # Multimedia teardown can outlive a window; the renderer owns no persistent
    # application data. Exit before local QObject destruction can block; the OS
    # releases its decoder threads, pipe and native window together.
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
