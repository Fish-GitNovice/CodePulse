"""Saved fullscreen/maximized geometry must not make the next launch fullscreen."""
import pytest

pytest.importorskip("codepulse_transparent_theme")
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.shell.desktop_startup_geometry import prepare_startup_geometry
from codepulse_transparent_theme.reveal import WallpaperReveal
from codepulse_transparent_theme.boot_animation import VideoBootSplash


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("state", [Qt.WindowState.WindowMaximized, Qt.WindowState.WindowFullScreen,
                                   Qt.WindowState.WindowNoState])
def test_launch_uses_normal_centered_window_for_saved_large_geometry(app, tmp_path, state):
    settings = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    previous = QWidget()
    area = previous.screen().availableGeometry()
    previous.setGeometry(area)
    previous.setWindowState(state)
    settings.setValue("geometry", previous.saveGeometry())
    window = QWidget()
    window.setMinimumSize(940, 640)
    window.resize(1280, 820)
    reveal = WallpaperReveal(settings)
    video = VideoBootSplash(settings=settings)
    try:
        prepare_startup_geometry(window, settings)
        video._place_on_screen()
        for surface in (window, reveal, video):
            assert not surface.isMaximized() and not surface.isFullScreen()
            assert surface.width() <= 1280 and surface.height() <= 820
            assert surface.geometry() != area
            assert (surface.geometry().center() - area.center()).manhattanLength() <= 2
        assert reveal.geometry() == window.geometry() == video.geometry()
        # Startup normalization does not disable subsequent manual maximization.
        window.setWindowState(Qt.WindowState.WindowMaximized)
        assert window.isMaximized()
    finally:
        previous.close()
        window.close()
        reveal.close()
        video.close()
