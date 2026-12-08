"""Mouse and first-frame regressions for the embedded workbench."""
import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from test_desktop_redesign import app, window, settle  # noqa: F401
from test_desktop_redesign import settle
from codepulse.desktop.workspace.desktop_workspace import (
    CHAT_MIN_WIDTH, WORKSPACE_COLLAPSE_PULL, WORKSPACE_MIN_WIDTH, WorkspaceSplitter,
    WORKSPACE_SNAP_DISTANCE,
)


def drag_handle(splitter, distance):
    handle = splitter.handle(1)
    center = handle.rect().center()
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
    QTest.mouseMove(handle, center + QPoint(distance, 0), delay=20)
    QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=center + QPoint(distance, 0))


def move_pointer(widget, global_point):
    """把指针挪到某处并让这次移动事件落地。

    2026-11-17 起拖动逐帧真改宽度：指针挪到哪，面板当场就在哪（`settle` 里的
    30ms 足够合并窗口那次提交落地）。所以断言的是几何本身，不再是"指针要求的
    宽度"。
    """
    QTest.mouseMove(widget, widget.mapFromGlobal(global_point), delay=20)
    QApplication.processEvents()


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('catch_up_in_one_move', [False, True])
def test_drag_past_split_limit_snaps_full_and_reverse_restores_limit(window, mode, catch_up_in_one_move):
    window.apply_theme(mode)
    window.resize(1600, 960)
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    splitter, edge = window.workspace_splitter, workspace.divider
    maximum = splitter.maximum_workspace_width()
    initial_panel = splitter.sizes()[1]
    start = edge.rect().center()
    origin = edge.mapToGlobal(start)
    # 会话列能缩到的最窄宽度；从这里还要再拖 WORKSPACE_COLLAPSE_PULL 才收起。
    limit_delta = edge._column_floor(splitter) - splitter.sizes()[0]
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=start)
    # Ordinary movement first reaches the usable split limit. 这一段位移是**真的**
    # 在改宽度：面板当场吃到最大宽度，会话列停在下限（拖动中面板就跟手）。
    near = origin + QPoint(limit_delta, 0)
    move_pointer(edge, near)
    settle(window)
    assert not workspace.expanded
    assert splitter.sizes()[1] == maximum
    assert splitter.sizes()[0] == edge._column_floor(splitter)
    assert initial_panel < maximum
    # 越过上限一点点还不算收起：收起必须是一段明确的多余拖动。
    move_pointer(edge, origin + QPoint(limit_delta - WORKSPACE_COLLAPSE_PULL + 20, 0))
    settle(window)
    assert not workspace.expanded
    snapped = origin + QPoint(limit_delta - WORKSPACE_COLLAPSE_PULL - 5, 0)
    move_pointer(edge, snapped)
    settle(window)
    assert workspace.expanded
    assert splitter.sizes() == [0, splitter.width()]
    assert window.workspace_column.isHidden()
    assert splitter.preferred_width == maximum
    assert QWidget.mouseGrabber() is edge
    # Small reverse movements must not cause oscillation at the snap boundary.
    move_pointer(edge, snapped + QPoint(WORKSPACE_SNAP_DISTANCE - 5, 0))
    settle(window)
    assert workspace.expanded
    # After continuing farther left in full mode, a short reverse drag still
    # restores the split; it need not retrace the entire overshoot.
    snapped -= QPoint(120, 0)
    move_pointer(edge, snapped)
    settle(window)
    assert workspace.expanded
    restored = snapped + QPoint(WORKSPACE_SNAP_DISTANCE + 5, 0)
    move_pointer(edge, restored)
    settle(window)
    assert not workspace.expanded
    assert window.workspace_column.isVisible()
    assert splitter.sizes()[1] == maximum
    # Keep holding: the edge waits at the split limit while the pointer is
    # still to its left, including a brief reversal inside that gap.
    boundary = edge.mapToGlobal(start)
    assert restored.x() + 90 < boundary.x()
    catch_up_points = (() if catch_up_in_one_move else
                       (restored + QPoint(90, 0), restored + QPoint(40, 0),
                        boundary - QPoint(1, 0), boundary))
    for point in catch_up_points:
        move_pointer(edge, point)
        settle(window)
        assert not workspace.expanded
        assert splitter.sizes()[1] == maximum
        assert QWidget.mouseGrabber() is edge
        assert splitter.preferred_width == maximum
    # After catching up, movement resumes at the actual edge, without an
    # offset between the pointer and its original place in the drag grip.
    # 指针一旦追上边界，面板立刻从最大宽度往回缩（逐帧落位），不再等到松手。
    released = boundary + QPoint(90, 0)
    move_pointer(edge, released)
    settle(window)
    assert splitter.sizes()[1] == maximum - 90
    assert edge.drag_target() == splitter.sizes()[0]
    # The same held drag can still cross back into full mode normally.
    move_pointer(edge, boundary - QPoint(WORKSPACE_COLLAPSE_PULL + 5, 0))
    settle(window)
    assert workspace.expanded
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.mapFromGlobal(released))
    assert QWidget.mouseGrabber() is not edge


