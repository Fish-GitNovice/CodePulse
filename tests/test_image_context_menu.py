"""图片右键菜单：右侧栏图片预览画布与图片灯箱都提供「复制图片 / 图片另存为」。"""
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QThreadPool
from PySide6.QtGui import QColor, QContextMenuEvent, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.chat.desktop_attachments import encode_image, preview_image
from codepulse.desktop.theme.desktop_popup import popup_open


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="offline", context_window=200_000)]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    QThreadPool.globalInstance().waitForDone(3000)
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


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


def wait_until(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        QTest.qWait(10)
        time.sleep(.001)
    assert predicate(), "image preview did not finish"


def context_click(widget, position):
    QApplication.sendEvent(widget, QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, position, widget.mapToGlobal(position)))
    QApplication.processEvents()


def test_workspace_image_right_click_offers_copy_and_save_as(window, monkeypatch):
    path = window.project / "chart.png"
    image = QImage(640, 360, QImage.Format.Format_ARGB32)
    image.fill(QColor("blue"))
    assert image.save(str(path))

    workspace = window.file_workspace
    window.resize(1280, 820)
    QApplication.processEvents()
    workspace.toggle_button.click()
    QApplication.processEvents()
    window._layout_stage()
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == "image"
               and workspace.pages.currentWidget() is workspace.image_scroll)

    center = workspace.canvas.target.center().toPoint()
    # On a small virtual screen the right pane can be outside the work area.
    # Place the click on screen so the menu can open at its actual anchor.
    screen = window.screen().availableGeometry()
    anchor = workspace.canvas.mapToGlobal(center)
    if not screen.contains(anchor):
        window.move(window.pos() + (screen.center() - anchor))
        QApplication.processEvents()
    assert screen.contains(workspace.canvas.mapToGlobal(center))
    context_click(workspace.canvas, center)
    menu = QApplication.activePopupWidget()
    assert menu is workspace.image_menu_popup
    assert [row.text() for row in menu.rows] == ["复制图片", "图片另存为…"]
    assert all(row.isEnabled() for row in menu.rows)
    # 卡面贴着光标弹出，光标落在弹层内（允许投影环）。
    assert menu.frameGeometry().contains(workspace.canvas.mapToGlobal(center))

    menu.rows[0].click()
    QApplication.processEvents()
    copied = QApplication.clipboard().image()
    assert not copied.isNull()
    assert (copied.width(), copied.height()) == (640, 360)
    assert copied.pixelColor(320, 180) == QColor("blue")
    assert not popup_open(workspace.image_menu_popup)

    context_click(workspace.canvas, center)
    menu = QApplication.activePopupWidget()
    assert menu is workspace.image_menu_popup
    target = window.project / "saved-chart.png"
    monkeypatch.setattr(desktop_glass.QFileDialog, "getSaveFileName",
                        lambda *_args, **_kwargs: (str(target), ""))
    menu.rows[1].click()
    QApplication.processEvents()
    assert target.read_bytes() == path.read_bytes()
    assert not popup_open(workspace.image_menu_popup)


def test_lightbox_right_click_offers_copy_and_save_as(host, monkeypatch, tmp_path):
    source_image = QImage(320, 200, QImage.Format.Format_RGB32)
    source_image.fill(QColor("#ff8800"))
    source = encode_image(source_image, "chart.png")
    box = preview_image(source, host)
    assert box is not None
    center = box.card_rect().center().toPoint()

    # 卡片外右键不弹菜单，灯箱保持打开。
    context_click(box, QPoint(4, 4))
    assert QApplication.activePopupWidget() is None
    assert getattr(host, "_image_lightbox", None) is box

    context_click(box, center)
    menu = QApplication.activePopupWidget()
    assert menu is box._context_menu
    assert [row.text() for row in menu.rows] == ["复制图片", "图片另存为…"]
    menu.rows[0].click()
    QApplication.processEvents()
    copied = QApplication.clipboard().image()
    assert not copied.isNull()
    assert (copied.width(), copied.height()) == (320, 200)
    assert copied.pixelColor(10, 10) == QColor("#ff8800")
    assert getattr(host, "_image_lightbox", None) is box

    context_click(box, center)
    menu = QApplication.activePopupWidget()
    target = tmp_path / "saved-from-lightbox.png"
    monkeypatch.setattr(desktop_glass.QFileDialog, "getSaveFileName",
                        lambda *_args, **_kwargs: (str(target), ""))
    menu.rows[1].click()
    QApplication.processEvents()
    assert target.is_file()
    saved = QImage(str(target))
    assert (saved.width(), saved.height()) == (320, 200)
    assert saved.pixelColor(5, 5) == QColor("#ff8800")
    assert getattr(host, "_image_lightbox", None) is box
