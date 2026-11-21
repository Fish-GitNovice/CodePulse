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
    root = tmp_path_factory.mktemp("hover")
    providers = [SimpleNamespace(name="local", model="test-model",
                                 protocol="openai", context_window=200_000)]
    original = desktop_glass.load
    desktop_glass.load = lambda _path, **_kwargs: SimpleNamespace(providers=providers)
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
        desktop_glass.load = original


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
    """同一个 bug 在别处也会有：模型选择器、账号胶囊、工作区选择器。"""
    from codepulse.desktop.shell.desktop_account import AccountChip
    from codepulse.desktop.shell.desktop_aether import WorkspacePicker

    widgets = {"permission": window.permission_menu, "model": window.provider_menu}
    widgets.update({f"account{index}": widget
                    for index, widget in enumerate(window.findChildren(AccountChip))})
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
    """底圈画出来了，还得看得见——这是同一次反馈的另一半。

    深色档的 `hover`(#242426) 压在输入卡 `sheet`(#2c2c2e) 上只差 8 个灰阶，
    而且方向是"把自己压暗"：深色界面里悬停该提亮，暗块在暗底上等于没画。
    输入栏那几枚胶囊改用 `composer_hover` 后，这条把"方向 + 至少 12 个灰阶"
    钉住，防止有人图省事改回通用 `hover`。
    """
    from PySide6.QtGui import QColor

    from codepulse.desktop.theme import desktop_theme as theme

    before = theme.current()
    try:
        for mode in (theme.LIGHT, theme.DARK):
            theme.set_theme(mode)
            sheet = QColor(theme.token("sheet"))
            wash = QColor(theme.token("composer_hover"))
            gap = wash.lightness() - sheet.lightness()
            if mode == theme.DARK:
                assert gap >= 12, f"深色悬停底必须比卡面亮 ≥12 灰阶，实际 {gap:+d}"
            else:
                assert gap <= -12, f"浅色悬停底必须比卡面深 ≥12 灰阶，实际 {gap:+d}"
    finally:
        theme.set_theme(before)
