"""Window-sized, silent wireframe reveal; no introductory authorization screens."""
from __future__ import annotations

from pathlib import Path

from codepulse.desktop import ASSETS
from bisect import bisect_right
import json
import os
import time
from math import hypot

from PySide6.QtCore import QElapsedTimer, QEvent, QPoint, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (QColor, QImage, QKeySequence, QPainter,
                          QPainterPath, QPainterPathStroker, QShortcut, QTransform)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
from PySide6.QtWidgets import QWidget

from codepulse.desktop.theme.desktop_wallpaper import background_rect
from codepulse.desktop.shell.desktop_startup_geometry import prepare_startup_geometry
from codepulse.desktop.shell.desktop_window_shape import (
    ANIMATION_BORDER_COLOR, WINDOW_RADIUS, paint_window_edge, paint_window_frame,
)

REVEAL_VIDEO = ASSETS / "wallpapers" / "whale-fantasy-continuous.mp4"
# The edited copy preserves the opening timeline. Its color loop has one intact
# blink in 9 1/3 seconds; the final dissolve leads into the 7-second frame.
# Startup and wallpaper must use the same asset and loop bounds for handoff.
LOOP_START_MS = 6500
LOOP_RESTART_MS = 7000
LOOP_END_MS = 16333
REVEAL_POSTER = ASSETS / "wallpapers" / "whale-fantasy.png"
REVEAL_FIRST_FRAME = ASSETS / "wallpapers" / "whale-fantasy-wireframe.png"
# Draw into the mesh scan. The source's earlier flat grid appears then vanishes;
# replaying that section after our tracing makes the wireframe look repeated.
REVEAL_START_MS = 2750
LINE_ENTRANCE_MS = 1100
LINE_STROKES = ASSETS / "wallpapers" / "whale-fantasy-strokes.json"
LINE_ATLASES = tuple(ASSETS / "wallpapers" / f"whale-fantasy-draw-{n}.png" for n in range(6))
LINE_FRAME_COUNT = 48
# Matched against the reference's face and bow, preserving the source aspect ratio.
WALLPAPER_FRAMING = {"background_fit": "custom", "background_position": "center",
                     "background_zoom": 1.02, "background_focus_x": .5,
                     "background_focus_y": .5}
FADE_START_MS = 6250
FADE_DURATION_MS = 1100
WATCHDOG_MS = 10000
WALLPAPER_SHADE_ALPHA = 128


def paint_wallpaper_shade(painter, bounds):
    """Reference's deep blue grade, shared by startup, video and glass samples."""
    painter.save()
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
    # Keep the face's original hues while reducing the wallpaper's warm gray
    # cast; exposure does the darkening rather than a heavy blue color wash.
    painter.fillRect(bounds, QColor(220, 238, 255))
    painter.restore()
    painter.fillRect(bounds, QColor(0, 3, 16, WALLPAPER_SHADE_ALPHA))


class _RevealSurface(QWidget):
    """Child overlay; the original native splash guards its first exposure."""

    def __init__(self, reveal, window):
        super().__init__(window)
        self.reveal = reveal
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        self.reveal._paint_surface(self)
        if not self.reveal._surface_painted:
            self.reveal._surface_painted = True
            self.reveal._surface_painted_at = time.monotonic()
            QTimer.singleShot(40, self.reveal, self.reveal._release_guard)


