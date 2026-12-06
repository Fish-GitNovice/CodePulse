"""刷新按钮的转圈反馈：点下去就转，后台任务真的结束才落定。

两个断言值得长期钉住：
- 任务还被卡着的时候不能停（"点了没反应"和"点完就停"是同一件事的两种观感）；
- 落定之后图标必须是正的，并回到那份多档位 QIcon（逐帧动画留下的是单档位位图，
  不换回来，换 DPR 或换屏时就会糊）。
"""
import threading

from PySide6.QtCore import QSize, Qt
from PySide6.QtTest import QTest

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_icon_spin import spinner_for
from test_desktop_workspace import qapp, window, wait_until  # noqa: F401
from test_desktop_workspace import wait_until


def _icon_bytes(button):
    image = button.icon().pixmap(QSize(18, 18), 1.0).toImage()
    return bytes(image.constBits())


def test_spinner_keeps_turning_while_the_preview_read_is_still_running(window, monkeypatch):
    """读盘还卡着的时候按钮一直在转，读完才停。"""
    from codepulse.desktop.workspace import desktop_workspace as workspace_module

    path = window.project / "slow.py"
    path.write_text("value = 1\n", encoding="utf-8")
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == "text")

    gate = threading.Event()
    original = workspace_module.read_preview

    def blocked_read(target, cancel):
        gate.wait(10)
        return original(target, cancel)

    monkeypatch.setattr(workspace_module, "read_preview", blocked_read)
    button = workspace.viewer_refresh_button
    spinner = spinner_for(button)
    assert spinner is not None

    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    assert spinner.spinning
    first = _icon_bytes(button)
    QTest.qWait(700)
    # 最短展示时间早就过了，但后台任务还没回来：必须还在转，而且帧真的变了。
    assert spinner.spinning
    assert _icon_bytes(button) != first, "图标没有实际转动"

    gate.set()
    wait_until(lambda: not spinner.spinning, timeout=8)
    assert workspace.text.toPlainText().strip() == "value = 1"


def test_spinner_settles_back_to_the_static_icon(window):
    """快速完成的刷新也转一下，然后停在正位、恢复静态图标。"""
    from codepulse.desktop.workspace.desktop_workspace import icon

    path = window.project / "quick.py"
    path.write_text("value = 2\n", encoding="utf-8")
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == "text")

    button = workspace.viewer_refresh_button
    spinner = spinner_for(button)
    assert spinner is not None
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    wait_until(lambda: not spinner.spinning, timeout=8)
    assert spinner._angle == 0.0
    static = icon("refresh", theme.token("muted"), button.devicePixelRatioF(), size=18)
    assert _icon_bytes(button) == bytes(static.pixmap(QSize(18, 18), 1.0).toImage().constBits())


def test_programmatic_refresh_reports_status_without_spinning(window):
    """不是点按钮触发的刷新不转圈，但状态条照旧给回执。"""
    workspace = window.file_workspace
    spinner = spinner_for(workspace.change_refresh_button)
    assert spinner is not None
    workspace.refresh()
    assert not spinner.spinning
    assert window.status.text() == "已刷新文件与变更"


def test_every_refresh_entry_point_carries_a_spinner(window):
    """工作台里三处刷新的按钮都挂着同一个旋转器（换了图标就不转了）。"""
    workspace = window.file_workspace
    for button in (workspace.viewer_refresh_button, workspace.change_refresh_button,
                   workspace.change_prompt.refresh_button):
        assert spinner_for(button) is not None
        assert button.property("workspaceIcon") == "refresh"
