"""Exercise interactive framing and full coverage rather than just slider values."""
import pytest
from PySide6.QtCore import QPoint, QPointF, QSettings, QSize, Qt
from PySide6.QtGui import QColor, QPixmap, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from codepulse.desktop_wallpaper import WallpaperCanvas, background_rect, compose_background
from codepulse.desktop_background_state import BACKGROUND_IMAGE_COMMIT_KEY, read_background_state


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.mark.parametrize("source,target", [((100, 180), (641, 359)), ((320, 100), (360, 641))])
def test_custom_wallpaper_cannot_be_dragged_off_any_edge(qapp, source, target):
    photo = QPixmap(*source)
    photo.fill(QColor("#254b74"))
    for zoom in (1., 1.37, 4.):
        for focus_x, focus_y in ((0., 0.), (1., 1.), (-3., 20.)):
            image = compose_background(photo, QSize(*target), "custom", zoom=zoom,
                                       focus_x=focus_x, focus_y=focus_y).toImage()
            for x in (0, target[0]-1):
                for y in (0, target[1]-1):
                    assert image.pixelColor(x, y) == QColor("#254b74")
            rect = background_rect(photo.size(), QSize(*target), "custom", zoom=zoom,
                                   focus_x=focus_x, focus_y=focus_y)
            assert rect.left() <= 0 and rect.top() <= 0
            assert rect.right() >= target[0] and rect.bottom() >= target[1]


def test_preview_wheel_drag_and_resize_keep_the_framing(qapp):
    photo = QPixmap(120, 180)
    photo.fill(QColor("#254b74"))
    canvas = WallpaperCanvas(photo, QSize(1280, 720))
    canvas.resize(640, 400)
    canvas.show()
    qapp.processEvents()
    center = canvas.viewport_rect().center()
    event = QWheelEvent(center, canvas.mapToGlobal(center.toPoint()), QPoint(), QPoint(0, 120),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                        Qt.ScrollPhase.NoScrollPhase, False)
    qapp.sendEvent(canvas, event)
    assert canvas.zoom > 1.
    canvas.set_transform(2., .5, .5)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=center.toPoint())
    QTest.mouseMove(canvas, (center+QPointF(40, 30)).toPoint())
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=(center+QPointF(40, 30)).toPoint())
    assert canvas.focus_x < .5 and canvas.focus_y < .5
    framing = canvas.zoom, canvas.focus_x, canvas.focus_y
    canvas.resize(480, 300)
    qapp.processEvents()
    assert framing == (canvas.zoom, canvas.focus_x, canvas.focus_y)
    # The canvas has the same normalized crop as the full-size window.
    viewport = canvas.viewport_rect()
    full = background_rect(photo.size(), QSize(1280, 720), "custom", zoom=canvas.zoom,
                           focus_x=canvas.focus_x, focus_y=canvas.focus_y)
    assert abs(canvas.photo_rect().x()/viewport.width()-full.x()/1280) < .01
    assert abs(canvas.photo_rect().y()/viewport.height()-full.y()/720) < .01
    canvas.close()


def test_canceling_crop_editor_does_not_replace_the_wallpaper(qapp, monkeypatch, tmp_path):
    from codepulse import desktop_glass, desktop_panels
    from PySide6.QtWidgets import QPushButton
    from types import SimpleNamespace

    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(
        providers=[SimpleNamespace(name="test", model="test")]))
    photo = QPixmap(100, 80)
    photo.fill(QColor("blue"))
    path = tmp_path / "wallpaper.png"
    photo.save(str(path))
    monkeypatch.setattr(desktop_panels.QFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    monkeypatch.setattr(desktop_panels.WallpaperEditor, "exec", lambda _: desktop_panels.QDialog.DialogCode.Rejected)
    window = desktop_glass.SilverDesktopApp(tmp_path)
    original = window.background_image_path
    window._open_settings_now()
    button = next(b for b in window._settings_dialog.findChildren(QPushButton) if b.text() == "选择图片")
    button.click()
    assert window._settings_builder.result_background() == original
    window._settings_dialog.reject()
    window.close()


def test_committed_wallpaper_survives_legacy_overwrite_and_restart(qapp, monkeypatch, tmp_path):
    from codepulse import desktop_glass
    from types import SimpleNamespace

    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(
        providers=[SimpleNamespace(name="test", model="test")]))
    selected = tmp_path / "selected.png"
    old = tmp_path / "old.png"
    for path, color in ((selected, "#146cb7"), (old, "#561b67")):
        photo = QPixmap(32, 32)
        photo.fill(QColor(color))
        assert photo.save(str(path))

    first = desktop_glass.SilverDesktopApp(tmp_path)
    assert first._apply_background_selection(str(selected))
    first.close()

    settings = QSettings(first._settings.fileName(), first._settings.format())
    assert settings.value(BACKGROUND_IMAGE_COMMIT_KEY)
    settings.setValue("background_image", str(old))  # stale legacy instance
    settings.sync()
    assert read_background_state(settings)["background_image_path"] != str(old)

    restarted = desktop_glass.SilverDesktopApp(tmp_path)
    assert restarted.background_image_path == settings.value(BACKGROUND_IMAGE_COMMIT_KEY)
    assert restarted._background_pixmap.toImage().pixelColor(0, 0) == QColor("#146cb7")
    restarted.close()