class WallpaperReveal(QWidget):
    """Play first, build beneath the color frame, then expose and fade the UI.

    Keep the initial native window alive until the main window has painted.
    Reparenting that window during the handoff exposes the desktop on Windows.
    The decoder is transferred to the live wallpaper without seeking.
    """

    finished = Signal()

    def __init__(self, settings=None, *, video=REVEAL_VIDEO, _load_intro=True):
        super().__init__()
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.SplashScreen
                            | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._poster = QImage(str(REVEAL_FIRST_FRAME if _load_intro else REVEAL_POSTER))
        self._strokes = self._load_strokes() if _load_intro else []
        self._line_atlases = [QImage(str(path)) for path in LINE_ATLASES] if _load_intro else []
        self._image = self._poster
        self._composite = QImage()
        self._composite_key = None
        self._frame_position = REVEAL_START_MS
        self._awaiting_first_frame = True
        self._motion = None
        self._video = Path(video)
        self._window = None
        self._surface = None
        self._surface_painted = False
        self._guard_released = False
        self._handoff_pinned = False
        self._ready_callback = None
        self._ready_called = False
        self._build_pending = False
        self._skip_requested = False
        self._done = False
        self._started = False
        self._alpha = 1.0
        self._entrance = 0.0
        self._painted_entrance = -1.0
        self._painted_alpha = -1.0
        self._playback_started = False
        self._initial_seek_pending = True
        self._shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._shortcut.activated.connect(self._complete)
        self._clock = QElapsedTimer()
        self._fade_clock = QElapsedTimer()
        self._audio = QAudioOutput(self)
        self._audio.setMuted(True)
        self._sink = QVideoSink(self)
        self._sink.videoFrameChanged.connect(self._frame)
        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio)
        self._player.setVideoSink(self._sink)
        self._player.errorOccurred.connect(self._complete)
        self._player.mediaStatusChanged.connect(self._status)
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self.resize(1280, 820)
        prepare_startup_geometry(self, settings)

    def bump(self, _value, _message=None):
        pass

    @staticmethod
    def _load_strokes():
        try:
            paths = json.loads(LINE_STROKES.read_text(encoding="utf-8"))["paths"]
        except (OSError, ValueError, KeyError):
            return []
        strokes = []
        for points in paths:
            if len(points) < 2:
                continue
            lengths = [0.0]
            for a, b in zip(points, points[1:]):
                lengths.append(lengths[-1] + hypot(b[0] - a[0], b[1] - a[1]))
            if lengths[-1] > 0:
                strokes.append((points, lengths))
        return strokes

    def _line_clip(self, progress):
        """Grow real source contours; never fade the complete drawing in at once."""
        path = QPainterPath()
        for index, (points, lengths) in enumerate(self._strokes):
            delay = min(.28, index * .025)
            portion = max(0.0, min(1.0, (progress - delay) / (1.0 - delay)))
            if portion <= 0:
                continue
            distance = portion * lengths[-1]
            end = min(bisect_right(lengths, distance), len(points) - 1)
            path.moveTo(*points[0])
            for point in points[1:end]:
                path.lineTo(*point)
            a, b = points[end - 1], points[end]
            span = lengths[end] - lengths[end - 1]
            t = (distance - lengths[end - 1]) / span if span else 1.0
            path.lineTo(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
        stroker = QPainterPathStroker()
        stroker.setWidth(24)
        stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
        stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        return stroker.createStroke(path)

    def set_message(self, _message):
        pass

    def when_ready(self, callback):
        self._ready_callback = callback
        if self._done and self._window is None:
            # Loading may fail during main's first processEvents(), before it
            # has registered this callback. Do not lose the fallback launch.
            self._done = False
            self._skip_requested = True
            self._build_pending = True
        if self._build_pending:
            QTimer.singleShot(0, self, self._prepare_window)

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self, self._start)

    def _prepare_window(self):
        if self._done or self._ready_called or self._ready_callback is None:
            return
        self._ready_called = True
        self._entrance = 1.0  # never replay tracing while exposing a ready UI
        self._timer.stop()
        self._player.pause()
        self._ready_callback()

    def finish(self, window, *, minimum_ms=0):
        if self._window is not None or self._done:
            return
        self._window = window
        window._wallpaper_reveal = self
        motion = getattr(window, "_wallpaper_motion", None)
        adopted = (motion is not None and self._started
                   and motion.adopt_reveal(self._player, self._sink, self._audio))
        if adopted:
            self._motion = motion
            motion._publish_image(self._image)
        elif motion is not None and not self._started and motion.begin_reveal():
            # Also support callers with an already constructed window.
            self._motion = motion
            self._player = motion._player
            self._sink = motion._sink
            self._sink.videoFrameChanged.connect(self._frame)
            self._player.errorOccurred.connect(self._complete)
            self._player.mediaStatusChanged.connect(self._status)
        self._surface = _RevealSurface(self, window)
        self._surface.setGeometry(window.rect())
        window.installEventFilter(self)
        if self._shortcut is not None:
            self._shortcut.setEnabled(False)
            self._shortcut.deleteLater()
        self._shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), window)
        self._shortcut.activated.connect(self._complete)
        self._surface.show()
        self._surface.raise_()
        self._align_guard()
        # Never hide or reparent the original native surface here.
        if not window.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
            self.show()
            self.raise_()
        window.show()
        # The splash is topmost; showing its non-topmost successor alone can
        # leave that successor behind the launcher when the splash disappears.
        window.raise_()
        window.activateWindow()
        self._clock.start()  # construction time must not consume the watchdog
        self._timer.start()
        QTimer.singleShot(0, self, self._start)

    def _align_guard(self):
        if self._window is not None:
            self.setGeometry(self._window.rect().translated(self._window.mapToGlobal(QPoint())))
            if self._surface is not None:
                self._surface.setGeometry(self._window.rect())

    def _release_guard(self):
        if self._done or self._guard_released or not self._surface_painted:
            return
        handle = self._window.windowHandle()
        if (not self._window.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
                and (handle is None or not handle.isExposed())):
            QTimer.singleShot(16, self, self._release_guard)
            return
        self._guard_released = True
        # Windows can refuse foreground activation after the decoder/build
        # delay. Carry the splash's topmost placement across the short fade,
        # then restore an ordinary window without recreating its native HWND.
        self._pin_handoff_window(True)
        self._window.raise_()
        self._window.activateWindow()
        self.hide()
        if self._skip_requested:
            self._complete()
            return
        if self._motion is not None and self._playback_started:
            self._motion.start_reveal()
        elif self._playback_started:
            self._player.play()
        self._timer.start()

    def _pin_handoff_window(self, enabled):
        if self._window is None or os.name != "nt":
            return
        if not enabled and not self._handoff_pinned:
            return
        if self._window.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
            return
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        place = user32.SetWindowPos
        place.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, wintypes.UINT)
        place.restype = wintypes.BOOL
        # NOSIZE | NOMOVE | NOACTIVATE. No Qt flag changes or hide/show cycle.
        if place(int(self._window.winId()), -1 if enabled else -2, 0, 0, 0, 0, 0x13):
            self._handoff_pinned = enabled

    def _start(self):
        if self._done or self._started:
            return
        self._started = True
        if not self._video.is_file():
            self._complete()
            return
        self._clock.start()
        self._timer.start()
        if self._motion is None:
            self._player.setSource(QUrl.fromLocalFile(str(self._video.resolve())))

    def _frame(self, frame):
        if (self._done or not frame.isValid()
                or 0 <= frame.startTime() < self._frame_position * 1000):
            return
        if (self._awaiting_first_frame
                and frame.startTime() > (REVEAL_START_MS + 500) * 1000):
            # A frame queued by the wallpaper's earlier 6.5s seek can arrive
            # after begin_reveal(). Keep the first wireframe until rewind lands.
            return
        image = frame.toImage()
        if not image.isNull():
            self._awaiting_first_frame = False
            self._image = image
            if frame.startTime() >= 0:
                self._frame_position = frame.startTime() // 1000
            if self._motion is not None and self._fade_clock.isValid():
                self._motion._publish_image(image)
            self._update_surfaces()

    def _status(self, status):
        if self._done:
            return
        if (status == QMediaPlayer.MediaStatus.LoadedMedia and self._motion is None
                and self._initial_seek_pending):
            self._initial_seek_pending = False
            self._player.setPosition(REVEAL_START_MS)
            if self._playback_started:
                self._player.play()
        if status in (QMediaPlayer.MediaStatus.InvalidMedia, QMediaPlayer.MediaStatus.EndOfMedia):
            self._complete()

    def _tick(self):
        # Draw the clean contours from nothing before the grid/color sequence.
        entry = (1.0 if self._build_pending
                 else min(1.0, self._clock.elapsed() / LINE_ENTRANCE_MS))
        self._entrance = entry * entry * (3.0 - 2.0 * entry)
        if entry >= 1.0 and not self._playback_started:
            self._playback_started = True
            if self._motion is not None:
                self._motion.start_reveal()
            elif self._player.mediaStatus() in (
                QMediaPlayer.MediaStatus.LoadedMedia,
                QMediaPlayer.MediaStatus.BufferedMedia,
                QMediaPlayer.MediaStatus.BufferingMedia,
            ):
                self._player.play()
        # Gate on decoded color completion; animate the UI at the timer's
        # cadence, rather than in visibly stepped 24-fps video increments.
        if (self._frame_position >= FADE_START_MS and self._window is None
                and self._ready_callback is not None):
            self._build_pending = True
            self._prepare_window()
            return
        if (self._frame_position >= FADE_START_MS and self._guard_released
                and not self._fade_clock.isValid()):
            if self._motion is not None:
                self._motion._publish_image(self._image)
            self._fade_clock.start()
        t = (min(1.0, self._fade_clock.elapsed() / FADE_DURATION_MS)
             if self._fade_clock.isValid() else 0.0)
        self._alpha = 1.0 - t * t * (3.0 - 2.0 * t)
        if t >= 1.0 or self._clock.elapsed() >= WATCHDOG_MS:
            self._complete()
            return
        # 定时器只在两个动画值真的在变时才重绘：描线和淡出之间
        # 那 ~5 秒里 entrance/alpha 都已到位，逐 16ms 全窗重绘纯属浪费——视频
        # 帧自带的 update() 已经负责画面推进。
        if self._entrance != self._painted_entrance or self._alpha != self._painted_alpha:
            self._painted_entrance = self._entrance
            self._painted_alpha = self._alpha
            self._update_surfaces()

    def _update_surfaces(self):
        self.update()
        if self._surface is not None:
            self._surface.update()

    def _complete(self, *_):
        if self._done:
            return
        if self._window is None and self._ready_callback is not None:
            # A missing/failed decoder must still launch the application once.
            self._skip_requested = True
            self._build_pending = True
            self._prepare_window()
            return
        self._done = True
        self._timer.stop()
        if self._motion is not None:
            self._sink.videoFrameChanged.disconnect(self._frame)
            self._player.errorOccurred.disconnect(self._complete)
            self._player.mediaStatusChanged.disconnect(self._status)
            self._motion.end_reveal()
        else:
            self._player.stop()
        if self._shortcut is not None:
            self._shortcut.setEnabled(False)
            self._shortcut.deleteLater()
            self._shortcut = None
        if self._window is not None:
            self._window.removeEventFilter(self)
            editor = getattr(self._window, "input", None)
            if editor is not None:
                editor.setFocus()
        if self._surface is not None:
            self._surface.hide()
            self._surface.deleteLater()
            self._surface = None
        self._pin_handoff_window(False)
        self.close()
        self.finished.emit()

    def eventFilter(self, watched, event):
        if watched is self._window:
            if event.type() in (QEvent.Type.Resize, QEvent.Type.Move):
                self._align_guard()
            elif event.type() == QEvent.Type.Close:
                self._complete()
        return False

    def closeEvent(self, event):
        self._ready_callback = None  # explicit cancellation/configuration error
        if not self._done:
            self._complete()
        super().closeEvent(event)

    def paintEvent(self, event):
        self._paint_surface(self)

    def _paint_surface(self, surface):
        self._paint_contents(surface)
        with QPainter(surface) as painter:
            color = QColor(ANIMATION_BORDER_COLOR)
            ratio = surface.devicePixelRatioF()
            if surface is self:
                paint_window_frame(painter, surface.rect(), WINDOW_RADIUS, color, ratio=ratio)
            else:
                # The fallback handoff overlay is above the main frame too.
                # Blend its edge with the wallpaper; never clear its parent's pixels.
                radius = getattr(self._window, "_window_corner_radius", lambda: WINDOW_RADIUS)()
                painter.setOpacity(self._alpha)
                paint_window_edge(painter, surface.rect(), radius, color, ratio=ratio)

    def _paint_contents(self, surface):
        if self._entrance < 1.0:
            with QPainter(surface) as painter:
                painter.fillRect(surface.rect(), QColor("#030610"))
            if self._entrance <= 0.0:
                return
        framing = tuple(getattr(self._window, field, default)
                        for field, default in WALLPAPER_FRAMING.items())
        if self._entrance < 1 and all(not atlas.isNull() for atlas in self._line_atlases):
            index = min(LINE_FRAME_COUNT - 1, round(self._entrance * (LINE_FRAME_COUNT - 1)))
            width, height = self._poster.width(), self._poster.height()
            source = QRectF(index % 2 * width, index % 8 // 2 * height, width, height)
            target = background_rect(self._poster.size(), surface.size(), *framing)
            with QPainter(surface) as painter:
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(target, self._line_atlases[index // 8], source)
            return
        ratio = surface.devicePixelRatioF()
        key = (self._image.cacheKey(), surface.width(), surface.height(), ratio, framing)
        if key != self._composite_key:
            self._composite_key = key
            self._composite = QImage(round(surface.width() * ratio), round(surface.height() * ratio),
                                     QImage.Format.Format_RGB32)
            self._composite.setDevicePixelRatio(ratio)
            self._composite.fill(QColor("#030610"))
            painter = QPainter(self._composite)
            if not self._image.isNull():
                target = background_rect(self._image.size(), surface.size(), *framing)
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(target, self._image)
                paint_wallpaper_shade(painter, surface.rect())
            painter.end()
        # Applying opacity to each layer separately darkens the wallpaper again
        # during the fade. Composite once, then blend the complete image once.
        with QPainter(surface) as painter:
            painter.setOpacity(self._alpha)
            if self._entrance < 1.0 and self._strokes and not self._image.isNull():
                target = background_rect(self._image.size(), surface.size(), *framing)
                transform = QTransform()
                transform.translate(target.x(), target.y())
                transform.scale(target.width() / self._image.width(),
                                target.height() / self._image.height())
                painter.save()
                painter.setClipPath(transform.map(self._line_clip(self._entrance)))
                painter.drawImage(0, 0, self._composite)
                painter.restore()
                # Rejoin faint glow and tiny disconnected marks at the end;
                # the first decoded wireframe must match without a final pop.
                tail = max(0.0, (self._entrance - .85) / .15)
                painter.setOpacity(self._alpha * tail * tail * (3 - 2 * tail))
                painter.drawImage(0, 0, self._composite)
            else:
                painter.setOpacity(self._alpha * self._entrance)
                painter.drawImage(0, 0, self._composite)


class WallpaperContinuation(QWidget):
    """Reveal the UI using the main wallpaper's already composed frames.

    The native renderer stays opaque until this child is painted and aligned.
    Both the overlay and glass widgets then use the same composed pixmap. No
    second GPU readback, crop, grading pass or decoder runs during the fade.
    """

    finished = Signal()

    def __init__(self, window, on_ready, position=LOOP_START_MS):
        super().__init__()
        self._window = window
        self._ready_callback = on_ready
        self._motion = window._wallpaper_motion
        self._player, self._sink = self._motion._player, self._motion._sink
        self._frame_position = position
        self._done = False
        self._alpha = 1.0
        self._surface_painted = False
        self._surface_painted_at = 0.
        self._guard_released = False
        self._pixmap = window._background_scaled
        self._clock = QElapsedTimer()
        self._clock.start()
        self._fade_clock = QElapsedTimer()
        self._motion.framePresented.connect(self._presented)
        self._player.errorOccurred.connect(self._complete)
        self._shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), window)
        self._shortcut.activated.connect(self._complete)
        self._surface = _RevealSurface(self, window)
        self._surface.setGeometry(window.rect())
        window.installEventFilter(self)
        self._surface.show()
        self._surface.raise_()
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _presented(self, position):
        if self._done:
            return
        self._frame_position = position
        self._pixmap = self._window._background_scaled
        self._surface.update()

    def _release_guard(self):
        if self._done or self._guard_released:
            return
        handle = self._window.windowHandle()
        exposed = (self._window.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
                   or (handle is not None and handle.isExposed()))
        if (not self._surface_painted or not exposed
                or self._ready_callback() is False):
            QTimer.singleShot(16, self, self._release_guard)
            return
        self._guard_released = True
        self._fade_clock.start()

    def _tick(self):
        if self._done:
            return
        t = min(1., self._fade_clock.elapsed() / FADE_DURATION_MS) if self._fade_clock.isValid() else 0.
        self._alpha = 1. - t * t * (3. - 2. * t)
        if t >= 1. or self._clock.elapsed() >= WATCHDOG_MS:
            self._complete()
        elif self._fade_clock.isValid():
            self._surface.update()

    def _paint_surface(self, surface):
        with QPainter(surface) as painter:
            painter.setOpacity(self._alpha)
            painter.drawPixmap(0, 0, self._pixmap)

    def eventFilter(self, watched, event):
        if watched is self._window:
            if event.type() == QEvent.Type.Resize and self._surface is not None:
                self._surface.setGeometry(self._window.rect())
            elif event.type() == QEvent.Type.Close:
                self._complete()
        return False

    def _complete(self, *_):
        if self._done:
            return
        self._done = True
        self._timer.stop()
        self._motion.framePresented.disconnect(self._presented)
        self._player.errorOccurred.disconnect(self._complete)
        self._shortcut.setEnabled(False)
        self._shortcut.deleteLater()
        self._window.removeEventFilter(self)
        self._surface.hide()
        self._surface.deleteLater()
        self._surface = None
        self.finished.emit()
        self.close()

    def closeEvent(self, event):
        self._complete()
        super().closeEvent(event)