def test_slight_drag_near_the_split_limit_does_not_close_the_conversation(window):
    """轻微拖动只调宽、不收起。

    窄窗口里会话列被挤到（甚至低于）可缩下限，旧逻辑拿"当前位置比下限还窄"当
    收起判据，于是抓住分隔条轻推十几像素，整列就没了——录屏里"界面动一下就
    被直接关闭"的那一幕。收起必须是一段明确的多余拖动（WORKSPACE_COLLAPSE_PULL）。
    """
    window.resize(940, 960)
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    splitter, edge = window.workspace_splitter, workspace.divider
    floor = edge._column_floor(splitter)
    assert splitter.sizes()[0] <= floor          # 会话列一开始就在下限附近
    start = edge.rect().center()
    origin = edge.mapToGlobal(start)
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=start)
    for step in (10, 40, 90):
        move_pointer(edge, origin - QPoint(step, 0))
        settle(window)
        assert not workspace.expanded, step
        assert window.workspace_column.isVisible()
    move_pointer(edge, origin - QPoint(WORKSPACE_COLLAPSE_PULL + 30, 0))
    settle(window)
    assert workspace.expanded
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    settle(window)


def test_native_handle_hands_drag_to_fullscreen_edge_then_new_drag_restores(window):
    window.resize(1600, 960)
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    splitter, edge = window.workspace_splitter, workspace.divider
    maximum = splitter.maximum_workspace_width()
    handle = splitter.handle(1)
    point = handle.rect().center()
    origin = handle.mapToGlobal(point)
    distance = (edge._column_floor(splitter) - splitter.sizes()[0]
                - WORKSPACE_COLLAPSE_PULL - 5)
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=point)
    move_pointer(edge, origin + QPoint(distance, 0))
    settle(window)
    assert workspace.expanded
    assert not handle.isVisible()
    assert edge.isVisible()
    assert QWidget.mouseGrabber() is edge
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton,
                       pos=edge.mapFromGlobal(origin + QPoint(distance, 0)))
    assert QWidget.mouseGrabber() is not edge
    assert window._settings.value('workspace/width', type=int) == maximum
    # The full-width surface still has a working mouse target after release.
    point = edge.rect().center()
    origin = edge.mapToGlobal(point)
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=point)
    restored = origin + QPoint(WORKSPACE_SNAP_DISTANCE + 5, 0)
    move_pointer(edge, restored)
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.mapFromGlobal(restored))
    settle(window)
    assert not workspace.expanded
    assert splitter.sizes()[1] == maximum
    # Releasing before the pointer has caught up must not constrain a new
    # drag that starts on the restored edge.
    point = edge.rect().center()
    origin = edge.mapToGlobal(point)
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=point)
    move_pointer(edge, origin + QPoint(80, 0))
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.mapFromGlobal(origin + QPoint(80, 0)))
    settle(window)
    assert splitter.sizes()[1] == maximum - 80
    workspace.set_open(False)
    workspace.set_open(True)
    settle(window)
    assert splitter.sizes()[1] == maximum - 80


