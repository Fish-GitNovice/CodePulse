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
