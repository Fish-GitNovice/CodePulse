"""图片灯箱：点缩略图后图片成为浮层卡片，点图片以外直接退出。"""
import base64

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.chat.desktop_attachments import encode_image, preview_image


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def host(qapp):
    widget = QWidget()
    widget.resize(1000, 700)
    widget.show()
    qapp.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def make_image(width=1200, height=800, color="#ffffff"):
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    return encode_image(image, "截图.png")


def test_lightbox_fills_host_and_keeps_aspect(host):
    box = preview_image(make_image(1200, 800), host)
    assert box is not None and box.isVisible()
    assert box.geometry() == host.rect()
    card = box.card_rect()
    assert card.width() / card.height() == pytest.approx(1200 / 800, rel=0.01)
    # 卡片完整落在窗口里，四周留白都在。
    assert card.left() > 0 and card.top() > 0
    assert card.right() < host.width() and card.bottom() < host.height()


def test_small_image_is_not_blown_up(host):
    box = preview_image(make_image(160, 100), host)
    card = box.card_rect()
    assert (round(card.width()), round(card.height())) == (160, 100)


def test_click_outside_closes(host):
    box = preview_image(make_image(), host)
    QTest.mouseClick(box, Qt.MouseButton.LeftButton, pos=QPoint(3, 3))
    assert getattr(host, "_image_lightbox", None) is None


def test_click_inside_keeps_open(host):
    box = preview_image(make_image(), host)
    center = box.card_rect().center().toPoint()
    QTest.mouseClick(box, Qt.MouseButton.LeftButton, pos=center)
    assert getattr(host, "_image_lightbox", None) is box


def test_escape_closes(host):
    box = preview_image(make_image(), host)
    QTest.keyClick(box, Qt.Key.Key_Escape)
    assert getattr(host, "_image_lightbox", None) is None


def test_only_one_lightbox_per_host(host):
    first = preview_image(make_image(), host)
    second = preview_image(make_image(), host)
    assert first is not second
    assert getattr(host, "_image_lightbox", None) is second


def test_follows_host_resize(host):
    box = preview_image(make_image(), host)
    host.resize(620, 460)
    QApplication.processEvents()
    assert box.geometry() == host.rect()
    card = box.card_rect()
    assert card.width() <= 620 and card.height() <= 460


def test_broken_image_does_not_open(host):
    from codepulse.llm import ImageBlock

    block = ImageBlock("image/png", base64.b64encode(b"not an image").decode("ascii"), "坏图.png")
    assert preview_image(block, host) is None
    assert getattr(host, "_image_lightbox", None) is None


def test_large_screenshot_leaves_generous_window_margin(host):
    from codepulse.desktop.workspace.desktop_lightbox import MAX_CARD_HEIGHT, MAX_CARD_WIDTH

    host.resize(1600, 960)
    QApplication.processEvents()
    box = preview_image(make_image(1920, 1080), host)
    assert box is not None
    card = box.card_rect()
    assert card.width() <= MAX_CARD_WIDTH + 1
    assert card.height() <= MAX_CARD_HEIGHT + 1
    assert card.left() >= 100 and card.top() >= 100


def test_dimmed_backdrop_and_bottom_zoom_pill(host):
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.workspace.desktop_lightbox import VEIL_ALPHA

    assert VEIL_ALPHA[theme.LIGHT] >= 80
    box = preview_image(make_image(1200, 800), host)
    assert box is not None
    QApplication.processEvents()

    pill = box.zoom_pill
    assert pill.isVisible()
    assert pill.pct_label.text() == "100%"
    assert abs(pill.geometry().center().x() - box.width() // 2) <= 2
    assert pill.geometry().bottom() <= box.height()

    base_w = box.card_rect().width()
    pill.zoom_in_btn.click()
    QApplication.processEvents()
    assert pill.pct_label.text() == "125%"
    assert box.card_rect().width() > base_w
    assert getattr(host, "_image_lightbox", None) is box

    # 点击胶囊空白区或百分比可重置且不关闭灯箱
    QTest.mouseClick(pill, Qt.MouseButton.LeftButton, pos=pill.pct_label.geometry().center())
    QApplication.processEvents()
    assert pill.pct_label.text() == "100%"
    assert round(box.card_rect().width()) == round(base_w)
    assert getattr(host, "_image_lightbox", None) is box

    pill.zoom_out_btn.click()
    QApplication.processEvents()
    assert pill.pct_label.text() == "75%"
    assert box.card_rect().width() < base_w
    assert getattr(host, "_image_lightbox", None) is box

    # 点四周暗色遮罩依然关闭灯箱
    QTest.mouseClick(box, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    assert getattr(host, "_image_lightbox", None) is None


def test_lightbox_clips_veil_and_zoomed_card_to_rounded_host_corners(qapp):
    """在圆角半透明宿主（含无 WindowBorder 的 GlassDialog）上，灯箱遮罩与 400% 放大图均不得溢出圆角。"""
    from codepulse.glass.dialog import GlassDialog

    dialog = GlassDialog(None)
    dialog.corner_radius = 16
    dialog.resize(640, 480)
    dialog.show()
    qapp.processEvents()
    try:
        box = preview_image(make_image(1200, 800, "#4488cc"), dialog)
        assert box is not None
        # 首帧即校验（不依赖延后抬升的描边层）
        for zoom in (1.0, 4.0):
            if zoom != 1.0:
                box.set_zoom(zoom)
                qapp.processEvents()
            img = dialog.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
            w, h = img.width(), img.height()
            for name, x, y in (("TL", 0, 0), ("TR", w - 1, 0), ("BL", 0, h - 1), ("BR", w - 1, h - 1)):
                c = img.pixelColor(x, y)
                assert c.alpha() == 0, (
                    f"zoom={zoom} {name} corner ({x},{y}) leaked rgba=({c.red()},{c.green()},{c.blue()},{c.alpha()})"
                )
        box.dismiss()
        qapp.processEvents()
    finally:
        dialog.close()
        dialog.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()