@pytest.mark.parametrize('waiting_for_edge', [False, True])
def test_closing_panel_during_a_drag_releases_the_mouse(window, waiting_for_edge):
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    edge = workspace.divider
    if waiting_for_edge:
        workspace.toggle_expanded()
        settle(window)
    point = edge.rect().center()
    origin = edge.mapToGlobal(point)
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=point)
    if waiting_for_edge:
        move_pointer(edge, origin + QPoint(WORKSPACE_SNAP_DISTANCE + 5, 0))
        settle(window)
        assert not workspace.expanded
        assert edge._awaiting_rejoin
    assert QWidget.mouseGrabber() is edge
    workspace.set_open(False)
    settle(window)
    assert QWidget.mouseGrabber() is not edge
    assert edge._drag_x is None
    assert not edge._awaiting_rejoin
    # Balance the synthetic button press after the hidden widget lost its grab.
    QTest.mouseRelease(window, Qt.MouseButton.LeftButton)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_splitter_drag_can_enlarge_and_shrink_the_workbench(window, mode):
    window.apply_theme(mode)
    window.resize(1600, 960)
    window.file_workspace.set_open(True)
    settle(window)
    splitter = window.workspace_splitter
    initial = splitter.sizes()[1]
    drag_handle(splitter, -120)
    settle(window)
    assert splitter.sizes()[1] >= initial + 100
    larger = splitter.sizes()[1]
    # 往右缩 60px：仍在策略下限之上，正常缩。
    drag_handle(splitter, 60)
    settle(window)
    assert splitter.sizes()[1] <= larger - 50
    preferred = splitter.sizes()[1]
    assert preferred >= WORKSPACE_MIN_WIDTH
    assert splitter.preferred_width == preferred
    assert window._settings.value('workspace/width', type=int) == preferred
    workspace = window.file_workspace
    for opened in (False, True):
        workspace.set_open(opened)
        settle(window)
    workspace.expand_button.click()
    settle(window)
    assert workspace.expanded
    assert splitter.sizes()[0] == 0
    workspace.expand_button.click()
    settle(window)
    assert not workspace.expanded
    assert splitter.sizes()[1] == preferred


def test_temporary_window_clamp_keeps_the_dragged_width(window):
    window.resize(1920, 960)
    window.file_workspace.set_open(True)
    settle(window)
    splitter = window.workspace_splitter
    drag_handle(splitter, -220)
    settle(window)
    preferred = splitter.sizes()[1]
    assert preferred > 720
    window.resize(940, 960)
    settle(window)
    # The navigation stays open at its chosen width in a narrow window. The
    # remaining column may be too small for both panes' preferred minimums.
    assert window.navigation_sidebar.isVisible()
    assert window.navigation_sidebar.width() == 258
    available = splitter.width() - splitter.handleWidth()
    # 窄窗口里右侧栏守住自己的最窄宽度，会话列被压到 390 以下。
    assert splitter.sizes()[0] >= min(CHAT_MIN_WIDTH, available - WORKSPACE_MIN_WIDTH)
    assert splitter.preferred_width == preferred
    window.resize(1920, 960)
    settle(window)
    assert splitter.sizes()[1] == preferred


