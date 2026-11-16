"""Workspace geometry stays centered, bounded and fully painted during resizing."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QMouseEvent, QPainter, QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QTabBar, QWidget

from test_desktop_redesign import app, window, settle
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_workspace import WorkspaceDragPreview, WorkspaceEdge


def open_workspace(window):
    window.resize(1600, 960)
    window.file_workspace.set_open(True)
    settle(window)
    return window.workspace_splitter, window.file_workspace


def pointer_move(edge, point):
    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(edge.mapFromGlobal(point)), QPointF(point),
                        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(edge, event)


def test_pointer_burst_commits_one_final_width_per_frame(window, monkeypatch):
    splitter, workspace = open_workspace(window)
    initial = splitter.sizes()[0]
    moves = []
    original = splitter.moveSplitter

    def moved(position, index):
        moves.append(position)
        original(position, index)

    monkeypatch.setattr(splitter, 'moveSplitter', moved)
    for offset in range(1, 97):
        splitter.request_resize(initial + offset)
    assert splitter.sizes()[0] == initial
    assert not moves
    QTest.qWait(60)
    assert moves == [initial + 96]
    assert splitter.sizes()[0] == initial + 96
    assert splitter.preferred_width == workspace.width()


def test_pointer_drag_shows_a_snapshot_preview_until_release(window, monkeypatch):
    """拖动期间面板本体不动，跟手的是一张位图预览；松手时一次落位。

    一次真实的改宽度要把两栏重画一遍（真机 44–67ms，一帧预算 16.7ms），逐帧
    跟随必然退化成 14.5 次/秒的步进 + 60~130ms 冻结（2026-11-15 录屏逐帧量到
    的就是这组数）。所以拖拽路径不逐帧调 `moveSplitter`，改铺快照：边界条带
    重绘实测 1.08ms/步，面板边缘仍然真的跟着指针走。
    """
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    initial = splitter.sizes()[0]
    origin = edge.mapToGlobal(edge.rect().center())
    committed = []
    original = splitter.moveSplitter
    monkeypatch.setattr(splitter, 'moveSplitter',
                        lambda position, index: (committed.append(position),
                                                 original(position, index)))
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    for delta in range(1, 81):
        pointer_move(edge, origin + QPoint(delta, 0))
    # 面板宽度没变，也没有任何落位请求被提交。
    assert splitter.sizes()[0] == initial
    assert not committed
    assert splitter._pending_position == initial + 80
    # 预览铺满分栏、落点跟着指针，预告线不再出场。
    preview = edge._preview_panel
    assert preview is not None and preview.isVisible()
    assert edge.drag_target() == initial + 80
    assert preview.geometry().topLeft() == splitter.mapTo(window, QPoint(0, 0))
    assert preview.size() == splitter.size()
    assert preview.split == initial + 80
    guide = edge._guide
    assert guide is None or not guide.isVisible()
    # 松手：一次提交、预览收起。
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    assert committed == [initial + 80]
    assert splitter.sizes()[0] == initial + 80
    assert not preview.isVisible()
    assert edge.drag_target() is None
    settle(window)
    assert window.transcript.geometry().right() == window.stage.width() - 1


def test_drag_falls_back_to_the_guide_line_when_the_preview_is_unavailable(window, monkeypatch):
    """两栏快照彻底抓不到（连抓屏也失败）时退回预告线，落位语义完全一致。"""
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    initial = splitter.sizes()[0]
    origin = edge.mapToGlobal(edge.rect().center())
    monkeypatch.setattr(type(edge), '_preview_needs_screen', staticmethod(lambda workspace: True))
    monkeypatch.setattr(WorkspaceDragPreview, '_screen_grab', staticmethod(lambda left, right: None))
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    for delta in range(1, 81):
        pointer_move(edge, origin + QPoint(delta, 0))
    assert splitter.sizes()[0] == initial
    assert edge.drag_target() is None
    guide = edge._guide
    assert guide is not None and guide.isVisible()
    target = splitter.mapTo(window, QPoint(initial + 80, 0)).x()
    assert abs(guide.geometry().center().x() - target) <= 1
    assert guide.height() == splitter.height()
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    assert splitter.sizes()[0] == initial + 80
    assert not guide.isVisible()


def test_web_page_in_front_switches_the_snapshot_to_screen_grab():
    """Chromium 的合成器抓不出位图（grab() 拿到黑图），但画面已被 DWM
    合成到屏幕上——所以网页页在前时快照改走抓屏路径，预览照常跟手。"""
    view = SimpleNamespace(isVisible=lambda: True)
    hidden = SimpleNamespace(isVisible=lambda: False)
    other = object()

    def workspace(current, browser_view, browser=True):
        page = SimpleNamespace(view=browser_view,
                               pages=SimpleNamespace(currentWidget=lambda: current))
        return SimpleNamespace(host=SimpleNamespace(
            file_workspace=SimpleNamespace(browser_page=page if browser else None)))

    assert WorkspaceEdge._preview_needs_screen(workspace(view, view)) is True
    assert WorkspaceEdge._preview_needs_screen(workspace(other, view)) is False
    assert WorkspaceEdge._preview_needs_screen(workspace(view, hidden)) is False
    assert WorkspaceEdge._preview_needs_screen(workspace(view, view, browser=False)) is False


def test_preview_snapshot_is_pinned_to_the_dragged_edge(window):
    """右栏快照贴着分界线画：拖动时面板内容跟着边缘走。

    旧画法把右栏快照锚在右外缘（"右外缘是窗口边、拖动时不动"）：变宽时
    边界与内容之间露出一段空白底色，变窄时标签栏被拦腰截断——2026-11-16
    用户录屏指出的就是这两样。改成贴边绘制后，快照内容到落点的偏移
    必须恒定（内容随指针平移），而不是钉死在右外缘。
    """
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    origin = edge.mapToGlobal(edge.rect().center())
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    pointer_move(edge, origin + QPoint(-120, 0))
    preview = edge._preview_panel
    assert preview is not None and preview.isVisible()

    tabs_row = workspace.tabs.mapTo(preview, QPoint(0, 0)).y() + workspace.tabs.height() // 2

    def first_content_column():
        """落点右起的第一个内容像素：面板左缘线（快照第 0 列）贴着落点画。"""
        image = QImage(preview.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            preview.render(painter, QPoint(), QRegion(), QWidget.RenderFlag(0))
        ground = preview._right_ground
        for x in range(preview.split, image.width()):
            color = image.pixelColor(x, tabs_row)
            if color != ground and (abs(color.red() - ground.red())
                                    + abs(color.green() - ground.green())
                                    + abs(color.blue() - ground.blue())) > 24:
                return x
        return image.width()

    split_a = preview.split
    assert first_content_column() == split_a
    pointer_move(edge, origin + QPoint(-220, 0))
    split_b = preview.split
    assert first_content_column() == split_b
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton)
    assert split_a - split_b == 100
    # 面板左缘线（快照第 0 列）始终落在当前落点上：内容贴着边界走。
    # 锚在右外缘的旧画法里，落点这一列是空白底色，边缘线钉在 width-快照宽 处。


def test_release_commits_pending_pointer_without_waiting_for_timer(window):
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    initial = splitter.sizes()[0]
    origin = edge.mapToGlobal(edge.rect().center())
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    for delta in range(1, 81):
        pointer_move(edge, origin + QPoint(delta, 0))
    assert splitter.sizes()[0] == initial
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    assert splitter.sizes()[0] == initial + 80
    assert splitter._pending_position is None
    settle(window)
    assert window.transcript.geometry().right() == window.stage.width() - 1
    assert QWidget.mouseGrabber() is not edge


@pytest.mark.parametrize('action', ['hide', 'expand', 'expand_restore', 'ungrab', 'window_resize'])
def test_pending_drag_cannot_move_a_closed_or_snapped_panel(window, action):
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    splitter.request_resize(splitter.sizes()[0] + 90)
    if action == 'hide':
        workspace.set_open(False)
    elif action in ('expand', 'expand_restore'):
        workspace.toggle_expanded()
        if action == 'expand_restore':
            workspace.toggle_expanded()
    elif action == 'window_resize':
        window.resize(window.width() + 100, window.height())
    else:
        QApplication.sendEvent(edge, QEvent(QEvent.Type.UngrabMouse))
    QApplication.processEvents()
    expected = splitter.sizes()
    QTest.qWait(60)
    assert splitter.sizes() == expected
    assert splitter._pending_position is None


def test_window_deactivation_commits_last_drag_and_releases_mouse(window):
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    initial = splitter.sizes()[0]
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    splitter.request_resize(initial + 60)
    QApplication.sendEvent(window, QEvent(QEvent.Type.WindowDeactivate))
    assert splitter.sizes()[0] == initial + 60
    assert splitter._pending_position is None
    assert QWidget.mouseGrabber() is not edge


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_maximized_workspace_paints_full_edges_and_restores_rounded_corners(window, mode):
    _, workspace = open_workspace(window)
    window.apply_theme(mode)
    window.showMaximized()
    settle(window)
    assert workspace.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    for delta in (20, -50, 100, -120):
        splitter = window.workspace_splitter
        splitter.moveSplitter(splitter.sizes()[0] + delta, 1)
        settle(window)
        image = QImage(workspace.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            workspace.render(painter, QPoint(), QRegion(), QWidget.RenderFlag(0))
        for x in (0, image.width() - 1):
            assert all(image.pixelColor(x, y).alpha() == 255 for y in range(image.height()))
    window.showNormal()
    settle(window)
    assert not workspace.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_browser_address_row_is_compact_in_normal_and_focused_states(window, mode):
    _, workspace = open_workspace(window)
    workspace.open_in_browser()
    window.apply_theme(mode)
    browser = workspace.browser_page
    bar = browser.findChild(QWidget, 'workspaceBrowserBar')
    settle(window)
    assert browser.url.height() == typography.ui_px(30)
    assert bar.height() <= max(browser.url.height(), browser.back_button.height()) + 12
    before = bar.height()
    browser.url.setFocus()
    browser.url.setText('https://example.com/a-long-path')
    browser.url.selectAll()
    settle(window)
    assert bar.height() == before
    # 文字选区走 `text_selection`（2026-11-16 拆出来的 token），不再用 `selected`。
    assert browser.url.palette().highlight().color() == theme.token_color('text_selection')


def center_y(widget, rect=None):
    area = widget.rect() if rect is None else rect
    return widget.mapToGlobal(area.topLeft()).y() + area.height() / 2


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('size', [12, 14, 18, 24])
def test_headers_and_toolbar_controls_share_vertical_centers_at_every_font_size(window, mode, size):
    _, workspace = open_workspace(window)
    workspace.open_in_browser()
    workspace.tabs.setTabText(0, 'DeepSeek 浏览器')
    workspace.new_tab()
    original = window.preferences
    try:
        window._preview_appearance(replace(original, theme=mode, chat_font_size=size),
                                   {'theme', 'chat_font_size'})
        settle(window)
        assert theme.current() == mode
        assert typography.ui_px(14) == size
        baseline = center_y(window.topbar)
        sidebar_header = window.findChild(QWidget, 'sidebarHeader')
        for header in (window.topbar, sidebar_header, workspace.header):
            assert header.height() == typography.ui_px(46)
            assert abs(center_y(header) - baseline) <= 1
        assert abs(center_y(window.chat_title) - baseline) <= 1
        for control in (workspace.open_button, workspace.expand_button, workspace.close_panel):
            assert abs(center_y(control) - baseline) <= 1
        for index in range(workspace.tabs.count()):
            rect = workspace.tabs.tabRect(index)
            assert abs(center_y(workspace.tabs, rect) - baseline) <= 1
            assert workspace.tabs.tabAt(rect.center()) == index
            close = workspace.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if close is not None:
                assert abs(center_y(close) - baseline) <= 1
        workspace.open_in_browser()
        settle(window)
        assert theme.current() == mode
        assert typography.ui_px(14) == size
        browser = workspace.browser_page
        bar = browser.findChild(QWidget, 'workspaceBrowserBar')
        for control in (browser.back_button, browser.forward_button, browser.url, browser.reload_button):
            assert control.isVisible()
            assert abs(center_y(control) - center_y(bar)) <= 1
        assert browser.url.height() >= browser.url.fontMetrics().height()
        # File preview has its own title row and must obey the same centering rule.
        path = window.project / 'header.txt'
        path.write_text('标题对齐检查', encoding='utf-8')
        workspace.open_file(path)
        settle(window)
        assert typography.ui_px(14) == size
        for control in (workspace.viewer_name, workspace.attach_button, workspace.save_button, workspace.more_button):
            if control.isVisible():
                assert abs(center_y(control) - center_y(workspace.viewer_bar)) <= 1
        assert workspace.viewer_name.height() >= workspace.viewer_name.fontMetrics().height()
    finally:
        window._appearance_controller.cancel(window)
        settle(window)
