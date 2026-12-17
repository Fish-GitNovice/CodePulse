"""Keep completed video frames visible while native resize outruns the worker."""
from unittest.mock import Mock

import pytest

pytest.importorskip("codepulse_transparent_theme")
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.desktop_glass import BACKGROUND_FADE_MS, SilverDesktopApp
from codepulse_transparent_theme.motion import LOOP_START_MS, WallpaperMotion
from test_wallpaper_motion import wait_until


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class Background(QWidget):
    _paint_background_image = SilverDesktopApp._paint_background_image
    _paint_background_fade = SilverDesktopApp._paint_background_fade

    def __init__(self):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.ratio = 1.
        self._background_prev = QPixmap()
        self._background_fade_start = 0.

    def devicePixelRatioF(self):
        return self.ratio


@pytest.mark.parametrize("ratio", [1., 1.25, 2.])
@pytest.mark.parametrize("soft", [False, True])
def test_inflight_frame_survives_size_and_dpi_change_without_gui_recomposition(app, ratio, soft, monkeypatch):
    window = Background()
    window.resize(120, 80)
    window.ratio = ratio
    motion = WallpaperMotion(window)
    presented = []
    motion.framePresented.connect(presented.append)

    class Frame:
        def startTime(self):
            return LOOP_START_MS * 1000

        def toImage(self):
            image = QImage(120, 80, QImage.Format.Format_RGB32)
            image.fill(QColor("#d25028"))
            painter = QPainter(image)
            painter.fillRect(QRectF(60, 0, 60, 80), QColor("#2850d2"))
            painter.end()
            return image

    try:
        window.show()
        motion._active = True
        motion._dispatch(Frame())
        # The worker was given the old size. Before its result is delivered,
        # the user moves the edge and crosses onto a different-DPI screen.
        window.ratio = 2. if ratio < 2. else 1.
        window.resize(300, 200)
        pending = Frame()
        motion._pending = pending
        dispatch = Mock()
        monkeypatch.setattr(motion, "_dispatch", dispatch)
        wait_until(lambda: bool(presented))
        assert window._background_motion_key == window._background_pixmap.cacheKey()
        dispatch.assert_called_once_with(pending)
        compose = Mock(side_effect=AssertionError("GUI must not reprocess a completed video frame"))
        window._compose_background = compose
        for size in ((300, 200), (180, 240), (320, 180)):
            window.resize(*size)
            target = QImage(*size, QImage.Format.Format_RGB32)
            target.fill(Qt.GlobalColor.black)
            painter = QPainter(target)
            try:
                window._paint_background_image(painter, soft=soft)
            finally:
                painter.end()
            # No empty edges, second exposure pass or DPI-dependent crop.
            assert target.pixelColor(1, size[1] // 2) == QColor("#d25028")
            assert target.pixelColor(size[0] - 2, size[1] // 2) == QColor("#2850d2")
        compose.assert_not_called()
        # A new photograph must leave the completed-video shortcut immediately.
        window._background_pixmap = QPixmap(8, 8)
        window._background_pixmap.fill(QColor("green"))
        window.background_fit, window.background_position = "fill", "center"
        window.background_zoom, window.background_focus_x, window.background_focus_y = 1., .5, .5
        window._background_cache_key = None
        window._wallpaper_effects_active = False
        window._compose_background = SilverDesktopApp._compose_background
        target = QImage(320, 180, QImage.Format.Format_RGB32)
        painter = QPainter(target)
        try:
            window._paint_background_image(painter)
        finally:
            painter.end()
        assert target.pixelColor(160, 90) == QColor("green")
    finally:
        window.close()


def test_completed_video_frame_still_participates_in_wallpaper_crossfade(app):
    window = Background()
    window.resize(120, 80)
    window._background_pixmap = QPixmap(120, 80)
    window._background_pixmap.fill(QColor("red"))
    window._background_motion_key = window._background_pixmap.cacheKey()
    window._background_scaled = window._background_pixmap
    window._background_prev = QPixmap(120, 80)
    window._background_prev.fill(QColor("blue"))
    window._background_fade_start = 1.
    window._background_fade_size = (120, 80)
    window._background_fade_elapsed = lambda: BACKGROUND_FADE_MS / 2
    target = QImage(120, 80, QImage.Format.Format_RGB32)
    painter = QPainter(target)
    try:
        window._paint_background_image(painter)
    finally:
        painter.end()
        window.close()
    color = target.pixelColor(60, 40)
    assert 126 <= color.red() <= 129
    assert 126 <= color.blue() <= 129