def test_panel_can_be_dragged_down_to_the_narrow_floor(window):
    """面板最窄就是 `WORKSPACE_MIN_WIDTH`（360），再往右拖也不动。

    这里曾经有第二道"策略下限"640（理由是网页响应式断点）：用户否掉了——
    窄条预览本身就是右栏的用法之一，能缩到多窄由用户决定。所以拖动到 360
    就到底，落盘的宽度也停在这里。
    """
    window.resize(1600, 960)
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    splitter, edge = window.workspace_splitter, workspace.divider
    start = edge.rect().center()
    origin = edge.mapToGlobal(start)
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=start)
    move_pointer(edge, origin + QPoint(600, 0))
    settle(window)
    assert splitter.sizes()[1] == WORKSPACE_MIN_WIDTH
    # 继续往右拖：几何一点不动（不是"慢一点动"）。
    move_pointer(edge, origin + QPoint(1200, 0))
    settle(window)
    assert splitter.sizes()[1] == WORKSPACE_MIN_WIDTH
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton,
                       pos=edge.mapFromGlobal(origin + QPoint(1200, 0)))
    settle(window)
    assert splitter.preferred_width == WORKSPACE_MIN_WIDTH
    assert window._settings.value('workspace/width', type=int) == WORKSPACE_MIN_WIDTH
    assert edge._drag_x is None


def test_narrow_window_keeps_the_panel_at_its_floor(window):
    """窄窗口里两侧都装不下理想宽度时，面板停在自己的最窄宽度，会话列照常可用。"""
    window.resize(940, 860)
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    splitter = window.workspace_splitter
    panel_min, panel_max = splitter.width_limits()
    available = splitter.width() - splitter.handleWidth()
    assert available - CHAT_MIN_WIDTH < WORKSPACE_MIN_WIDTH      # 确实放不下两个下限
    assert panel_min == WORKSPACE_MIN_WIDTH
    assert panel_min <= panel_max
    assert splitter.sizes()[1] <= panel_max
    assert splitter.sizes()[0] > 0
    # 窗口恢复后回到默认的"对半分"，用户记住的宽度没被这次临时钳制改写。
    window.resize(1600, 860)
    settle(window)
    assert splitter.sizes()[1] >= WORKSPACE_MIN_WIDTH
    assert splitter.preferred_width == 0


def test_saved_width_below_the_floor_is_clamped_up_when_the_panel_opens(window):
    """老版本存下来的过窄宽度（200）不能把面板重新开成一条缝。"""
    window.resize(1600, 960)
    window._settings.setValue('workspace/width', 200)
    splitter = window.workspace_splitter
    splitter.preferred_width = 200
    window.file_workspace.set_open(True)
    settle(window)
    assert splitter.sizes()[1] == WORKSPACE_MIN_WIDTH
    # 记住的值保持原样：这是一次显示时的钳制，不是用户的选择。
    assert splitter.preferred_width == 200


def test_stale_floor_sized_memory_is_treated_as_unset(window):
    """旧版本"撞 640 下限"存下来的宽度不算用户的选择，升级后回到对半分默认。"""
    settings = window._settings
    settings.setValue('workspace/width', 640)
    settings.setValue('workspace/widthScheme', 1)
    assert WorkspaceSplitter._remembered_width(settings) == 0
    assert settings.value('workspace/width', type=int) == 0
    assert settings.value('workspace/widthScheme', type=int) == 2
    # 口径升上来之后，用户拖到哪儿就记哪儿（640 也是合法选择）。
    settings.setValue('workspace/width', 640)
    assert WorkspaceSplitter._remembered_width(settings) == 640


