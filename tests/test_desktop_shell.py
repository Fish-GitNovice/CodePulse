"""Independent window chrome, project context and aligned pane headers."""
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import pytest

from test_desktop_redesign import app, window, settle  # noqa: F401
from test_desktop_redesign import settle


def origin(widget, window):
    return widget.mapTo(window, QPoint())


def test_synchronous_layout_consumes_pending_resize_request(window):
    window._compose_relayout.start()
    window._layout_stage()
    assert not window._compose_relayout.isActive()


def test_titlebar_menu_background_drags_without_intercepting_controls(window, monkeypatch):
    from unittest.mock import Mock

    window.showNormal()
    settle(window)
    bar = window.window_bar
    move = Mock(return_value=True)
    monkeypatch.setattr(type(window.windowHandle()), 'startSystemMove', move)
    blank = next(QPoint(x, y) for y in range(1, bar.menus.height())
                 for x in range(1, bar.menus.width()) if bar.menus.actionAt(QPoint(x, y)) is None)
    QTest.mouseClick(bar.menus, Qt.MouseButton.LeftButton, pos=blank)
    move.assert_called_once_with()
    move.reset_mock()
    QTest.mouseClick(bar.menus, Qt.MouseButton.RightButton, pos=blank)
    move.assert_not_called()
    QTest.mouseClick(bar.menus, Qt.MouseButton.LeftButton,
                     pos=bar.menus.actionGeometry(bar.file_menu.menuAction()).center())
    assert bar.file_menu.isVisible()
    move.assert_not_called()
    bar.file_menu.close()
    was_hidden = window.navigation_sidebar.is_collapsed()
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    assert window.navigation_sidebar.is_collapsed() != was_hidden
    assert window.left_rail.isVisible()
    move.assert_not_called()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton,
                     pos=QPoint(bar.menus.geometry().right()+20, bar.height()//2))
    move.assert_called_once_with()


def test_titlebar_menu_background_double_click_toggles_maximize(window):
    window.showNormal()
    settle(window)
    menus = window.window_bar.menus
    blank = next(QPoint(x, y) for y in range(1, menus.height())
                 for x in range(1, menus.width()) if menus.actionAt(QPoint(x, y)) is None)
    QTest.mouseDClick(menus, Qt.MouseButton.LeftButton, pos=blank)
    settle(window)
    assert window.isMaximized()
    QTest.mouseDClick(menus, Qt.MouseButton.LeftButton, pos=blank)
    settle(window)
    assert not window.isMaximized()


def test_workspace_header_blank_area_does_not_drag_the_window(window, monkeypatch):
    """标题栏只有最上面那条 window_bar；内容区表头（标题行）不拖动窗口。

    曾经 TopBar 也挂了 `startSystemMove`，于是点标题行空白处会把最大化的
    窗口拽下来，看起来像"窗口莫名缩小"。
    """
    from unittest.mock import Mock

    window.showNormal()
    settle(window)
    bar = window.topbar
    move = Mock(return_value=True)
    monkeypatch.setattr(type(window.windowHandle()), 'startSystemMove', move)
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton,
                     pos=QPoint(bar.width()//2, bar.height()//2))
    move.assert_not_called()
    QTest.mouseDClick(bar, Qt.MouseButton.LeftButton,
                      pos=QPoint(bar.width()//2, bar.height()//2))
    settle(window)
    move.assert_not_called()
    assert not window.isMaximized()


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('expanded_state', ['maximized', 'fullscreen'])
def test_expanded_window_has_complete_corners_and_restores_rounding(window, mode, expanded_state):
    window.apply_theme(mode)
    window.showNormal()
    settle(window)
    assert window._window_corner_radius() > 0
    assert not window._window_path().contains(QPointF(0, 0))
    if expanded_state == 'maximized':
        window.showMaximized()
    else:
        window.showFullScreen()
    settle(window)
    assert window._window_corner_radius() == 0
    image = window.grab().toImage()
    scale = image.devicePixelRatio()
    for x in (0, window.width()-1):
        for y in (0, window.height()-1):
            assert window._window_path().contains(QPointF(x, y))
            assert image.pixelColor(round(x*scale), round(y*scale)).alpha() == 255
    # The last physical pixel row must continue the panel background, with no
    # outer stroke or translucent gap along the bottom at any display scale.
    for x in (window.navigation_sidebar.width()//2, window.width()//2, window.width()-2):
        physical_x = round(x*scale)
        assert image.pixelColor(physical_x, image.height()-1) == image.pixelColor(
            physical_x, image.height()-4)
    window.toggle_maximized()
    settle(window)
    assert not window.isMaximized() and not window.isFullScreen()
    assert window._window_corner_radius() > 0
    assert not window._window_path().contains(QPointF(0, 0))


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_three_columns_have_independent_aligned_headers(window, mode):
    window.resize(1660, 960)
    window.apply_theme(mode)
    window.file_workspace.set_open(True)
    settle(window)
    side = window.navigation_sidebar
    conversation = window.topbar
    files = window.file_workspace.header
    sidebar_header = window.sidebar_navigation.sidebar_header
    rail = window.left_rail
    assert rail.isVisible() and side.isVisible() and files.isVisible()
    assert origin(side, window).x() == 0
    assert side.isAncestorOf(rail)
    assert origin(rail, window).x() == 0
    assert origin(side, window).x() + side.width() == origin(conversation, window).x()
    assert origin(files, window).x() > origin(conversation, window).x()
    assert origin(sidebar_header, window).y() == origin(conversation, window).y() == origin(files, window).y()
    assert sidebar_header.height() == conversation.height() == files.height() == 36
    assert window.window_bar.height() == origin(files, window).y()
    assert window.window_controls.parentWidget() is window.window_bar
    # tabs 在可滚动包装 `_TabStripViewport` 内，仍在文件区标题栏内。
    assert files.isAncestorOf(window.file_workspace.tabs)
    # view_modes 在重设计后住进 viewer_bar 内的 secondary_controls 子容器，
    # 这里锁"仍在查看栏内"这一语义，不锁中间容器。
    assert window.file_workspace.viewer_bar.isAncestorOf(window.file_workspace.view_modes)
    assert window.file_workspace.findChild(type(files), 'artifactHeader') is None


def test_settings_remains_reachable_with_sidebar_collapsed_and_preserves_draft(window):
    window.input.setPlainText('保留当前草稿')
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.navigation_sidebar.is_collapsed()
    assert window.left_rail.isVisible()
    next(action for action in window.window_bar.file_menu.actions() if action.text().startswith('设置')).trigger()
    settle(window)
    assert window._settings_dialog is not None
    assert window.sidebar_navigation.settings_destination.isChecked()
    # 设置页不再提供「返回对话」按钮；再次触发设置入口即可回到对话。
    window.open_settings()
    settle(window)
    assert window._settings_dialog is None
    assert window.input.toPlainText() == '保留当前草稿'
    assert not window.sidebar_navigation.settings_destination.isChecked()
    window._toggle_sidebar()
    settle(window)
    assert window.sidebar_navigation.settings_destination.isVisible()


def test_narrow_sidebar_toggle_keeps_open_files(window):
    path = window.project / 'sample.py'
    path.write_text('value = 1\n', encoding='utf-8')
    window.file_workspace.open_file(path)
    window.resize(940, 640)
    settle(window)
    # 导航栏不再随窗口宽度自动收起；显隐只归工具栏开关。
    assert window.navigation_sidebar.isVisible()
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.navigation_sidebar.is_collapsed()
    assert window.left_rail.isVisible()
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.navigation_sidebar.isVisible()
    assert window.session_search.isVisible()
    assert not hasattr(window.sidebar_navigation, "header_search")
    assert path in window.file_workspace.paths


def test_menu_commands_edit_the_actual_input_and_reach_shortcuts(window):
    window._set_chat_mode(True)
    window.input.setPlainText('第一行\n第二行')
    window.activateWindow()
    window.input.setFocus()
    window.input.selectAll()
    QApplication.processEvents()
    bar = window.window_bar
    QTest.mouseClick(bar.menus, Qt.MouseButton.LeftButton,
                     pos=bar.menus.actionGeometry(bar.edit_menu.menuAction()).center())
    QApplication.processEvents()
    assert bar.edit_menu.isVisible()
    assert bar.editor is window.input
    bar.edit_menu.close()
    assert all(action.isEnabled() for action, method in bar.edit_actions if method in {'cut', 'copy', 'selectAll'})
    assert all(not action.isEnabled() for action, method in bar.edit_actions if method in {'undo', 'redo'})
    commands = {method: action for action, method in bar.edit_actions}
    commands['selectAll'].trigger()
    commands['copy'].trigger()
    assert QApplication.clipboard().text() == '第一行\n第二行'
    commands['cut'].trigger()
    assert window.input.toPlainText() == ''
    bar.prepare_edit()
    assert commands['undo'].isEnabled()
    commands['undo'].trigger()
    assert window.input.toPlainText() == '第一行\n第二行'
    bar.shortcuts()
    settle(window)
    dialog = bar._shortcuts_dialog
    assert dialog.isVisible()
    caps = {cap.text() for section in dialog.sections for row in section.rows for cap in row.caps}
    assert 'Ctrl+B' in caps and 'Ctrl+\\' in caps
    dialog.search.setText('设置')
    shown = [row.title.text() for section in dialog.sections if section.isVisible()
             for row in section.rows if row.isVisible()]
    assert shown == ['打开设置']
    dialog.search.setText('ctrl b')
    assert any(row.title.text() == '显示 / 收起右侧栏' for section in dialog.sections
               for row in section.rows if row.isVisible())
    dialog.search.setText('不存在的快捷键')
    assert dialog.empty.isVisible()
    assert not any(section.isVisible() for section in dialog.sections)
    dialog.search.clear()
    assert not dialog.empty.isVisible()
    dialog.close()


def test_help_shortcut_opens_the_shortcut_window(window):
    window.showNormal()
    window.activateWindow()
    window.input.setFocus()
    settle(window)
    QTest.keyClick(window.input, Qt.Key.Key_Slash, Qt.KeyboardModifier.ControlModifier)
    settle(window)
    dialog = getattr(window.window_bar, '_shortcuts_dialog', None)
    assert dialog is not None and dialog.isVisible()
    dialog.close()


def test_menu_item_padding_compensates_the_trailing_bracket_bearing(window):
    """菜单项左右留白不能对称：墨迹本来就偏左，留白得往左多给一点。

    QMenuBar 按字符串的打字宽度居中排字，可「帮助(H)」首字是齐边汉字（左边距
    约 0.5px），末字是半角「)」（右边距约 2px）——墨迹比 advance 早结束，整体
    偏左。150% 缩放下差 2~3 物理像素，用户 2026-11-02 截图报的「底色左右留白
    不对」就是这个。旧实现写死 `padding:2px 9px`，左右各 9，所以偏。
    """
    from PySide6.QtGui import QFontMetricsF

    from codepulse.desktop.shell.desktop_shell import MENU_ITEM_PAD

    bar = window.window_bar
    pad_left, pad_right = bar._menu_item_padding()
    # 只挪字、不改项宽：左右之和恒等于两倍基准留白。
    assert pad_left + pad_right == 2 * MENU_ITEM_PAD

    # 补的量要跟字体度量对得上：四个标签右/左边距差的一半，取整。
    metrics = QFontMetricsF(bar.menus.font())
    shifts = []
    for menu in (bar.file_menu, bar.edit_menu, bar.view_menu, bar.help_menu):
        title = menu.title().replace("&", "")
        ink = metrics.boundingRect(title)
        shifts.append((metrics.horizontalAdvance(title) - ink.right() - ink.left()) / 2)
    assert pad_left - MENU_ITEM_PAD == int(round(sum(shifts) / len(shifts)))
    assert abs((pad_left - pad_right) / 2 - sum(shifts) / len(shifts)) <= .5


def test_menu_item_padding_only_shifts_text_inside_the_item(window):
    """补出来的留白不能撑宽菜单项：四个项的宽度仍旧只差在字形宽窄上。"""
    bar = window.window_bar.menus
    widths = [bar.actionGeometry(action).width() for action in bar.actions()]
    assert max(widths) - min(widths) <= 4


def test_menu_bar_plain_chinese_labels_and_symmetric_hover_pill(window):
    """顶部菜单仅保留中文标题，悬停底框与文字墨迹在栏内和框内都上下对称。"""
    from PySide6.QtGui import QImage, QPainter, QRegion
    from codepulse.desktop.theme import desktop_theme as theme

    bar = window.window_bar
    menus = bar.menus
    assert [a.text() for a in menus.actions()] == ['文件', '编辑', '视图', '帮助']
    assert menus.height() == bar.height()

    view_action = bar.view_menu.menuAction()
    menus.setActiveAction(view_action)
    settle(window)

    dpr = menus.devicePixelRatioF() or 1.0
    vg = menus.actionGeometry(view_action)
    pill = menus._pill_rect(vg, dpr)
    # Entire hover pill stays inside the menu bar's clickable hit box.
    assert menus.actionAt(QPoint(int(pill.center().x()), int(pill.top()) + 1)) is view_action
    assert menus.actionAt(QPoint(int(pill.center().x()), int(pill.bottom()) - 1)) is view_action

    # Rendered hover pill and glyph ink are vertically symmetric within ±1 physical pixel.
    shot = QImage(round(bar.width() * dpr), round(bar.height() * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    shot.setDevicePixelRatio(dpr)
    shot.fill(theme.token_color('window_bar'))
    with QPainter(shot) as p:
        bar.render(p, QPoint(0, 0), QRegion(0, 0, bar.width(), bar.height()))
    bg = theme.token_color('window_bar')
    hover = theme.token_color('window_menu_hover')
    gx = vg.translated(menus.pos())
    pill_pts = [
        (x, y)
        for y in range(shot.height())
        for x in range(max(0, round(gx.left() * dpr) - 2), min(shot.width(), round(gx.right() * dpr) + 3))
        if (c := shot.pixelColor(x, y))
        and (abs(c.red() - bg.red()) + abs(c.green() - bg.green()) + abs(c.blue() - bg.blue()) > 6)
    ]
    assert pill_pts
    bx0, bx1 = min(p[0] for p in pill_pts), max(p[0] for p in pill_pts)
    by0, by1 = min(p[1] for p in pill_pts), max(p[1] for p in pill_pts)
    assert abs(by0 - (shot.height() - 1 - by1)) <= 1
    ink_pts = [
        (x, y)
        for y in range(by0, by1 + 1)
        for x in range(bx0, bx1 + 1)
        if (c := shot.pixelColor(x, y))
        and (abs(c.red() - hover.red()) + abs(c.green() - hover.green()) + abs(c.blue() - hover.blue()) > 100)
    ]
    assert ink_pts
    iy0, iy1 = min(p[1] for p in ink_pts), max(p[1] for p in ink_pts)
    assert abs((iy0 - by0) - (by1 - iy1)) <= 1
    menus.setActiveAction(None)


def test_caption_glyphs_sit_centred_in_their_hit_boxes(window):
    """窗口控制按钮 − □ ×：字形墨迹上下留白相等，三枚共一条中线。

    样式表按 Qt 行盒居中排字，可 −/□/× 的墨迹悬在数学中线附近、比行盒小
    一圈，直接画出来上留白比下留白大：2026-11-02 用户截图（150% 缩放）实测
    三枚按钮都是「上 − 下 = +4 物理像素」。`CaptionButton` 改按真渲染量出的
    可见墨迹盒居中（`desktop_typography.glyph_centred_baseline`）。这里按
    像素量回来；±1 设备像素是抗锯齿噪声容差。
    """
    def ink_rows(button):
        image = button.grab().toImage()
        rows = [y for y in range(image.height())
                if any(image.pixelColor(x, y).alpha() > 64 for x in range(image.width()))]
        return image, rows

    centres = []
    for button, glyph in ((window.min_button, "−"),
                          (window.max_button, "□"),
                          (window.close_button, "×")):
        assert button.text() == glyph, "CaptionButton 的 text() 要能读回字形"
        image, rows = ink_rows(button)
        gap_top, gap_bottom = rows[0], image.height() - 1 - rows[-1]
        assert abs(gap_top - gap_bottom) <= 1, (
            f"{glyph} 上下留白不等：上 {gap_top} / 下 {gap_bottom}（设备像素）")
        centres.append((rows[0] + rows[-1]) / 2)
    assert max(centres) - min(centres) <= 1, f"三枚字形不共中线：{centres}"



def test_menu_bar_dropdowns_are_rounded_cards(window):
    """菜单栏下拉和右键菜单是同一套圆角卡片 + 分层投影，不是直角方窗。

    `QMenu` 在 Windows 上默认是直角方窗，QSS 的 `border-radius` 只作用于面板绘制。
    这里看窗口自己的像素：四角必须透明；卡片在投影环内侧必须是实心的；
    环里必须有半透明影子——没有它菜单贴在纸面上，就没有"分层"。
    """
    from PySide6.QtGui import QImage

    from codepulse.desktop.theme.desktop_menu import MENU_SHADOW_RING, RoundedMenu

    bar = window.window_bar
    for menu in (bar.file_menu, bar.edit_menu, bar.view_menu, bar.help_menu):
        assert isinstance(menu, RoundedMenu)
    menu = bar.view_menu
    menu.popup(bar.menus.mapToGlobal(QPoint(0, bar.menus.height())))
    try:
        settle(window)
        image = menu.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
        corners = [image.pixelColor(x, y).alpha()
                   for x, y in ((0, 0), (image.width() - 1, 0),
                                (0, image.height() - 1), (image.width() - 1, image.height() - 1))]
        assert corners == [0, 0, 0, 0]
        # 这里的像素坐标是**物理**像素，投影环宽是逻辑像素，须按 devicePixelRatio
        # 折算（150% 缩放下 8 逻辑像素 = 12 物理像素）。
        ring = round(MENU_SHADOW_RING * image.devicePixelRatio())
        card = image.pixelColor(image.width() // 2, image.height() - ring - 2)
        assert card.alpha() == 255
        shadow = image.pixelColor(image.width() // 2, image.height() - 3)
        assert 0 < shadow.alpha() < 255, f"菜单投影没画出来：{shadow.alpha()}"
    finally:
        menu.close()


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('width', [940, 1660])
@pytest.mark.parametrize('font_size', [12, 14, 24])
def test_header_actions_and_tab_pills_have_balanced_vertical_space(window, mode, width, font_size):
    from dataclasses import replace
    from PySide6.QtWidgets import QTabBar

    window._apply_appearance(replace(window.preferences, chat_font_size=font_size),
                             fields={'chat_font_size'})
    window.resize(width, 960)
    window.apply_theme(mode)
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    header_y = origin(workspace.header, window).y()
    for control in (workspace.tabs, workspace.open_button, workspace.expand_button,
                    workspace.close_panel, window.theme_toggle):
        parent = workspace.header if control is not window.theme_toggle else window.topbar
        top = control.mapTo(parent, QPoint()).y()
        bottom = parent.height() - top - control.height()
        assert top >= 0 and bottom >= 0
        assert abs(top - bottom) <= 1
        center = origin(control, window).y() + control.height() / 2
        assert abs(center - (header_y + workspace.header.height() / 2)) <= 1

    tab = workspace.tabs.tabRect(0)
    close = workspace.tabs.tabButton(0, QTabBar.ButtonPosition.RightSide)
    assert abs((close.y() + close.height()/2) - (tab.y() + tab.height()/2)) <= 1
    # Check the painted pill too: widget geometry alone misses QRect's lost
    # half pixel, which leaves a visible extra row below the selected background.
    image = workspace.header.grab().toImage()
    scale = image.devicePixelRatio()
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.workspace.desktop_workspace_panes import WorkbenchTabs
    selected = theme.token('selected') if theme.is_dark() else WorkbenchTabs.LIGHT_SELECTED_FILL
    start = workspace.tabs.mapTo(workspace.header, tab.topLeft())
    rows = [y for y in range(image.height())
            if any(image.pixelColor(x, y).name() == selected
                   for x in range(round(start.x()*scale),
                                  round((start.x()+tab.width()-2)*scale)))]
    assert rows
    assert abs(min(rows) - (image.height() - 1 - max(rows))) <= 2


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_main_card_has_rounded_inset_frame_and_original_colors(window, mode):
    from dataclasses import replace
    from codepulse.desktop.shell.desktop_window_shape import MAIN_PANEL_MARGIN
    from codepulse.desktop.theme import desktop_theme as theme

    window._apply_settings(replace(window.preferences, theme=mode),
                           changed_fields={'theme'}, announce=False)
    QTest.qWait(650)
    settle(window)

    assert window.main_card.parentWidget() is window.main_panel_shell
    assert window.main_panel_frame.parentWidget() is window.main_card
    assert window.workspace_splitter.parentWidget() is window.main_card
    assert window.topbar.mapTo(window.main_card, QPoint()) == QPoint(0, 0)

    shell = window.main_panel_shell
    card = window.main_card
    # Sidebar visible: flush on left (0), outer bezel on right/bottom (MAIN_PANEL_MARGIN).
    assert card.x() == 0
    assert shell.width() - (card.x() + card.width()) == MAIN_PANEL_MARGIN
    assert shell.height() - (card.y() + card.height()) == MAIN_PANEL_MARGIN

    image = shell.grab().toImage()
    ratio = image.devicePixelRatio()

    def px(img, x, y):
        return img.pixelColor(round(x * ratio), round(y * ratio))

    assert px(image, 1, 1) == theme.token_color('sidebar')
    assert px(image, 24, 16) == theme.token_color('topbar')
    assert px(image, 24, 80) == theme.token_color('canvas')
    assert px(image, shell.width() - 2, shell.height() // 2) == theme.token_color('canvas_shell')
    assert px(image, shell.width() // 2, shell.height() - 2) == theme.token_color('canvas_shell')

    # Right workspace open: conversation column and file workspace share the unified rounded card.
    window.file_workspace.set_open(True)
    settle(window)
    assert window.workspace_splitter.sizes()[1] > 0
    chat_right = window.workspace_column.mapTo(card, QPoint(window.workspace_column.width(), 0)).x()
    files_left = window.file_workspace.mapTo(card, QPoint()).x()
    assert chat_right == files_left
    joined = card.grab().toImage()
    assert px(joined, card.width() - 2, 1) == theme.token_color('canvas_shell')
    from codepulse.desktop.workspace.desktop_workspace_palette import workspace_bg_token
    assert px(joined, card.width() - 24, 80) == theme.token_color(workspace_bg_token())

    # Sidebar collapsed: far-left rail stays visible, so main card remains flush against it.
    window._toggle_sidebar()
    settle(window)
    assert window.navigation_sidebar.is_collapsed()
    assert window.left_rail.isVisible()
    assert card.x() == 0


@pytest.mark.parametrize('expanded_state', ['maximized', 'fullscreen'])
def test_expanded_window_keeps_main_card_rounded_inset_frame(window, expanded_state):
    from codepulse.desktop.shell.desktop_window_shape import MAIN_PANEL_MARGIN
    from codepulse.desktop.theme import desktop_theme as theme

    if expanded_state == 'maximized':
        window.showMaximized()
    else:
        window.showFullScreen()
    settle(window)

    shell = window.main_panel_shell
    card = window.main_card
    assert window.main_panel_frame.isVisible()
    assert card.x() == 0
    assert shell.width() - (card.x() + card.width()) == MAIN_PANEL_MARGIN
    assert shell.height() - (card.y() + card.height()) == MAIN_PANEL_MARGIN

    image = card.grab().toImage()
    ratio = image.devicePixelRatio()

    def px(x, y):
        return image.pixelColor(round(x * ratio), round(y * ratio))

    assert px(1, 1) == theme.token_color('sidebar')
    assert px(card.width() - 2, 1) == theme.token_color('canvas_shell')
    assert px(1, card.height() - 2) == theme.token_color('canvas_shell')
    assert px(card.width() - 2, card.height() - 2) == theme.token_color('canvas_shell')
    assert px(24, 16) == theme.token_color('topbar')
    assert px(24, card.height() - 24) == theme.token_color('canvas')

    window._toggle_sidebar()
    settle(window)
    assert window.navigation_sidebar.is_collapsed()
    assert window.left_rail.isVisible()
    assert card.x() == 0
    assert shell.width() - (card.x() + card.width()) == MAIN_PANEL_MARGIN
    assert shell.height() - (card.y() + card.height()) == MAIN_PANEL_MARGIN
    collapsed = card.grab().toImage()
    assert collapsed.pixelColor(round(1 * ratio), round(1 * ratio)) == theme.token_color('sidebar')
    window.showNormal()
    settle(window)


def test_chat_topbar_omits_bottom_hairline_while_preserving_layering(window):
    from dataclasses import replace
    from PySide6.QtWidgets import QWidget
    from codepulse.desktop.theme import desktop_theme as theme

    window._apply_settings(replace(window.preferences, theme=theme.DARK),
                           changed_fields={'theme'}, announce=False)
    settle(window)

    bar_image = window.topbar.grab().toImage()
    ratio = bar_image.devicePixelRatio()
    x = round(50 * ratio)
    bottom_y = bar_image.height() - 1
    assert bar_image.pixelColor(x, bottom_y) == theme.token_color('topbar')
    assert theme.token_color('topbar') != theme.token_color('canvas_shell')
    assert window.main_panel_frame.isVisible()

    other = QWidget()
    window.main_stack.addWidget(other)
    window.main_stack.setCurrentWidget(other)
    settle(window)
    other_image = window.topbar.grab().toImage()
    assert other_image.pixelColor(x, other_image.height() - 1) == theme.token_color('topbar')


def test_chat_topbar_to_panel_seam_stays_solid_at_fractional_dpi(window):
    from dataclasses import replace
    from PySide6.QtGui import QImage, QPainter, QPainterPath
    from PySide6.QtCore import QRectF
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.glass.surface import surface_has_curves, window_surface_path

    assert not surface_has_curves(window_surface_path(window.topbar))
    assert not surface_has_curves(window_surface_path(window.main_panel))
    curved = QPainterPath()
    curved.addRoundedRect(QRectF(0, 0, 40, 40), 8, 8)
    assert surface_has_curves(curved)

    window._apply_settings(replace(window.preferences, theme=theme.DARK),
                           changed_fields={'theme'}, announce=False)
    settle(window)

    dpr = 1.25
    shot = QImage(round(window.width() * dpr), round(window.height() * dpr),
                  QImage.Format.Format_ARGB32_Premultiplied)
    shot.setDevicePixelRatio(dpr)
    shot.fill(0)
    with QPainter(shot) as painter:
        window.render(painter, QPoint())

    seam_y = origin(window.main_panel, window).y()
    px_x = round((origin(window.topbar, window).x() + 100) * dpr)
    expected = theme.token_color('topbar')
    for py in range(round((seam_y - 3) * dpr), round((seam_y + 4) * dpr)):
        assert shot.pixelColor(px_x, py) == expected


def test_topbar_controls_align_horizontally_with_window_buttons(window):
    """窗口控制按钮（− / □ / ×）与下方顶栏三枚工具图标保持紧凑的逐列居中对齐。"""
    window._set_chat_mode(True)
    window.file_workspace.set_open(False)
    window.resize(1200, 800)
    settle(window)

    def center_x(widget):
        return origin(widget, window).x() + widget.width() / 2

    top_centers = [center_x(b) for b in (window.min_button, window.max_button, window.close_button)]
    bot_centers = [center_x(b) for b in (
        window.theme_toggle,
        window.overview_controller.topbar_button,
        window.file_workspace.toggle_button,
    )]
    assert top_centers == bot_centers
    assert top_centers[1] - top_centers[0] == top_centers[2] - top_centers[1] == 34

    # 展开右侧工作台时，顶栏右边距恢复到 8px 避免贴近分栏线；工作台顶栏右侧两枚按钮改为与 □ / × 逐列对齐。
    window.file_workspace.set_open(True)
    settle(window)
    assert window.topbar.layout().contentsMargins().right() == 8
    assert [center_x(b) for b in (
        window.file_workspace.expand_button,
        window.file_workspace.close_panel,
    )] == top_centers[1:]

    # 工作台全宽展开态下，右侧两枚按钮仍与 □ / × 逐列对齐。
    window.file_workspace.toggle_expanded()
    settle(window)
    assert [center_x(b) for b in (
        window.file_workspace.expand_button,
        window.file_workspace.close_panel,
    )] == top_centers[1:]
    window.file_workspace.toggle_expanded()
    settle(window)

    # 非对话页（例如用量统计/插件/定时任务）顶栏贴齐主卡右缘，太阳图标落在图一最右侧 × 同轴列。
    window._open_usage()
    settle(window)
    assert window.main_stack.currentWidget() is not window.chat_panel
    assert window.topbar.layout().contentsMargins().right() == 3
    assert center_x(window.theme_toggle) == top_centers[-1]

    # 切回对话页且收起右侧工作台后恢复紧致对齐边距。
    window._open_usage()
    window._set_chat_mode(True)
    window.file_workspace.set_open(False)
    settle(window)
    assert [center_x(b) for b in (
        window.theme_toggle,
        window.overview_controller.topbar_button,
        window.file_workspace.toggle_button,
    )] == top_centers

