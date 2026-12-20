"""悬停底圈不能「有时有、有时没有」。

用户 2026-11-19 反馈：鼠标放在权限胶囊上，底部的圈有时候不出现。根因不在配色，
在**没人重绘**——`GlassSelector` 绘制时读 `underMouse()`，而这个属性变化本身不会
让 Qt 重画；整条 MRO 上只有 `leaveEvent` 里 update。于是底圈出不出现取决于那一帧
是否恰好还有别的重绘（光标闪烁、chevron 动画、父容器刷新）。

判据分两层，缺一不可：
1. 合成 Enter（此时 `underMouse()` 仍是 False）必须自己产生一次 paint；
2. 画出来的像素必须真的变，离开后变回去。

第二层只证明"绘制读了状态"，第一层才证明"有人把状态变化翻译成了重绘"。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QObject, QPointF, Qt
from PySide6.QtGui import QEnterEvent
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass


class PaintSpy(QObject):
    """数一次 paint，用来判断"状态变了有没有换来重绘"。"""

    def __init__(self, widget):
        super().__init__(widget)
        self.count = 0
        widget.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Paint:
            self.count += 1
        return False


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture(scope="module")
def window(qapp, tmp_path_factory):
    from _pytest.monkeypatch import MonkeyPatch
    from PySide6.QtCore import QSettings

    root = tmp_path_factory.mktemp("hover")
    state_dir = tmp_path_factory.mktemp("hover-state")
    ini = state_dir / "desktop.ini"
    providers = [SimpleNamespace(name="local", model="test-model",
                                 protocol="openai", context_window=200_000)]
    mp = MonkeyPatch()
    mp.setattr(desktop_glass, "load", lambda _path, **_kwargs: SimpleNamespace(providers=providers))
    mp.setattr(
        desktop_glass.SilverDesktopApp,
        "_make_settings",
        staticmethod(lambda: QSettings(str(ini), QSettings.Format.IniFormat)),
    )
    mp.setattr(
        desktop_glass.SilverDesktopApp,
        "_general_chat_project",
        staticmethod(lambda: state_dir / "general-chats"),
    )
    mp.setattr(
        desktop_glass.SilverDesktopApp,
        "_background_storage_dir",
        staticmethod(lambda: state_dir / "desktop-backgrounds"),
    )
    try:
        client = desktop_glass.SilverDesktopApp(root)
        client.show()
        qapp.processEvents()
        yield client
        client.close()
        client.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
    finally:
        mp.undo()


def enter(widget):
    """发一个真的 Enter 事件，但不让 Qt 去动 `underMouse()`。

    这正是问题所在：控件出现在指针下面、或被布局挪到指针底下时，Qt 的
    `underMouse()` 可能已经是 True，而 Enter 没派发过；反过来合成 Enter
    也不会改 `underMouse()`。两种情形都必须靠显式状态兜住。
    """
    pos = QPointF(widget.width() / 2, widget.height() / 2)
    return QApplication.sendEvent(widget, QEnterEvent(pos, pos, pos))


def leave(widget):
    return QApplication.sendEvent(widget, QEvent(QEvent.Type.Leave))


def face(widget):
    """整张脸的像素快照（比单点采样稳：底圈是圆角，边缘抗锯齿）。"""
    image = widget.grab().toImage()
    return bytes(image.constBits())


def settle(qapp):
    qapp.processEvents()
    qapp.processEvents()


def test_enter_repaints_the_permission_capsule_without_other_animation(window, qapp):
    """核心回归：鼠标进来这一下必须自己换来一次重绘。

    旧实现里 `count` 是 0——除非恰好有光标闪烁/箭头动画在跑，底圈就不出现。
    """
    capsule = window.permission_menu
    capsule.resize(140, 32)
    settle(qapp)
    face(capsule)          # 先消化掉 resize 留下的排队重绘
    settle(qapp)
    spy = PaintSpy(capsule)
    assert not capsule.underMouse(), "离屏测试里指针不在控件上，正好用来证明状态不是抄 underMouse"

    enter(capsule)
    settle(qapp)

    assert capsule.hover_is_visible(), "Enter 之后悬停态必须成立"
    assert spy.count >= 1, "Enter 必须触发重绘，否则底圈只能等别的动画顺带画出来"


def test_the_ring_shows_and_goes_away_with_the_pointer(window, qapp):
    """像素层：进来变、离开变回去（不是一直亮着，也不是永远不亮）。"""
    capsule = window.permission_menu
    capsule.resize(140, 32)
    leave(capsule)
    settle(qapp)
    resting = face(capsule)

    enter(capsule)
    settle(qapp)
    hovered = face(capsule)
    assert hovered != resting, "悬停时底下那一圈没有画出来"

    leave(capsule)
    settle(qapp)
    assert face(capsule) == resting, "指针离开后底圈必须收回去"
    assert not capsule.hover_is_visible()


def test_synthetic_enter_after_closing_the_popup_does_not_light_the_ring(window, qapp):
    """点开再点关：Qt 会补一个合成 Enter，指针其实一直没离开。

    这条守住 mixin 的原始语义——Enter 不是解除抑制的点，只有真的离开才算。
    账号胶囊的 `enterEvent` 以前就在这里把抑制清零，于是菜单关了底圈一直亮。
    """
    capsule = window.permission_menu
    capsule.resize(140, 32)
    enter(capsule)
    capsule.suppress_hover_until_leave()
    settle(qapp)
    assert not capsule.hover_is_visible()

    enter(capsule)  # 合成 Enter
    settle(qapp)
    assert not capsule.hover_is_visible(), "合成 Enter 不能点亮底圈"

    leave(capsule)
    enter(capsule)
    settle(qapp)
    assert capsule.hover_is_visible(), "真的离开再进来必须恢复"


def test_every_hover_sensitive_capsule_shares_the_same_state(window, qapp):
    """同一个 bug 在别处也会有：模型选择器、权限选择器、工作区选择器。"""
    from codepulse.desktop.shell.desktop_aether import WorkspacePicker

    widgets = {"permission": window.permission_menu, "model": window.provider_menu}
    widgets.update({f"workspace{index}": widget
                    for index, widget in enumerate(window.findChildren(WorkspacePicker))})
    checked = 0
    for name, widget in widgets.items():
        if widget is None or not widget.isVisible():
            continue
        widget.resize(140, 32)
        leave(widget)
        settle(qapp)
        before = face(widget)
        spy = PaintSpy(widget)
        enter(widget)
        settle(qapp)
        assert spy.count >= 1, f"{name} 胶囊：Enter 没有换来重绘"
        assert face(widget) != before, f"{name} 胶囊：悬停没有画出底圈"
        leave(widget)
        settle(qapp)
        checked += 1
    assert checked >= 2, f"至少要有两枚可见胶囊参与对比，实际 {checked}"


def test_keyboard_focus_still_lights_the_capsule(window, qapp):
    """修 hover 不能把键盘可达性弄丢：Tab 聚焦仍要看得见。"""
    capsule = window.permission_menu
    leave(capsule)
    settle(qapp)
    resting = face(capsule)
    capsule.setFocus(Qt.FocusReason.TabFocusReason)
    settle(qapp)
    # 焦点圈是否可见由 paints_keyboard_focus 决定，这里只要求"聚焦时不再是静止脸"。
    assert capsule.paints_keyboard_focus(), "Tab 聚焦必须被认作键盘焦点"
    assert face(capsule) != resting, "键盘聚焦时底圈/焦点圈要画出来"


def test_the_hover_wash_is_visible_against_the_composer_surface():
    """底圈画出来了，还得看得见——且与 `+` 按钮共用同一档悬停对比度。"""
    from PySide6.QtGui import QColor

    from codepulse.desktop.theme import desktop_theme as theme

    before = theme.current()
    try:
        for mode in (theme.LIGHT, theme.DARK):
            theme.set_theme(mode)
            sheet = QColor(theme.token("sheet"))
            wash = QColor(theme.token("composer_hover"))
            assert wash == QColor(theme.token("hover"))
            gap = wash.lightness() - sheet.lightness()
            if mode == theme.DARK:
                assert gap >= 8, f"深色悬停底必须比卡面亮 ≥8 灰阶，实际 {gap:+d}"
            else:
                assert gap <= -12, f"浅色悬停底必须比卡面深 ≥12 灰阶，实际 {gap:+d}"
    finally:
        theme.set_theme(before)


def test_session_popup_hover_and_cursor_stay_alive_across_directions_and_edges(qapp):
    """右键菜单上下滑动、直跳与 1px 边界落回父容器时，悬停与手形光标都不得丢失。"""
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QWidget

    from codepulse.glass.controls import GlassSessionPopup

    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.resize(400, 400)
    host.show()

    actions = [
        {"title": "置顶", "icon_name": "pin", "callback": lambda: None},
        {"title": "重命名", "icon_name": "rename", "callback": lambda: None},
        {"title": "导出", "icon_name": "export", "callback": lambda: None},
        (None, None),
        {"title": "删除", "icon_name": "trash", "callback": lambda: None, "danger": True},
    ]
    menu = GlassSessionPopup(host, actions, width=164, compact=True)
    menu.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    menu.show()
    qapp.processEvents()

    try:
        assert bool(menu.windowFlags() & Qt.WindowType.NoDropShadowWindowHint)
        assert menu.hasMouseTracking()
        assert menu.testAttribute(Qt.WidgetAttribute.WA_Hover)
        assert all(row.has_visual_icon() for row in menu.rows)

        # 模拟 150% DPI 下 MouseMove 直接落到父弹窗（包括行中段与底边 +1px 边界）
        for idx in (0, 1, 2, 3, 2, 1, 0, 2):
            row = menu.rows[idx]
            pt = QPointF(row.geometry().center())
            QApplication.sendEvent(
                menu,
                QMouseEvent(
                    QEvent.Type.MouseMove,
                    pt,
                    QPointF(menu.mapToGlobal(pt.toPoint())),
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                ),
            )
            qapp.processEvents()
            assert [r._hovered for r in menu.rows] == [i == idx for i in range(4)]
            assert menu.cursor().shape() == Qt.CursorShape.PointingHandCursor

        # 导出底边 +1px 处（模拟 150% PassThrough 舍入边界）仍归属到「导出」
        edge_pt = QPointF(menu.rows[2].geometry().center().x(), menu.rows[2].geometry().bottom() + 1)
        QApplication.sendEvent(
            menu,
            QMouseEvent(
                QEvent.Type.MouseMove,
                edge_pt,
                QPointF(menu.mapToGlobal(edge_pt.toPoint())),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        qapp.processEvents()
        assert menu.rows[2]._hovered is True
        assert menu.cursor().shape() == Qt.CursorShape.PointingHandCursor

        # 离开弹层后悬停态与光标复位
        QApplication.sendEvent(menu, QEvent(QEvent.Type.Leave))
        qapp.processEvents()
        assert not any(r._hovered for r in menu.rows)
        assert menu.cursor().shape() == Qt.CursorShape.ArrowCursor
    finally:
        menu.close()
        host.close()


def test_list_views_and_liquid_panel_enable_hover_tracking(qapp):
    """列表视口与玻璃面板必须显式开启悬停追踪，避免移上去完全不重绘。"""
    from PySide6.QtCore import QEvent, QObject, QPoint
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QComboBox, QWidget

    from codepulse.desktop.theme.desktop_combo_popup import ComboPopup
    from codepulse.desktop.theme.desktop_scrollbars import RevealListWidget
    from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceResults, WorkspaceTree
    from codepulse.glass.chrome import SessionList
    from codepulse.glass.controls import LiquidPanel

    for cls in (RevealListWidget, WorkspaceResults, WorkspaceTree, SessionList):
        view = cls()
        assert view.hasMouseTracking()
        assert view.viewport().hasMouseTracking()
        assert view.viewport().testAttribute(Qt.WidgetAttribute.WA_Hover)
        view.deleteLater()

    combo_host = QWidget()
    combo = QComboBox(combo_host)
    combo.addItems(["Alpha", "Beta"])
    combo_popup = ComboPopup(combo)
    try:
        assert combo_popup.view.hasMouseTracking()
        assert combo_popup.view.viewport().hasMouseTracking()
        assert combo_popup.view.viewport().testAttribute(Qt.WidgetAttribute.WA_Hover)
    finally:
        combo_popup.close()
        combo_popup.deleteLater()
        combo_host.deleteLater()
        qapp.processEvents()

    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.resize(300, 200)
    panel = LiquidPanel()
    panel.setParent(host)
    panel.setGeometry(40, 40, 140, 40)
    host.show()
    qapp.processEvents()

    paints = []

    class _Watch(QObject):
        def eventFilter(self, _obj, ev):
            if ev.type() == QEvent.Type.Paint:
                paints.append(1)
            return False

    watch = _Watch()
    panel.installEventFilter(watch)
    try:
        assert panel.testAttribute(Qt.WidgetAttribute.WA_Hover)
        win = host.windowHandle()
        QTest.mouseMove(win, QPoint(5, 5))
        qapp.processEvents()
        paints.clear()
        QTest.mouseMove(win, QPoint(90, 60))
        qapp.processEvents()
        assert panel._hovered is True
        assert len(paints) >= 1
    finally:
        panel.removeEventFilter(watch)
        host.close()


def test_cards_and_hover_buttons_recover_after_hover_leave_and_pass_through_labels(qapp, tmp_path):
    """自绘卡片与按钮在 HoverLeave/WindowDeactivate 丢状态后，靠 HoverMove/MouseMove 能自愈，且子标签不截断悬停。"""
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QHoverEvent
    from PySide6.QtWidgets import QWidget

    from codepulse.desktop.automation.desktop_automation_ui import PulseSwitch
    from codepulse.desktop.chat.desktop_attachments import FileAttachmentCard, SentFileChip
    from codepulse.desktop.chat.desktop_clarification import _HoverButton
    from codepulse.desktop.shell.desktop_overview_rows import _ArtifactItemRow, _CustomizeOptionRow, _QuickActionRow
    from codepulse.desktop.shell.desktop_overview_state import ArtifactItem

    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.resize(400, 400)
    sample = tmp_path / "notes.md"
    sample.write_text("hello", encoding="utf-8")

    fc = FileAttachmentCard(sample, removable=False, parent=host)
    sc = SentFileChip(sample, parent=host)
    qr = _QuickActionRow("file", "文件", lambda: None, parent=host)
    ar = _ArtifactItemRow(ArtifactItem(name="notes.md", path=str(sample), rel_path="notes.md"), lambda _p: None, parent=host)
    cr = _CustomizeOptionRow("活动任务", True, lambda _c: None, parent=host)
    hb = _HoverButton("选项", host)
    ps = PulseSwitch(host)

    try:
        # 展示性子标签全部鼠标穿透，不会让父卡片误收 Leave
        assert fc.name_label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert fc.badge.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert sc.name_label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert qr.title_label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert ar.name_label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert cr.label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert ar.testAttribute(Qt.WidgetAttribute.WA_Hover)
        assert cr.testAttribute(Qt.WidgetAttribute.WA_Hover)

        # WindowDeactivate 清掉 _hovered 后，仅收到 HoverMove（无 Enter）也能恢复悬停
        for widget in (fc, sc, qr, hb, ps):
            widget._hovered = True
            QApplication.sendEvent(widget, QEvent(QEvent.Type.WindowDeactivate))
            assert widget._hovered is False
            QApplication.sendEvent(
                widget,
                QHoverEvent(QEvent.Type.HoverMove, QPointF(6, 6), QPointF(6, 6), QPointF(4, 4)),
            )
            assert widget._hovered is True, f"{type(widget).__name__} 收到 HoverMove 后未恢复悬停态"
    finally:
        host.close()


def test_session_popup_keyboard_clears_mouse_hover_and_seam_click_activates(qapp):
    """键盘接管焦点时必须清掉旧的鼠标悬停行，且落在 1px 行缝上的左键点击能命中点亮的那一行。"""
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QWidget

    from codepulse.glass.controls import GlassSessionPopup
    from codepulse.glass.editors import TextContextPopup

    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.resize(400, 400)
    host.show()

    hits = []
    menu = GlassSessionPopup(
        host,
        [
            {"title": "置顶", "icon_name": "pin", "callback": lambda: hits.append("pin")},
            {"title": "重命名", "icon_name": "rename", "callback": lambda: hits.append("rename")},
        ],
        width=168,
        compact=False,
    )
    menu.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    menu.show()
    qapp.processEvents()
    try:
        menu._set_hovered_row(menu.rows[0])
        assert menu.rows[0]._hovered is True
        QTest.keyClick(menu, Qt.Key.Key_Down)
        qapp.processEvents()
        assert menu.keyboard_focus is True
        assert not any(r._hovered for r in menu.rows)
        assert sum(1 for r in menu.rows if bool(r.property("keyboardFocus"))) == 1

        seam = QPointF(menu.rows[0].geometry().center().x(), menu.rows[0].geometry().bottom() + 1)
        QApplication.sendEvent(
            menu,
            QMouseEvent(
                QEvent.Type.MouseButtonRelease,
                seam,
                QPointF(menu.mapToGlobal(seam.toPoint())),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        qapp.processEvents()
        assert hits == ["pin"]
    finally:
        from shiboken6 import isValid

        if isValid(menu):
            menu.close()

    # 编辑器右键菜单同样支持弹层级悬停同步与禁用行退回箭头光标
    tmenu = TextContextPopup(
        host,
        [
            ("复制", "Ctrl+C", lambda: None, True),
            ("剪切", "Ctrl+X", lambda: None, False),
            ("粘贴", "Ctrl+V", lambda: None, True),
        ],
    )
    tmenu.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    tmenu.show()
    qapp.processEvents()
    try:
        pt_en = QPointF(tmenu.rows[2].geometry().center())
        QApplication.sendEvent(
            tmenu,
            QMouseEvent(
                QEvent.Type.MouseMove,
                pt_en,
                QPointF(tmenu.mapToGlobal(pt_en.toPoint())),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        assert tmenu.rows[2]._hovered is True
        assert tmenu.cursor().shape() == Qt.CursorShape.PointingHandCursor

        pt_dis = QPointF(tmenu.rows[1].geometry().center())
        QApplication.sendEvent(
            tmenu,
            QMouseEvent(
                QEvent.Type.MouseMove,
                pt_dis,
                QPointF(tmenu.mapToGlobal(pt_dis.toPoint())),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        assert not any(r._hovered for r in tmenu.rows)
        assert tmenu.cursor().shape() == Qt.CursorShape.ArrowCursor
    finally:
        tmenu.close()
        host.close()
