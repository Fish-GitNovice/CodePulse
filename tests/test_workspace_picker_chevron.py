"""Focused checks for the workspace-pill clear affordance and chevrons."""
from PySide6.QtCore import QEvent, QPoint, QPointF, QPropertyAnimation, Qt
from PySide6.QtGui import QColor, QEnterEvent, QImage, QMouseEvent, QPainter, QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox
from codepulse.desktop.shell.desktop_aether import WorkspacePicker, WorkspaceRow
from test_desktop_redesign import app, window, settle  # noqa: F401 (fixtures)


def _hover(picker):
    """Deliver a real enter event; QTest.mouseMove is unreliable offscreen."""
    event = QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1))
    QApplication.sendEvent(picker, event)
    QApplication.processEvents()


def _ink_segments(picker, band=(8, 22)):
    """Render the resting pill and return the horizontal ink runs, in logical px.

    静止态没有胶囊底，画布上只剩图标、名称、箭头三簇墨迹，按列投影就能量出
    箭头到底离文字多远——这正是「箭头被钉在右边缘」那类问题看得见的地方。
    """
    ratio = picker.devicePixelRatioF() or 1.0
    image = QImage(round(picker.width() * ratio), round(picker.height() * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    picker.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    painter.end()

    rows = range(round(band[0] * ratio), round(band[1] * ratio))
    inked = [any(image.pixelColor(x, y).alpha() > 40 for y in rows)
             for x in range(image.width())]
    runs, start = [], None
    for x, hit in enumerate(inked):
        if hit and start is None:
            start = x
        elif not hit and start is not None:
            runs.append([start, x - 1])
            start = None
    if start is not None:
        runs.append([start, len(inked) - 1])
    # 汉字之间本来就有字距，箭头前那道留白比它宽得多；按 6px 把同一簇合并。
    segments = []
    for run in runs:
        if segments and run[0] - segments[-1][1] <= 6 * ratio:
            segments[-1][1] = run[1]
        else:
            segments.append(run)
    return [(left / ratio, right / ratio) for left, right in segments]


def test_workspace_picker_chevron_hugs_a_short_title(app):
    """短名称：胶囊按内容收身，箭头紧跟在文字后面，而不是钉在右边缘。"""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget

    previous = theme.current()
    theme.set_theme(theme.LIGHT)
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.resize(240, 80)
    try:
        picker = WorkspacePicker(host)
        picker.set_title("3")
        picker.resize(picker.sizeHint())
        host.show()
        app.processEvents()
        # offscreen 下 underMouse() 恒真；显式声明静止态，量到的才是纯墨迹。
        picker._hovered = False
        picker._hover_suppressed = True
        picker.clearFocus()

        segments = _ink_segments(picker)
        assert len(segments) == 3, segments
        icon, label, chevron = segments
        assert icon[1] < picker.TEXT_LEFT <= label[0], segments
        # 箭头起点落在文字末尾之后一个小间距内——旧实现这里差着 30 多像素。
        assert 0 < chevron[0] - label[1] <= picker.TEXT_TO_CHEVRON + 3, segments
        # 胶囊本身也收身了：不再是 96 的固定最小宽度。
        assert picker.width() < 96, picker.width()
        # 箭头右侧仍留出呼吸位，没有贴边。
        assert picker.width() - chevron[1] >= 8, segments
    finally:
        host.close()
        theme.set_theme(previous)


def test_workspace_picker_chevron_stays_right_when_the_title_elides(app):
    """长名称：封顶后名称省略，箭头仍在右侧同一处、不会压到省略号。"""
    previous = theme.current()
    theme.set_theme(theme.LIGHT)
    try:
        picker = WorkspacePicker()
        picker.set_title("一个特别特别特别长的空间名称用来检查省略号与箭头的间距")
        picker.resize(picker.sizeHint())
        picker.show()
        app.processEvents()
        picker._hovered = False
        picker._hover_suppressed = True
        picker.clearFocus()

        assert picker.width() == picker.MAX_WIDTH
        segments = _ink_segments(picker)
        assert len(segments) == 3, segments
        _icon, label, chevron = segments
        assert 0 < chevron[0] - label[1] <= picker.TEXT_TO_CHEVRON + 3, segments
        assert picker.width() - chevron[1] >= 8, segments
        # 名称确实被省略了：画出来的宽度小于完整名称的排版宽度。
        assert label[1] - label[0] < picker._text_room(picker.width())
    finally:
        theme.set_theme(previous)


def test_workspace_picker_fill_only_appears_on_hover(app, monkeypatch):
    previous = theme.current()
    theme.set_theme(theme.LIGHT)
    picker = WorkspacePicker()
    # offscreen 平台不跟踪鼠标位置，underMouse() 恒为真；静止态必须显式声明。
    # 悬停态由 _hover() 写 _hovered 驱动，不依赖这里。
    monkeypatch.setattr(picker, "underMouse", lambda: False)
    try:
        picker.set_title("CodePulse")
        picker.resize(picker.sizeHint())
        picker.show()
        app.processEvents()
        # 独立顶层控件 show() 后会自动抢焦点；应用里焦点在输入框。
        picker.clearFocus()
        # offscreen 在 show() 时还会派发一次合成 Enter（指针默认落在窗口内），
        # 补一个真实的 Leave 才代表「指针不在胶囊上」。
        QApplication.sendEvent(picker, QEvent(QEvent.Type.Leave))
        app.processEvents()

        def sample():
            ratio = picker.devicePixelRatioF()
            image = QImage(round(picker.width() * ratio), round(picker.height() * ratio),
                           QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(ratio)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            picker.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
            painter.end()
            return image.pixelColor(round(picker.width() / 2 * ratio), round(5 * ratio))

        assert sample().alpha() == 0, "静止时胶囊不应有底色"
        _hover(picker)
        hovered = sample()
        assert hovered.alpha() == 255, "悬停时应铺出胶囊底"
        assert hovered.name() == QColor(theme.token("hover")).name()
    finally:
        picker.close()
        theme.set_theme(previous)


def test_workspace_picker_drops_its_fill_after_closing_the_popup(app, monkeypatch):
    previous = theme.current()
    theme.set_theme(theme.LIGHT)
    picker = WorkspacePicker()
    # 自绘路径读的是 Qt 的 underMouse()，offscreen 下恒为真；而收起归位
    # （settle_popup_trigger）只清 WA_UnderMouse 属性，改不到它。
    monkeypatch.setattr(picker, "underMouse", lambda: False)
    try:
        picker.set_title("CodePulse")
        picker.resize(picker.sizeHint())
        picker.show()
        app.processEvents()
        _hover(picker)

        def sample():
            ratio = picker.devicePixelRatioF()
            image = QImage(round(picker.width() * ratio), round(picker.height() * ratio),
                           QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(ratio)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            picker.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
            painter.end()
            return image.pixelColor(round(picker.width() / 2 * ratio), round(5 * ratio))

        picker.open_menu([(1, "CodePulse")], 1, lambda _: None, lambda: None)
        app.processEvents()
        assert picker.popup is not None

        # The second click closes the menu while the pointer is still on the
        # pill; the pill must return to rest instead of keeping hover/focus fill.
        QTest.mouseClick(picker, Qt.MouseButton.LeftButton, pos=picker.rect().center())
        app.processEvents()
        assert picker.popup is None
        QTest.qWait(1)
        # offscreen 下点击会补发一次 move，而收起归位那次 Leave 不会落到控件上；
        # 归位机制本身由 test_desktop_popups 覆盖，这里只验证归位后的绘制。
        picker._hovered = False
        assert sample().alpha() == 0, "收起弹窗后不应留下灰底"
    finally:
        picker.close()
        theme.set_theme(previous)


def test_workspace_picker_hover_clear_returns_to_default(window):
    picker = window.workspace_picker
    window._select_workspace(window.project)
    settle(window)
    assert window.selected_project == window.project
    assert picker.isVisibleTo(window)
    assert picker._clearable
    assert not picker._show_close()

    _hover(picker)
    assert picker._show_close()

    # 叉号在胶囊最左侧（原文件夹图标的位置），不在右端。
    assert picker._close_rect().center().x() < picker.width() / 3
    QTest.mouseClick(picker, Qt.MouseButton.LeftButton,
                     pos=QPoint(16, picker.height() // 2))
    settle(window)
    assert window.selected_project is None
    assert picker._title == "默认工作区"
    assert not picker._clearable


def test_workspace_picker_chevron_rotates_with_popup(window):
    picker = window.workspace_picker
    assert picker.chevron.angle == 0
    window._choose_workspace()
    QTest.qWait(260)
    assert picker.chevron.angle == 180
    picker.close_popup()
    QTest.qWait(260)
    assert picker.chevron.angle == 0


def test_animated_combo_hides_native_arrow_and_rotates(app):
    root = QWidget()
    layout = QVBoxLayout(root)
    combo = AnimatedComboBox()
    combo.addItems(["alpha", "beta"])
    layout.addWidget(combo)
    root.show()
    app.processEvents()

    # The stylesheet's static SVG arrow is neutralised; paintEvent draws the
    # rotating one instead, so there must never be two chevrons at once.
    assert "down-arrow" in combo.styleSheet()
    assert combo.chevron.angle == 0
    combo.showPopup()
    # The first translucent native window can delay animation timer delivery
    # on Windows. Wait for completion rather than assuming a fixed frame rate.
    for _ in range(20):
        QTest.qWait(50)
        if combo.chevron.angle == 180:
            break
    assert combo.chevron.angle == 180
    combo.hidePopup()
    # 弹层收起没有退场动画，箭头不能还在等动画驱动下一帧：那样列表已经消失，
    # 箭头却仍朝上停留几十毫秒，观感就是"收起时卡一下"。
    assert combo.chevron.angle == 0
    assert combo.chevron._animation.state() == QPropertyAnimation.State.Stopped
    root.close()


def test_clicking_the_pill_again_closes_the_workspace_menu(app):
    """点回空间胶囊 = 收起菜单（重放路径上也一样）。"""
    picker = WorkspacePicker()
    picker.open_menu([(1, "CodePulse"), (2, "RiskGuard")], 1, lambda _: None, lambda: None)
    app.processEvents()
    assert picker.popup is not None
    for kind, buttons in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
                          (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
        position = picker.rect().center()
        QApplication.sendEvent(picker, QMouseEvent(
            kind, position, picker.mapToGlobal(position), Qt.MouseButton.LeftButton,
            buttons, Qt.KeyboardModifier.NoModifier))
    assert picker.popup is None
    QTest.qWait(30)
    picker.open_menu([(1, "CodePulse"), (2, "RiskGuard")], 1, lambda _: None, lambda: None)
    picker.popup.close()        # Qt 先收起，再把这次按下重放给胶囊
    for kind, buttons in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
                          (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
        position = picker.rect().center()
        QApplication.sendEvent(picker, QMouseEvent(
            kind, position, picker.mapToGlobal(position), Qt.MouseButton.LeftButton,
            buttons, Qt.KeyboardModifier.NoModifier))
    assert picker.popup is None
    picker.close()


def test_workspace_search_filters_case_insensitively_and_enter_selects(app):
    picker = WorkspacePicker()
    chosen = []
    picker.open_menu([(1, "CodePulse"), (2, "RiskGuard"), (3, "lab-agent")],
                     1, chosen.append, lambda: None)
    popup = picker.popup
    app.processEvents()
    assert popup.search.hasFocus()
    QTest.keyClicks(popup.search, "GUARD")
    assert [row.text() for row in popup.project_rows if not row.isHidden()] == ["RiskGuard"]
    QTest.keyClick(popup.search, Qt.Key.Key_Return)
    assert chosen == [2]
    assert picker.popup is None
    picker.close()


def test_workspace_search_empty_state_keeps_add_action_and_escape(app):
    picker = WorkspacePicker()
    added = []
    picker.open_menu([], None, lambda _: None, lambda: added.append(True))
    popup = picker.popup
    app.processEvents()
    assert popup.empty.isVisible()
    QTest.keyClick(popup.search, Qt.Key.Key_Return)
    assert picker.popup is popup
    QTest.keyClick(popup.search, Qt.Key.Key_Down)
    assert popup.rows[-1].hasFocus()
    QTest.keyClick(popup.rows[-1], Qt.Key.Key_Space)
    assert added == [True]
    picker.open_menu([(None, "默认工作区")], None, lambda _: None, lambda: None)
    QTest.keyClick(picker.popup.search, Qt.Key.Key_Escape)
    assert picker.popup is None
    picker.close()


def test_workspace_keyboard_navigation_skips_filtered_rows_and_scrolls(app):
    picker = WorkspacePicker()
    chosen = []
    entries = [(index, f"Project {index}") for index in range(20)]
    picker.open_menu(entries, 0, chosen.append, lambda: None)
    popup = picker.popup
    app.processEvents()
    assert popup.scroll.height() == popup.MAX_VISIBLE_ROWS * WorkspaceRow.HEIGHT
    popup.search.setText("Project 1")
    QTest.keyClick(popup.search, Qt.Key.Key_Down)
    assert popup.project_rows[1].hasFocus()
    QTest.keyClick(popup.project_rows[1], Qt.Key.Key_Down)
    assert popup.project_rows[10].hasFocus()
    QTest.keyClick(popup.project_rows[10], Qt.Key.Key_Space)
    assert chosen == [10]
    picker.close()


def test_workspace_search_up_arrow_targets_last_project_not_add_action(app):
    picker = WorkspacePicker()
    added = []
    picker.open_menu(
        [(1, "CodePulse"), (2, "RiskGuard"), (3, "lab-agent")],
        1,
        lambda _: None,
        lambda: added.append(True),
    )
    popup = picker.popup
    app.processEvents()
    add_row = popup.rows[-1]
    assert add_row.add is True

    # Pressing Up from the search box must land on the last matching project row, not "添加空间…".
    QTest.keyClick(popup.search, Qt.Key.Key_Up)
    assert popup.project_rows[-1].hasFocus()
    assert not add_row.hasFocus()

    # Cycling Down from the last project wraps back to the first project, skipping "添加空间…".
    QTest.keyClick(popup.project_rows[-1], Qt.Key.Key_Down)
    assert popup.project_rows[0].hasFocus()
    assert not add_row.hasFocus()

    # Filtered list respects the same project-only cycle.
    popup.search.setText("a")
    visible_projects = [row for row in popup.project_rows if not row.isHidden()]
    assert [row.text() for row in visible_projects] == ["RiskGuard", "lab-agent"]
    QTest.keyClick(popup.search, Qt.Key.Key_Up)
    assert visible_projects[-1].hasFocus()
    assert not add_row.hasFocus()
    assert added == []
    picker.close()
