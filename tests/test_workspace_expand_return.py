"""展开工作台之后：内容区自己铺底，且有一条看得见、点得动的回头路。

两条不变量都来自 2026-11-18 的录屏（拖动会话列 → 收起 → 展开 3D 预览）：

1. 拖动/收起的那几帧里，右侧面板的内容区整块透出桌面壁纸（连桌面图标都在）。
   面板的底只有 `FileWorkspace.paintEvent` 在画，内容区却全是子控件；子控件
   没画到的那块没人填，半透明窗口就漏桌面。`CanvasPane` / `CanvasSplitter`
   把这条补上：**任何一帧里，内容区都不许依赖子控件来遮底**。
2. 会话列整列收起后，唯一能点到的还原入口是标题栏最右那枚 ⤢，分隔条又已经
   贴到侧栏右缘。收起来之后必须有一个位置明确、能点、Esc 也认的退路。
"""
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest

from test_desktop_redesign import app, window, settle
from test_workspace_drag_frames import open_workspace

from codepulse.desktop.theme import desktop_theme as theme


def canvas_color():
    return theme.token_color('canvas')


def test_expanded_workspace_reveals_the_way_back(window):
    """收起前没有「返回对话」；展开后它就在标题栏最左边。"""
    splitter, workspace = open_workspace(window)
    assert workspace.back_button.isHidden()
    workspace.toggle_expanded()
    settle(window)
    assert workspace.expanded
    assert window.workspace_column.isHidden()
    assert not workspace.back_button.isHidden()
    # 位置本身就是提示：标题栏最左边（「项目工作台」这个标签本身是隐藏的），
    # 比之前藏在最右侧那排图标里好找。
    back_x = workspace.back_button.mapTo(workspace, QPoint(0, 0)).x()
    tabs_x = workspace.tabs.mapTo(workspace, QPoint(0, 0)).x()
    assert back_x < tabs_x


def test_back_button_brings_the_conversation_back(window):
    splitter, workspace = open_workspace(window)
    workspace.toggle_expanded()
    settle(window)
    QTest.mouseClick(workspace.back_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert not workspace.expanded
    assert not window.workspace_column.isHidden()
    assert workspace.back_button.isHidden()
    # 会话列回来了，面板也该退回它记住的宽度，而不是继续吃满整窗。
    assert splitter.sizes()[0] >= 0
    assert workspace.width() <= splitter.maximum_workspace_width()


def test_escape_returns_from_the_expanded_workspace(window):
    """预览里焦点在 Chromium 里时拿不到按键，但 Esc 至少要在面板自己身上认。"""
    splitter, workspace = open_workspace(window)
    workspace.toggle_expanded()
    settle(window)
    workspace._escape()
    settle(window)
    assert not workspace.expanded
    assert not window.workspace_column.isHidden()


def test_content_area_paints_its_own_ground_when_the_pages_are_blank(window):
    """页面栈没画东西的那一帧，查看栏以下必须是面板底色，不许透桌面。"""
    splitter, workspace = open_workspace(window)
    workspace.pages.hide()
    settle(window)
    image = workspace.viewer.grab().toImage()
    middle = image.pixelColor(image.width() // 2, image.height() // 2)
    assert middle.alpha() == 255
    assert middle.rgb() == canvas_color().rgb()


def test_splitter_body_paints_its_own_ground(window):
    """两侧都藏起来（拖动中常见的空窗）时分隔条那块也得是实心面板底。"""
    splitter, workspace = open_workspace(window)
    workspace.explorer.hide()
    workspace.viewer.hide()
    settle(window)
    image = workspace.body.grab().toImage()
    middle = image.pixelColor(image.width() // 2, image.height() // 2)
    assert middle.alpha() == 255
    assert middle.rgb() == canvas_color().rgb()