def test_workspace_header_clicks_do_not_leave_a_focus_background(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    for action in (workspace.expand_button, workspace.close_panel):
        assert action.focusPolicy() == Qt.FocusPolicy.TabFocus
    QTest.mouseClick(workspace.expand_button, Qt.MouseButton.LeftButton)
    QTest.mouseMove(workspace.header, QPoint(2, 2))
    settle(window)
    assert not workspace.expand_button.hasFocus()
    # Both controls paint the same neutral background when the pointer leaves.
    expand = workspace.expand_button.grab().toImage()
    close = workspace.close_panel.grab().toImage()
    assert expand.pixelColor(3, 13) == close.pixelColor(3, 13)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_workspace_toggle_uses_toolbar_feedback_without_a_latched_background(window, mode):
    from dataclasses import replace
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtWidgets import QStyle, QStyleOptionButton
    from codepulse.desktop.theme import desktop_theme as theme

    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'})
    window.raise_()
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window)
    workspace = window.file_workspace
    action = workspace.toggle_button
    workspace.set_open(False)
    settle(window)

    def background(state):
        # Render the real button stylesheet with explicit native states so
        # unrelated divider tests cannot affect this through the OS pointer.
        option = QStyleOptionButton()
        action.initStyleOption(option)
        option.state = QStyle.StateFlag.State_Enabled | state
        if action.isChecked():
            option.state |= QStyle.StateFlag.State_On
        pixels = QImage(action.size(), QImage.Format.Format_ARGB32_Premultiplied)
        pixels.fill(theme.token_color('topbar'))
        with QPainter(pixels) as painter:
            action.style().drawControl(QStyle.ControlElement.CE_PushButton, option, painter, action)
        return pixels.pixelColor(3, action.height() // 2)

    for opened in (True, False, True):
        assert background(QStyle.StateFlag.State_MouseOver) == theme.token_color('hover')
        assert background(QStyle.StateFlag.State_Sunken) == theme.token_color('selected')
        # 面板打开时顶栏这枚开关是隐藏的（收起入口改由面板自己的标题栏承担），
        # 隐藏控件收不到 QTest 的鼠标事件，所以走 click() 的同一条 toggled 路径。
        assert action.isHidden() == workspace.requested_open
        action.click()
        QTest.mouseMove(window.destination_title, QPoint(2, 2))
        settle(window)
        assert workspace.requested_open == action.isChecked() == opened
        assert not action.hasFocus()
        assert background(QStyle.StateFlag.State_None) == theme.token_color('topbar')

    workspace.set_open(False)
    settle(window)
    action.setFocus(Qt.FocusReason.TabFocusReason)
    settle(window)
    assert action.hasFocus()
    assert background(QStyle.StateFlag.State_HasFocus) == theme.token_color('hover')


def test_loading_indicator_does_not_resize_the_browser_viewport(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_in_browser()
    browser = workspace.browser_page
    # A widget placeholder tests Qt layout changes without relying on network.
    viewport = QWidget()
    browser.pages.addWidget(viewport)
    browser.pages.setCurrentWidget(viewport)
    settle(window)
    geometry = viewport.geometry()
    for loading in (True, False, True, False):
        if loading:
            browser._load_started()
        else:
            browser.progress.hide()
        settle(window)
        assert viewport.geometry() == geometry
        assert browser.progress.width() == browser.pages.width()


@pytest.fixture
def prewarmed(app):
    from codepulse.desktop.workspace.desktop_workspace_browser import discard_prewarmed_view, prewarm_web_engine
    prewarm_web_engine()
    yield
    discard_prewarmed_view()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_startup_browser_is_parented_before_the_first_panel_open(prewarmed, window):
    from codepulse.desktop.workspace import desktop_workspace_browser
    browser = window.file_workspace.browser_page
    assert browser.view is not None
    assert desktop_workspace_browser._prewarmed is None
    view = browser.view
    assert view.window() is window
    assert browser.pages.currentWidget() is browser.empty
    assert window.file_workspace.isHidden()
    class SurfaceTrace(QObject):
        def __init__(self):
            super().__init__(window)
            self.recreations = []

        def eventFilter(self, watched, event):
            if event.type() in (QEvent.Type.WinIdChange, QEvent.Type.Hide):
                self.recreations.append(event.type())
            return False

    trace = SurfaceTrace()
    window.installEventFilter(trace)
    original_id = window.internalWinId()
    window.file_workspace.set_open(True)
    window.file_workspace.open_in_browser()
    settle(window)
    assert browser.view is view
    assert browser.pages.currentWidget() is browser.empty
    page = window.project / 'first-navigation.html'
    page.write_text('<title>First navigation</title><h1>Ready</h1>', encoding='utf-8')
    browser.open_path(page)
    for _ in range(240):
        QTest.qWait(50)
        if view.title() == 'First navigation' and not browser._loading:
            break
    assert view.title() == 'First navigation'
    assert not browser._loading
    assert not trace.recreations
    assert window.internalWinId() == original_id


def test_workbench_tabs_keep_one_shared_width(window):
    """短标题的标签不能被挤窄，改标题也不能让整排标签重排。"""
    window.resize(1600, 960)
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    tabs = workspace.tabs
    added = [tabs.addTab(title) for title in ('文件', '新标签页')]
    settle(window)
    widths = [tabs.tabRect(index).width() for index in range(tabs.count())]
    # 点「打开终端」会把首页标题换成终端名；等宽必须是常量，否则整排标签
    # 一起变宽，用户看到的就是面板闪一下。
    tabs.setTabText(added[1], 'xterm-256color')
    settle(window)
    resized = [tabs.tabRect(index).width() for index in range(tabs.count())]
    for index in reversed(added):
        tabs.removeTab(index)
    settle(window)
    from codepulse.desktop.theme.desktop_typography import ui_px

    # 每个页签按自身标题长度自适应，但必须受 [64, 156] 封顶约束，且修改某页签标题时
    # 其余无关页签的宽度不能跟着跳动。
    assert all(ui_px(64) <= w <= ui_px(156) for w in widths), widths
    assert all(ui_px(64) <= w <= ui_px(156) for w in resized), resized
    assert all(abs(before - after) <= 1 for before, after in zip(widths[:-1], resized[:-1])), (widths, resized)


def test_local_file_link_opens_the_workbench_preview_not_the_browser(window):
    """点本地文件路径，跟「文件」标签打开的是同一个视图。

    本地 txt/json 交给 Chromium 之后，JSON 由它自己的查看器接管：地址栏下面
    会多出一条自带样式的「Pretty-print」工具条和白底内容区，跟工作面的行号、
    等宽高亮、主题底色是两套观感（用户口径："右侧面板不好看"）。本地文件
    因此一律转 `open_file`，浏览器标签只留给网址。
    """
    from PySide6.QtCore import QUrl

    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    target = window.project / 'mcp.json'
    target.write_text('{"mcpServers": {"rea": {"command": "cmd.exe"}}}', encoding='utf-8')
    browsers = len(workspace._browser_pages)
    workspace.open_url(QUrl.fromLocalFile(str(target)))
    for _ in range(120):
        QTest.qWait(50)
        if workspace._preview_kind == 'text' and 'mcpServers' in workspace.text.toPlainText():
            break
    assert workspace._tab_kind(workspace.tabs.currentIndex()) == workspace.TAB_FILE
    assert workspace.active_path == target.resolve()
    assert 'mcpServers' in workspace.text.toPlainText()
    # 没有为这个文件新开浏览器页：白条与白底内容根本没有机会出现。
    assert len(workspace._browser_pages) == browsers


def test_local_file_path_answers_only_for_files(tmp_path):
    """URL/目录/不存在的路径都不算"能打开的文件"，仍旧归浏览器。"""
    from PySide6.QtCore import QUrl

    from codepulse.desktop.workspace.desktop_workspace_browser import local_file_path

    folder = tmp_path / 'folder'
    folder.mkdir()
    page = tmp_path / 'a.json'
    page.write_text('{}', encoding='utf-8')
    assert local_file_path(str(page), tmp_path) == page
    assert local_file_path(QUrl.fromLocalFile(str(page)).toString(), tmp_path) == page
    assert local_file_path('a.json', tmp_path) == page
    assert local_file_path('https://example.com/a.json', tmp_path) is None
    assert local_file_path(str(folder), tmp_path) is None
    assert local_file_path(str(tmp_path / 'missing.json'), tmp_path) is None
    assert local_file_path('', tmp_path) is None


def test_web_link_still_lands_in_the_browser_tab(window):
    """分流只针对磁盘上的文件：网址仍旧进浏览器标签。"""
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    workspace.open_url('http://127.0.0.1:1/somewhere')
    settle(window)
    assert workspace._tab_kind(workspace.tabs.currentIndex()) == workspace.TAB_BROWSER
    assert workspace.browser_page.url.text() == 'http://127.0.0.1:1/somewhere'


def test_narrow_address_bar_still_starts_at_the_head_of_the_link(window):
    """面板一窄，地址栏也不能只剩尾巴。

    `QLineEdit.setText` 会把光标停在末尾，可见区跟着滚到尾部：宽面板里同一个
    地址是完整的，窄面板里就只剩 `…t_5307_17947333849` 这种碎片，连在哪个站
    都看不出来（2026-11-18 用户截图）。程序写入地址之后必须把显示拨回开头，
    页面加载完 `urlChanged` 又写一次的这条路径同样要拨。
    """
    from PySide6.QtCore import QUrl
    from PySide6.QtWidgets import QLineEdit

    link = 'https://news.sina.cn/zt_d/subject_5307_17947333849'
    # 机制本身：光 setText，光标停在末尾——这就是那段尾巴的来处。
    plain = QLineEdit()
    plain.setText(link)
    assert plain.cursorPosition() == len(link)

    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    workspace.open_url(link)
    settle(window)
    page = workspace.browser_page
    field = page.url
    field.clearFocus()          # 用户没在地址栏里编辑，焦点在别处
    field.resize(160, 30)       # 窄面板：地址放不下
    # 两条写入路径都要拨回开头：点链接这一下，以及页面加载完 urlChanged 那次。
    assert field.cursorPosition() == 0
    page._url_changed(QUrl(link))
    settle(window)
    assert field.text() == link
    assert field.cursorPosition() == 0


def test_missing_local_file_link_reports_instead_of_opening_the_browser(window):
    """链接指向的文件已经不在了：状态栏说清楚，不要交给浏览器铺白屏。

    正文里的文件名是**渲染那一刻**解析成绝对地址的，点到之前文件可能已经被
    移走。Chromium 拿到一个不存在的 `file://` 只会给一页空白，看着像应用坏了。
    """
    from PySide6.QtCore import QUrl

    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    browsers = len(workspace._browser_pages)
    workspace.open_url(QUrl.fromLocalFile(str(window.project / 'gone-report.md')))
    settle(window)
    assert workspace._tab_kind(workspace.tabs.currentIndex()) != workspace.TAB_BROWSER
    assert len(workspace._browser_pages) == browsers
    assert 'gone-report.md' in window.status.text()


def test_normalize_browser_url_and_origin_helpers():
    from PySide6.QtCore import QUrl

    from codepulse.desktop.workspace.desktop_workspace_browser import (
        browser_url_origin,
        normalize_browser_url,
    )

    assert normalize_browser_url('HTTP://LocalHost:3000') == 'http://localhost:3000/'
    assert normalize_browser_url('http://localhost:3000/') == 'http://localhost:3000/'
    assert normalize_browser_url('http://localhost:80/') == 'http://localhost/'
    assert normalize_browser_url('https://example.com:443/docs?a=1#top') == 'https://example.com/docs?a=1#top'
    assert normalize_browser_url('http://[::1]:3000/') == 'http://[::1]:3000/'
    assert browser_url_origin(QUrl('http://localhost:3000/login')) == ('http', 'localhost', 3000)
    assert browser_url_origin(QUrl('http://localhost:8090/#/')) == ('http', 'localhost', 8090)
    assert browser_url_origin(QUrl('https://example.com:443/a')) == ('https', 'example.com', -1)


def test_open_url_opens_separate_tabs_for_different_links_and_switches_back(window, monkeypatch):
    from PySide6.QtCore import QUrl

    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)

    workspace.open_url('http://127.0.0.1:3000')
    settle(window)
    assert workspace.tabs.count() == 1
    first_browser = workspace.browser_page
    # Simulate an SPA redirect to /login?redirect=/dashboard on the same origin.
    monkeypatch.setattr(first_browser, 'current_url', lambda: QUrl('http://127.0.0.1:3000/login?redirect=/dashboard'))
    assert first_browser.matches_url(QUrl('http://127.0.0.1:3000'))

    workspace.open_url('http://127.0.0.1:8090')
    settle(window)
    assert workspace.tabs.count() == 2
    assert workspace.tabs.currentIndex() == 1
    second_browser = workspace.browser_page
    assert second_browser is not first_browser
    assert first_browser.matches_url(QUrl('http://127.0.0.1:3000'))
    assert second_browser.matches_url(QUrl('http://127.0.0.1:8090/'))

    # Clicking the first link again switches back without opening a duplicate tab or reloading.
    reloaded = []
    monkeypatch.setattr(first_browser, 'open_path', reloaded.append)
    workspace.open_url('http://127.0.0.1:3000')
    settle(window)
    assert workspace.tabs.count() == 2
    assert workspace.tabs.currentIndex() == 0
    assert workspace.browser_page is first_browser
    assert reloaded == []

    # Trailing slash variant still matches and switches back to the second tab.
    workspace.open_url('http://127.0.0.1:8090/')
    settle(window)
    assert workspace.tabs.count() == 2
    assert workspace.tabs.currentIndex() == 1
    assert workspace.browser_page is second_browser


def test_open_url_reuses_blank_tab_and_evicts_lru_at_tab_limit(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)

    workspace.open_in_browser()
    blank = workspace.browser_page
    assert blank.is_blank()
    workspace.open_url('http://127.0.0.1:3001')
    settle(window)
    assert workspace.tabs.count() == 1
    assert workspace.browser_page is blank
    assert not blank.is_blank()

    for port in (3002, 3003, 3004):
        workspace.open_url(f'http://127.0.0.1:{port}')
        settle(window)
    assert workspace.tabs.count() == 4
    assert workspace.tabs.currentIndex() == 3

    # Touch tab 0 (3001) so tab 1 (3002) becomes the least-recently-used tab.
    workspace.open_url('http://127.0.0.1:3001')
    settle(window)
    assert workspace.tabs.currentIndex() == 0
    lru_browser = workspace._tab_payload(1)

    workspace.open_url('http://127.0.0.1:3005')
    settle(window)
    assert workspace.tabs.count() == 4
    assert workspace.tabs.currentIndex() == 1
    assert workspace.browser_page is lru_browser
    assert workspace._tab_payload(0).url.text() == 'http://127.0.0.1:3001'
    assert workspace._tab_payload(3).url.text() == 'http://127.0.0.1:3004'


def test_open_url_reloads_matched_tab_after_load_failure(window, monkeypatch):
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)

    workspace.open_url('http://127.0.0.1:1/fail')
    settle(window)
    failed_browser = workspace.browser_page
    failed_browser._load_finished(False)
    assert failed_browser.needs_reload()

    workspace.open_url('http://127.0.0.1:2/other')
    settle(window)
    assert workspace.tabs.currentIndex() == 1

    calls = []
    orig_open_path = failed_browser.open_path
    monkeypatch.setattr(failed_browser, 'open_path', lambda raw: (calls.append(raw), orig_open_path(raw)))
    workspace.open_url('http://127.0.0.1:1/fail')
    settle(window)
    assert workspace.tabs.currentIndex() == 0
    assert calls == ['http://127.0.0.1:1/fail']
    assert not failed_browser._load_failed
