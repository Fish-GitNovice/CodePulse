"""Detached menus remain readable white cards in either window theme."""
import types

import pytest

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QFontDatabase, QFontMetricsF, QMouseEvent, QPalette, QTextLayout
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QStyle, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import TextContextPopup
from codepulse.desktop.desktop_glass import GlassAddPopup, GlassChoicePopup, GlassSelector, GlassSessionPopup
from codepulse.desktop.theme.desktop_popup import (
    CARD_GAP, CARD_MAX_TITLE_W, CARD_PAD_X, HoverCard,
    POPUP_MARGIN, REPLAY_GUARD_MS, style_combo_popup,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def popup_owner(qapp):
    previous = theme.current()
    owner = QWidget()
    owner.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    yield owner
    owner.close()
    owner.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    theme.set_theme(previous)


@pytest.mark.parametrize('kind', ['add', 'choice', 'session', 'text'])
def test_popup_reading_font_survives_polish_and_theme_refresh(qapp, popup_owner, kind):
    from codepulse.desktop.theme import desktop_typography as typography

    popup_owner.setStyleSheet('QWidget { font-size:20px; font-weight:700; }')
    if kind == 'add':
        popup = GlassAddPopup(popup_owner, [
            ('file', '文件', 'file', '添加图片或文本文件，也可粘贴截图', lambda: None)], 500)
    elif kind == 'choice':
        selector = GlassSelector('工具权限')
        selector.setParent(popup_owner)
        selector.addItem('请求批准', 'default', '写入文件、运行命令及受限工具按规则询问')
        popup = GlassChoicePopup(selector)
    elif kind == 'session':
        popup = GlassSessionPopup(popup_owner, [('重命名', lambda: None)])
    else:
        popup = TextContextPopup(popup_owner, [('复制', 'Ctrl+C', lambda: None, True)])
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    for mode in (theme.LIGHT, theme.DARK, theme.LIGHT):
        theme.set_theme(mode)
        theme.refresh_widgets(popup)
        qapp.processEvents()
        for widget in [popup, *popup.findChildren(QLabel), *popup.rows]:
            assert widget.font().families()[:2] == [typography.LATIN_FONT_FAMILY, typography.FONT_FAMILY]
            assert widget.font().styleStrategy() == typography.TEXT_STRATEGY
        for row in popup.rows:
            if kind in {'session', 'text'}:
                # The existing POPUP_STYLE specifies 500. Theme refresh must
                # preserve that reading weight rather than the owner's 700.
                assert int(row.font().weight()) == 500
                assert row.font().pixelSize() == typography.ui_px(typography.BODY_SIZE)
            if hasattr(row, 'detail_font'):
                assert row.detail_font.pixelSize() >= 13
                layout = QTextLayout('添加文件工具权限', row.detail_font)
                layout.beginLayout()
                line = layout.createLine()
                line.setLineWidth(500)
                layout.endLayout()
                if typography.FONT_FAMILY in QFontDatabase.families():
                    assert {run.rawFont().familyName() for run in layout.glyphRuns()} == {typography.FONT_FAMILY}
                if kind == 'choice':
                    bounds = QFontMetricsF(row.detail_font).boundingRect(
                        QRectF(row.rect().adjusted(10, 28, -10, -2)), int(Qt.TextFlag.TextWordWrap), row.description)
                    assert bounds.height() <= row.height()-30
    popup.close()


def test_add_menu_dark_card_covers_the_workspace_chip_row(qapp, popup_owner):
    """「添加」弹窗盖住「默认工作区」芯片行。

    纵向锚的是**卡面**（2026-11-21 分层投影把环加宽到 16px 后重新锚定）：

    * 卡面下沿钉在 composer.top-8。芯片钉在输入卡上方 4px、高 30
      （`WorkspacePicker.HEIGHT`），文字居中在 -26..-10；下沿到 composer.top-8
      就该把整行字吃掉，只留胶囊的圆弧底边。
    * 窗口底边因此压进输入卡顶边 `POPUP_MARGIN - 8`。压进来的只有环里**最外
      那段影子尖**（离卡 8px 处累计约 12/255，向下 8px 渐隐到 0）——分层投影
      落在下层内容上的正常形态；不能再回到当年 37/255 的整段灰带。
    """
    from codepulse.desktop.desktop_glass import SilverDesktopApp

    popup_owner.move(200, 300)
    composer = QWidget(popup_owner)
    composer.move(0, 60)
    composer.resize(400, 120)
    popup_owner.show()
    qapp.processEvents()

    stub = types.SimpleNamespace(composer=composer, screen=lambda: None)
    popup = GlassAddPopup(popup_owner, [("file", "文件", "file", "添加本地文件", lambda: None)], 400)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    origin = SilverDesktopApp._add_menu_origin(stub, popup)
    window_bottom = origin.y() + popup.height()
    card_bottom = window_bottom - POPUP_MARGIN
    composer_top = composer.mapToGlobal(QPoint(0, 0)).y()
    assert card_bottom == composer_top - 8, (card_bottom, composer_top)
    assert window_bottom <= composer_top + POPUP_MARGIN - 8, (
        f"弹窗窗口压进输入卡太多：底边 {window_bottom} > composer.top+{POPUP_MARGIN - 8}")
    popup.close()


def card_pixel(popup):
    image = popup.grab().toImage()
    ratio = popup.devicePixelRatioF()
    return image.pixelColor(round(popup.width()*ratio/2), round((POPUP_MARGIN+3)*ratio))


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("kind", ["choice", "add", "session", "text"])
def test_popup_surface_and_text_follow_the_theme(qapp, popup_owner, mode, kind):
    """弹层与菜单、输入区共用一套语义配色（docs/usage.md「外观」）。

    这条以前守的是"恒白岛"：深色档下弹层也是白卡、墨色固定 #202124。
    现在的约定是跟随主题——卡片取 @sheet、文字取 @ink；改回白岛或写死颜色，
    这里的采样就对不上。
    """
    theme.set_theme(mode)
    if kind == "choice":
        selector = GlassSelector("模型")
        selector.setParent(popup_owner)
        selector.addItem("Offline A", "a")
        selector.addItem("Offline B", "b")
        popup = GlassChoicePopup(selector)
        selector.popup = popup
    elif kind == "add":
        popup = GlassAddPopup(popup_owner, [("file", "文件", "file", "添加本地文件", lambda: None)], 430)
    elif kind == "session":
        popup = GlassSessionPopup(popup_owner, [("重命名", lambda: None), (None, None), ("删除", lambda: None)])
    else:
        popup = TextContextPopup(popup_owner, [("复制", "Ctrl+C", lambda: None, True),
                                               ("全选", "Ctrl+A", lambda: None, False)])
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    qapp.processEvents()
    for current in (mode, theme.DARK if mode == theme.LIGHT else theme.LIGHT, mode):
        theme.set_theme(current)
        theme.refresh_widgets(popup)
        qapp.processEvents()
        card = card_pixel(popup)
        sheet = theme.token_color("sheet")
        assert all(getattr(card, channel)() == getattr(sheet, channel)()
                   for channel in ("red", "green", "blue")), (
            f"{current} 档下弹层卡片应当等于 @sheet，实际 {card.getRgb()[:3]} vs {sheet.getRgb()[:3]}")
        ink = theme.token_color("ink")
        assert (card.red(), card.green(), card.blue()) != (ink.red(), ink.green(), ink.blue()), (
            "卡片和文字同色等于看不见")
        assert card.lightness() < 90 if current == theme.DARK else card.lightness() > 240
    popup.close()


def test_settings_combo_popup_follows_theme_switches(qapp, popup_owner):
    """下拉列表跟着主题走：Base 取 @sheet、Text 取 @ink（旧约定是恒白）。"""
    combo = QComboBox(popup_owner)
    combo.addItems(["浅色", "深色"])
    style_combo_popup(combo)
    for mode in (theme.LIGHT, theme.DARK, theme.LIGHT):
        theme.set_theme(mode)
        theme.refresh_widgets(popup_owner)
        qapp.processEvents()
        view = combo.view()
        sheet = theme.token_color("sheet")
        ink = theme.token_color("ink")
        assert view.palette().color(QPalette.ColorRole.Base).rgb() == sheet.rgb(), mode
        assert view.palette().color(QPalette.ColorRole.Text).rgb() == ink.rgb(), mode


# ── 悬停信息卡 ────────────────────────────────────────────────
#
# 会话行的悬停信息原本是原生提示：它按光标摆放、这一侧放不下就自己翻到另一侧，
# 结果落在行的右下方、把下面那条会话记录整条盖住；内容还铺的是完整项目路径，很长。
# 现在换成固定摆在行**右侧**的 `HoverCard`。这几条守的是"固定"和"不长"。


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_hover_card_surface_and_ink_follow_the_theme(qapp, popup_owner, mode):
    """卡片是窗口的子控件，随主题刷新；文字取 @ink，不能钉死浅色墨。"""
    popup_owner.resize(640, 420)
    theme.set_theme(mode)
    card = HoverCard(popup_owner)
    card.show_for("重构提示气泡", "3 分钟前", "CodePulse", QRect(20, 40, 200, 30))
    qapp.processEvents()
    for current in (mode, theme.DARK if mode == theme.LIGHT else theme.LIGHT, mode):
        theme.set_theme(current)
        theme.refresh_widgets(popup_owner)
        theme.refresh_widgets(card)
        qapp.processEvents()
        surface = card_pixel(card)
        sheet = theme.token_color("sheet")
        assert (surface.red(), surface.green(), surface.blue()) == (sheet.red(), sheet.green(), sheet.blue()), current
        assert surface.alpha() == 255
        ink = theme.token_color("ink").name().lower()
        muted = theme.token_color("muted").name().lower()
        assert ink in card.title.styleSheet().lower(), (current, card.title.styleSheet())
        assert muted in card.project.styleSheet().lower(), (current, card.project.styleSheet())
    card.close()


def _click(widget):
    """左键按一下（直接投递，不转事件循环：Qt 的重放就是同步的）。"""
    for kind, buttons in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
                          (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
        position = widget.rect().center()
        QApplication.sendEvent(widget, QMouseEvent(
            kind, position, widget.mapToGlobal(position), Qt.MouseButton.LeftButton,
            buttons, Qt.KeyboardModifier.NoModifier))


def _double_click(widget):
    """连点两下时，第二下在系统看来只有 MouseButtonDblClick。"""
    for kind, buttons in ((QEvent.Type.MouseButtonDblClick, Qt.MouseButton.LeftButton),
                          (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
        position = widget.rect().center()
        QApplication.sendEvent(widget, QMouseEvent(
            kind, position, widget.mapToGlobal(position), Qt.MouseButton.LeftButton,
            buttons, Qt.KeyboardModifier.NoModifier))


def test_double_clicking_the_selector_again_closes_the_choices(qapp, popup_owner):
    """点开 → 马上再点同一处（系统合成双击）：必须收起，不能"关掉又打开"。"""
    selector = GlassSelector("模型")
    selector.setParent(popup_owner)
    selector.addItem("Offline A", "a")
    selector.showPopup()
    qapp.processEvents()
    assert selector.popup is not None
    _double_click(selector)
    assert selector.popup is None
    QTest.qWait(30)
    _click(selector)
    assert selector.popup is not None
    selector.popup.close()


def test_clicking_the_selector_again_closes_the_choices(qapp, popup_owner):
    """点回选择器 = 收起弹层。

    用户报的正是这一类：弹层开着时再点触发器没反应，只能点别处。触发器上的
    按下要么落到弹层窗口（Qt 收起后还会把这次按下重放给触发器），要么直接
    落到触发器——两条路径都得收起，且都不得重开。
    """
    selector = GlassSelector("模型")
    selector.setParent(popup_owner)
    selector.addItem("Offline A", "a")
    selector.addItem("Offline B", "b")
    selector.showPopup()
    qapp.processEvents()
    assert selector.popup is not None

    _click(selector)
    assert selector.popup is None

    # 闸门只在"按下落到弹层窗口"时才上，这里是直接点在触发器上：下一照常打开。
    QTest.qWait(30)
    _click(selector)
    assert selector.popup is not None
    selector.popup.close()


def test_press_on_the_popup_over_the_trigger_swallows_the_replayed_press(qapp, popup_owner):
    """点触发器时按下先落到弹层窗口，Qt 收起弹层后还可能把这次按下**重放**回来。

    这里按真实落点复现：先往弹层投一次"压在触发器上"的按下（此时 Qt 会收起弹层、
    并可能重放），再把重放回来的那一下补给选择器。闸门必须吞掉它，否则弹层刚
    收起又打开——用户看到的就是"点了没反应"。
    """
    selector = GlassSelector("模型")
    selector.setParent(popup_owner)
    selector.addItem("Offline A", "a")
    selector.showPopup()
    qapp.processEvents()
    popup = selector.popup
    centre = selector.mapToGlobal(selector.rect().center())
    QApplication.sendEvent(popup, QMouseEvent(
        QEvent.Type.MouseButtonPress, popup.mapFromGlobal(centre), centre,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    assert popup.testAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
    popup.close()                   # Qt 用 closePopup 收起弹层：只 hide，不发 QCloseEvent
    _click(selector)                # 重放回来的那一下
    assert selector.popup is None


def test_a_later_click_on_the_selector_opens_again(qapp, popup_owner):
    """闸门只管"紧接着的那一次重放"，用户过一会儿再点必须能正常打开。"""
    selector = GlassSelector("模型")
    selector.setParent(popup_owner)
    selector.addItem("Offline A", "a")
    selector.showPopup()
    qapp.processEvents()
    popup = selector.popup
    centre = selector.mapToGlobal(selector.rect().center())
    QApplication.sendEvent(popup, QMouseEvent(
        QEvent.Type.MouseButtonPress, popup.mapFromGlobal(centre), centre,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    popup.close()
    QTest.qWait(REPLAY_GUARD_MS + 150)
    _click(selector)
    assert selector.popup is not None
    selector.popup.close()


def test_destroyed_popup_reference_counts_as_closed(qapp, popup_owner):
    """弹层被 WA_DeleteOnClose 销毁后，残留的包装对象不能让触发器变成"永远收起"。"""
    from codepulse.desktop.theme.desktop_popup import popup_open

    selector = GlassSelector("模型")
    selector.setParent(popup_owner)
    selector.addItem("Offline A", "a")
    selector.showPopup()
    qapp.processEvents()
    popup = selector.popup
    popup.close()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not popup_open(popup)
    assert not popup_open(None)


def test_menu_clicks_and_choice_navigation_preserve_callbacks(qapp, popup_owner):
    actions = []
    menu = GlassSessionPopup(popup_owner, [("重命名", lambda: actions.append("rename")),
                                          (None, None), ("删除", lambda: actions.append("delete"))])
    menu.rows[1].click()
    assert actions == ["delete"]
    selector = GlassSelector("模型")
    selector.setParent(popup_owner)
    selector.addItem("Offline A", "a")
    selector.addItem("Offline B", "b")
    choice = GlassChoicePopup(selector)
    selector.popup = choice
    choice.choose(1)
    assert selector.currentData() == "b"
    assert selector.popup is None


def test_hover_card_sits_to_the_right_of_its_row_top_aligned(qapp, popup_owner):
    """位置只跟锚点有关：卡面右缘贴出去 `CARD_GAP`，上边跟锚点行齐平。

    卡面缝与 tooltip 的 TIP_GAP 同源（见 `HoverCard._place`）：gap 参数已减掉
    窗口自带的 POPUP_MARGIN 透明投影环，断言按卡面（x + POPUP_MARGIN）算。
    """
    popup_owner.resize(900, 500)
    card = HoverCard(popup_owner)
    row = QRect(30, 120, 180, 28)
    card.show_for("你好", "刚刚", "CodePulse", row)
    qapp.processEvents()
    assert card.x() + POPUP_MARGIN == row.right() + 1 + CARD_GAP
    assert card.y() == row.top()
    # 整张卡（卡面）都在锚点右侧，绝不压住这一行本身、也不遮住下一行；
    # 窗口左缘含透明投影环，会比卡面凸出一圈。
    assert card.x() + POPUP_MARGIN > row.right()
    assert card.geometry().bottom() < popup_owner.height()
    card.close()


def test_hover_card_previews_the_reply_and_activates_on_click(qapp, popup_owner):
    """Simplified hover card omits verbose reply preview and activates the session on click."""
    popup_owner.resize(900, 500)
    card = HoverCard(popup_owner)
    spy = QSignalSpy(card.activated)
    card.show_for("继续完善侧栏", "刚刚", "CodePulse", QRect(30, 120, 180, 28),
                  preview="这次换成中性桌面工具的语言，不再靠换色和圆角冒充重设计。")
    qapp.processEvents()
    assert not hasattr(card, "preview")
    assert card.title.text() == "继续完善侧栏"
    assert card.project.text() == "CodePulse"
    assert card.time.text() == "刚刚"
    QTest.mouseClick(card, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert spy.count() == 1
    card.close()


def test_hover_card_wraps_a_long_project_path_instead_of_stretching(qapp, popup_owner):
    """短标题与长标题共用同一固定宽度：长标题折行封顶，短标题也不再缩成一小块。"""
    popup_owner.resize(1200, 600)
    card = HoverCard(popup_owner)
    row = QRect(30, 60, 180, 28)
    card.show_for("你知道一人之下吗？", "25 天前", "默认工作区", row)
    qapp.processEvents()
    fixed_width, short_height = card.width(), card.height()
    ceiling = POPUP_MARGIN * 2 + CARD_PAD_X * 2 + CARD_MAX_TITLE_W
    assert fixed_width == ceiling

    card.show_for("C:" + "\\very-long-folder-name" * 6, "刚刚", "CodePulse", row)
    qapp.processEvents()
    assert card.width() == ceiling            # 标题被截到上限，宽度不再跟着内容涨
    # 时间和工作区共用底行，不再横向撑宽（卡面宽 = 内容上限，窗口只多两圈投影环）。
    assert card.width() - 2 * POPUP_MARGIN == CARD_MAX_TITLE_W + 2 * CARD_PAD_X
    assert card.height() > short_height       # 多出来的字换行，而不是撑宽
    assert card.title.height() <= card.title.fontMetrics().lineSpacing() * 2 + 2
    assert card.title.text().endswith("…")
    assert card.width() == fixed_width
    card.show_for("你知道一人之下吗？", "25 天前", "默认工作区", row)
    qapp.processEvents()
    assert (card.width(), card.height()) == (fixed_width, short_height)

    # 指定 max_width 时短标题和长标题统一收在相同宽度上限内。
    capped = POPUP_MARGIN * 2 + 190
    card.show_for("你好", "刚刚", "CodePulse", row, max_width=capped)
    qapp.processEvents()
    assert card.width() == capped
    card.show_for("你是一位资深 HTML5 游戏开发工程师与视觉设计师。请帮我制作一款高完成度游戏",
                  "17 小时前", "飞机大战", row, max_width=capped)
    qapp.processEvents()
    assert card.width() == capped

    win_path = r"C:\Users\admin\.codepulse\users\0db0f91525639196\chats\roadster-c-ramp\index.html"
    card.show_for(win_path, "刚刚", "CodePulse", row)
    qapp.processEvents()
    assert not card.title.text().splitlines()[0].endswith(":")
    card.close()



def _restless_trigger(qapp):
    """一枚带 :hover/:focus 灰底样式的触发器（复刻 artifactMore 的样式契约）。"""
    from PySide6.QtWidgets import QPushButton

    trigger = QPushButton('⋯')
    trigger.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    theme.style_widget(trigger, 'QPushButton:hover, QPushButton:focus { background:@selected; }')
    trigger.show()
    return trigger


def _mark_stale(trigger):
    """把真实场景里"弹层收起后卡住"的两套状态手动摆出来：悬停 + 焦点。"""
    trigger.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
    trigger.setFocus()


def test_mouse_dismissed_popup_returns_trigger_to_rest(qapp):
    """弹层收起后触发器必须回到静止态：悬停属性清掉、焦点也清掉。

    这是项目级设计约定（见 desktop_popup.settle_popup_trigger 的说明）：
    收起路径不能依赖 Qt 自己补发的 Leave——它是否到达取决于平台输入路由。
    """
    trigger = _restless_trigger(qapp)
    menu = GlassSessionPopup(trigger, [('打开文件夹', lambda: None)])
    menu.trigger = trigger
    menu.show()
    # 鼠标按下进过弹层（点击触发器收起的真实路径）：这条按下让收起按鼠标语义处理。
    QTest.mousePress(menu, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
    QTest.mouseRelease(menu, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
    _mark_stale(trigger)
    menu.close()
    QTest.qWait(1)
    qapp.processEvents()
    assert not trigger.underMouse()
    assert not trigger.hasFocus()
    trigger.deleteLater()


def test_keyboard_dismissal_settle_keeps_focus_while_mouse_dismissal_clears_it(qapp):
    """settle 的焦点决策表：Esc / 程序收起（mouse_dismissed=False）不清焦点，
    焦点留给键盘用户（可按 Enter 重开或 Tab 走）；鼠标收起清掉灰底焦点。
    悬停归位两种收起都要做（由 test_mouse_dismissed_popup_returns_trigger_to_rest
    通过真实 hideEvent 路径锁住）。"""
    from codepulse.desktop.theme.desktop_popup import settle_popup_trigger

    trigger = _restless_trigger(qapp)
    QApplication.setActiveWindow(trigger)   # 离屏窗口默认不激活，焦点落不下去
    trigger.setFocus()
    qapp.processEvents()
    assert trigger.hasFocus()
    settle_popup_trigger(trigger, mouse_dismissed=False)
    assert trigger.hasFocus()
    settle_popup_trigger(trigger, mouse_dismissed=True)
    assert not trigger.hasFocus()
    trigger.deleteLater()


def test_qmenu_trigger_reset_helper(qapp):
    """原生 QMenu 的触发器走 attach_popup_trigger_reset 得到同样的归位保证。"""
    from PySide6.QtWidgets import QMenu, QPushButton

    trigger = QPushButton('⋯')
    trigger.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    trigger.show()
    menu = QMenu()
    menu.addAction('占位项', lambda: None)   # 空 QMenu 不会显示，aboutToHide 也就不会触发
    from codepulse.desktop.theme.desktop_popup import attach_popup_trigger_reset
    attach_popup_trigger_reset(menu, trigger)
    menu.popup(QPoint(40, 40))
    qapp.processEvents()
    _mark_stale(trigger)
    menu.close()
    QTest.qWait(1)
    qapp.processEvents()
    assert not trigger.underMouse()
    menu.deleteLater()
    trigger.deleteLater()


# ── 「添加」菜单的栅格与键盘路径 ────────────────────────────────

def test_add_menu_uses_the_compact_grid(popup_owner):
    """卡宽贴着最长标题收、行高 34、分组线各占一格：调用方给的宽度只是上限。"""
    from codepulse.desktop.theme.desktop_typography import ui_px
    from codepulse.glass.controls import ADD_CARD_WIDTH, ADD_ROW_HEIGHT

    popup = GlassAddPopup(popup_owner, [
        ("file", "文件", "file", "添加本地文件", lambda: None),
        None,
        ("goal", "目标", "goal", "设置长期目标", lambda: None),
    ], 900)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    qapp_process()
    # 没有说明列以后宽度按标题算：短标题的卡远窄于上限，最长的那行才撑到顶。
    narrow = popup.width()
    assert narrow < ui_px(ADD_CARD_WIDTH)
    assert len(popup.rules) == 1
    for row in popup.rows:
        assert row.height() == ui_px(ADD_ROW_HEIGHT)
    popup.close()
    qapp_process()

    wide = GlassAddPopup(popup_owner, [
        ("file", "引用对话中的文件", "file", "本会话用过的文件", lambda: None)], 900)
    wide.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    wide.show()
    qapp_process()
    assert wide.width() > narrow
    assert wide.width() <= ui_px(ADD_CARD_WIDTH)
    wide.close()
    qapp_process()


def test_add_menu_draws_only_titles(popup_owner):
    """行里只有标题：说明文字不进画面，但仍留在 tooltip 里。

    用户 2026-11-16 砍掉了右侧那列灰色说明。同一行换成任意说明词，渲染出的
    像素必须一模一样——否则说明列又被谁偷偷画回来了。
    """
    def render(detail):
        popup = GlassAddPopup(popup_owner, [
            {"icon": "file", "title": "文件", "detail": detail, "callback": lambda: None}], 600)
        popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        popup.show()
        qapp_process()
        image = popup.grab().toImage()
        assert popup.rows[0].toolTip() == detail
        popup.close()
        qapp_process()
        return image

    assert render("图片、PDF、Word、Excel") == render("")


def test_add_menu_enter_activates_the_focused_row(popup_owner):
    """回车/空格要能确认：QPushButton 在非对话框窗口里不响应 Return。"""
    calls = []
    popup = GlassAddPopup(popup_owner, [
        ("file", "文件", "file", "添加本地文件", lambda: calls.append("file"))], 600)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    qapp_process()
    QTest.keyClick(popup.rows[0], Qt.Key.Key_Return)
    assert calls == ["file"]


def test_add_menu_keyboard_skips_disabled_rows(popup_owner):
    popup = GlassAddPopup(popup_owner, [
        {"title": "文件", "detail": "当前不能添加", "callback": lambda: None, "enabled": False},
        {"title": "目标", "detail": "设置长期目标", "callback": lambda: None},
    ], 600)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    qapp_process()
    assert not popup.rows[0].isEnabled()
    assert popup.rows[1].hasFocus()
    QTest.keyClick(popup, Qt.Key.Key_Down)
    assert popup.rows[1].hasFocus()
    popup.close()


def test_add_menu_reports_closed_once(popup_owner):
    """Qt 收起 Popup 只 hide、不发 closeEvent：两条路径都通知一次，且只一次。"""
    closed = []
    popup = GlassAddPopup(popup_owner, [
        ("file", "文件", "file", "添加本地文件", lambda: None)], 600,
        on_close=lambda: closed.append(True))
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    qapp_process()
    popup.close()
    qapp_process()
    assert closed == [True]


def qapp_process():
    QApplication.processEvents()


# ── 技能面板：可搜索、说明单行省略 ─────────────────────────────

def test_skill_panel_keeps_one_line_per_description(popup_owner):
    """每行固定两行式：名称 + 一行说明；长说明省略，不换行、不撑高行。

    参考稿（2026-11-20）就是这么排的：一列技能扫读时靠"名字 + 前半句"定位，
    换行会让每行高度各不相同、列表参差不齐。行高不再与文本长度挂钩，所以这
    里断的是"**原文保留 + 行高相同 + 完整句子还能读到**"三件事，而不是旧版
    的"描述越长行越高"。
    """
    from codepulse.glass.controls import SKILL_ROW_HEIGHT, SkillPanel
    from codepulse.desktop.theme.desktop_typography import ui_px
    from PySide6.QtGui import QFontMetricsF

    long_text = "这是一个很长的技能说明，长到在紧凑卡里一定会被截成半句，但完整句子要留在 tooltip 里"
    panel = SkillPanel(popup_owner, [
        {"name": "documents", "detail": long_text, "callback": lambda on: None},
        {"name": "test", "detail": "短说明", "callback": lambda on: None},
    ], 700)
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    QApplication.processEvents()
    assert panel.rows[0].detail == long_text
    # 说明确实放不下：省略号这条路必须被走到。
    assert QFontMetricsF(panel.rows[0].detail_font).horizontalAdvance(long_text) > panel.rows[0]._text_width()
    # 被截断的长说明只留正文在 tooltip 里；放得下的短说明不再弹多余气泡。
    assert panel.rows[0].toolTip() == long_text
    assert panel.rows[1].toolTip() == ""
    assert bool(panel.rows[0].accessibleDescription())
    assert panel.rows[0].height() == panel.rows[1].height() == ui_px(SKILL_ROW_HEIGHT)
    panel.close()
    QApplication.processEvents()


def test_builtin_skills_fit_one_line_without_tooltip_and_choice_rows_stay_quiet(popup_owner):
    """内置技能说明不截断也不重复弹气泡；下拉选项行已展示全文，不再额外设 tooltip。"""
    from codepulse.glass.controls import GlassChoicePopup, GlassSelector, SkillPanel
    from codepulse.skills.catalog import BUILTIN_DIR
    from codepulse.skills.parser import parse_skill_dir
    from codepulse.skills.types import SkillSource

    skills = [
        {"name": meta.name, "detail": meta.description, "callback": lambda on: None}
        for meta in (parse_skill_dir(d, SkillSource.BUILTIN).meta
                     for d in sorted(BUILTIN_DIR.iterdir()) if d.is_dir())
    ]
    panel = SkillPanel(popup_owner, skills, 700,
                       install=lambda: None, manage=lambda: None)
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    QApplication.processEvents()
    assert panel.rows and all(row.toolTip() == "" for row in panel.rows)
    assert all(row.toolTip() == "" for row in panel.actions)
    panel.close()

    selector = GlassSelector("能力模式")
    selector.setParent(popup_owner)
    selector.addItem("快速", "fast", "简短直接")
    popup = GlassChoicePopup(selector)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    QApplication.processEvents()
    assert popup.rows[0].toolTip() == ""
    assert popup.rows[0].accessibleDescription() == "简短直接"
    popup.close()
    selector.deleteLater()
    QApplication.processEvents()


def test_skill_panel_enter_opens_the_first_match(popup_owner):
    calls = []
    from codepulse.glass.controls import SkillPanel

    panel = SkillPanel(popup_owner, [
        {"name": "commit", "detail": "生成提交信息", "callback": lambda on: calls.append("commit")},
        {"name": "test", "detail": "跑测试", "callback": lambda on: calls.append("test")},
    ], 700)
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    QApplication.processEvents()
    panel.search.setText("co")
    QApplication.processEvents()
    assert [row.title for row in panel.rows if not row.isHidden()] == ["commit"]
    QTest.keyClick(panel.search, Qt.Key.Key_Return)
    QApplication.processEvents()
    assert calls == ["commit"]


def test_skill_panel_toggles_in_place_without_closing(popup_owner):
    """装技能很少只装一个：点一行只翻转勾，面板留着让用户接着挑。"""
    from codepulse.glass.controls import SkillPanel

    state = {}

    def toggle(name):
        def apply(on):
            state[name] = on
            return on
        return apply

    panel = SkillPanel(popup_owner, [
        {"name": "commit", "detail": "生成提交信息", "callback": toggle("commit")},
        {"name": "design", "detail": "排版", "callback": toggle("design")},
    ], 700)
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    QApplication.processEvents()

    panel.rows[0].click()
    QApplication.processEvents()
    assert panel.isVisible(), "点技能行后面板被关掉了"
    assert panel.rows[0].active is True and state == {"commit": True}
    assert panel.active_count() == 1 and "已激活 1" in panel.heading.text()

    panel.rows[1].click()
    QApplication.processEvents()
    assert panel.isVisible() and panel.active_count() == 2
    assert state == {"commit": True, "design": True}
    assert "已激活 2" in panel.heading.text()

    # 再点回去是停用，不是"又激活一次"。
    panel.rows[0].click()
    QApplication.processEvents()
    assert panel.isVisible() and panel.active_count() == 1
    assert state["commit"] is False and "已激活 1" in panel.heading.text()

    panel.close()
    QApplication.processEvents()


def test_skill_panel_keeps_the_hook_off_when_activation_is_refused(popup_owner):
    """预算不足时激活会被拒：勾不能停在已激活上，标题也不能骗人。"""
    from codepulse.glass.controls import SkillPanel

    panel = SkillPanel(popup_owner, [
        {"name": "huge", "detail": "正文超出注入预算", "callback": lambda on: False},
    ], 700)
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    QApplication.processEvents()

    panel.rows[0].click()
    QApplication.processEvents()
    assert panel.rows[0].active is False
    assert panel.active_count() == 0
    assert "已激活" not in panel.heading.text()
    assert panel.isVisible()

    panel.close()
    QApplication.processEvents()


def test_skill_panel_management_actions_still_close_it(popup_owner):
    """底部「从本地添加技能」「管理技能」是动作，不是开关：点完就该收起。"""
    from codepulse.glass.controls import SkillPanel

    calls = []
    panel = SkillPanel(popup_owner, [
        {"name": "commit", "detail": "生成提交信息", "callback": lambda on: True},
    ], 700, install=lambda: calls.append("install"), manage=lambda: calls.append("manage"),
        on_close=lambda: calls.append("closed"))
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    QApplication.processEvents()

    assert [row.title for row in panel.actions] == ["从本地添加技能", "管理技能"]
    panel.actions[0].click()
    QApplication.processEvents()
    # 收起通知在前、动作在后：面板对象在这一刻已经 deleteLater，不能再读它。
    assert calls == ["closed", "install"]


# ── 两级菜单：行尾箭头与子卡（参考稿 2026-11-20）────────────────
#
# 用户给的参考图是"行尾一个 ›，点开在**右侧**长出下一层"。两条都要守：
# 箭头真的画在行尾；子卡的高度是**算出来的**，不能在卡片底边把一行切成两半
#（截图里「管理技能」和列表末行都被削过）。


def _right_strip_ink(row):
    """行尾（箭头那一段）有多少"墨"：和行内底色不同的像素数。

    不能按 alpha 数：首行带焦点，整块行底本来就画满了不透明底色。
    """
    from codepulse.glass.controls import ADD_CHEVRON_WIDTH, ADD_TITLE_PAD
    from codepulse.desktop.theme.desktop_typography import ui_px

    image = row.grab().toImage()
    ratio = row.devicePixelRatioF()
    left = round((row.width() - ui_px(ADD_TITLE_PAD) - ui_px(ADD_CHEVRON_WIDTH)) * ratio)
    right = round((row.width() - ui_px(ADD_TITLE_PAD)) * ratio)
    top, bottom = round(4 * ratio), round((row.height() - 4) * ratio)
    background = image.pixelColor(round(4 * ratio), round(row.height() * ratio / 2))
    count = 0
    for x in range(left, right):
        for y in range(top, bottom):
            colour = image.pixelColor(x, y)
            if (abs(colour.red() - background.red()) + abs(colour.green() - background.green())
                    + abs(colour.blue() - background.blue())) > 40:
                count += 1
    return count


def test_add_menu_draws_a_chevron_only_on_rows_with_a_submenu(popup_owner):
    def render(submenu):
        entry = {"icon": "skill", "title": "技能", "detail": ""}
        if submenu:
            entry["submenu"] = lambda row: None
        else:
            entry["callback"] = lambda: None
        popup = GlassAddPopup(popup_owner, [entry], 600)
        popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        popup.show()
        qapp_process()
        row = popup.rows[0]
        ink = _right_strip_ink(row)
        popup.close()
        qapp_process()
        return ink

    plain, arrow = render(False), render(True)
    assert plain == 0, "没有下一层的行不该在行尾画东西"
    assert arrow > 0, "有下一层的行必须画出行尾箭头"


def test_add_menu_keeps_itself_open_for_a_submenu_row(popup_owner):
    """点「技能」这类行：菜单不收起，行点亮，锚点交回给调用方去挂子卡。"""
    opened = []
    popup = GlassAddPopup(popup_owner, [
        {"icon": "skill", "title": "技能", "detail": "", "submenu": opened.append},
    ], 600)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    qapp_process()
    popup.rows[0].click()
    qapp_process()

    assert popup.isVisible(), "子菜单行把父菜单关掉了（于是没有下一层可点）"
    assert opened == [popup.rows[0]]
    assert popup.rows[0].open is True, "展开的那一行必须保持高亮，否则看不出子卡从哪来"
    assert popup.open_row is popup.rows[0]

    popup.clear_open_row()
    assert popup.rows[0].open is False and popup.open_row is None
    popup.close()
    qapp_process()


def test_add_menu_still_closes_for_a_plain_action_row(popup_owner):
    from codepulse.desktop.theme.desktop_popup import popup_open

    calls = []
    popup = GlassAddPopup(popup_owner, [
        {"icon": "file", "title": "文件", "detail": "", "callback": lambda: calls.append("file")},
    ], 600)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    qapp_process()
    popup.rows[0].click()
    qapp_process()
    assert calls == ["file"]
    assert not popup_open(popup), "普通动作行点完就该收起"


def test_skill_panel_shows_whole_rows_only(popup_owner):
    """列表高度必须落在"整行"上，卡片高度必须等于布局最小值（不裁最后一行）。"""
    from codepulse.desktop.theme.desktop_typography import ui_px
    from codepulse.glass.controls import SKILL_ROW_GAP, SkillPanel

    panel = SkillPanel(popup_owner, [
        {"name": f"skill-{index}", "detail": "短说明", "callback": lambda on: None}
        for index in range(24)
    ], None)
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.fit_to_height(560)
    panel.show()
    QApplication.processEvents()
    panel.fit_to_height(560)

    heights = [row.height() for row in panel.rows if not row.isHidden()]
    gap = round(ui_px(SKILL_ROW_GAP))
    prefixes, total = set(), 0
    for index, height in enumerate(heights):
        total += height if index == 0 else height + gap
        prefixes.add(total)
    assert panel.scroll.height() in prefixes, (
        f"列表高度 {panel.scroll.height()} 不是整行高度，底边会切掉半行")
    assert panel.height() == panel.layout().minimumSize().height(), "卡片比内容矮：最后一行被裁"
    assert panel.height() <= 560, "卡片超出了调用方给的预算"
    panel.close()
    QApplication.processEvents()


def test_skill_panel_shrinks_its_list_to_the_screen_budget(popup_owner):
    """屏幕只给 300：列表退到一两行，整张卡片仍在预算之内。"""
    from codepulse.glass.controls import SkillPanel

    panel = SkillPanel(popup_owner, [
        {"name": f"skill-{index}", "detail": "说明", "callback": lambda on: None}
        for index in range(24)
    ], None)
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    QApplication.processEvents()
    panel.fit_to_height(300)
    assert panel.height() <= 300
    assert panel.scroll.height() >= panel.rows[0].height()
    panel.close()
    QApplication.processEvents()


def test_skill_panel_reports_the_smallest_card_it_can_still_use(popup_owner):
    """`min_card_height` 是调用方压高度的下界，`fit_to_height` 只保证"放得进"。

    行贴着屏幕底边时，调用方拿这个下界跟"下方还剩多少"取大——宁可让卡片往上
    借一点空间，也不要压成只剩标题（2026-11-20 用户截图里最后一行就是这么丢的）。
    """
    from codepulse.glass.controls import SkillPanel

    panel = SkillPanel(popup_owner, [
        {"name": f"skill-{index}", "detail": "说明", "callback": lambda on: None}
        for index in range(24)
    ], None)
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    QApplication.processEvents()

    floor = panel.min_card_height()
    assert floor > panel.rows[0].height(), "下界里连一行都放不下"
    panel.fit_to_height(floor)
    assert panel.height() <= floor
    # 压到下界时列表还剩整行可看，而且是"被压过"的（没长回设计上限）。
    assert panel.scroll.height() >= panel.rows[0].height()
    assert panel.scroll.height() < panel._design_list_cap
    panel.close()
    QApplication.processEvents()


def test_hover_card_combines_project_and_time_into_single_meta_row(qapp, popup_owner):
    """悬停卡简化为两层：标题中等字重，下方合并工作区与时间为一行元信息。"""
    popup_owner.resize(640, 420)
    theme.set_theme(theme.LIGHT)
    card = HoverCard(popup_owner)
    card.show_for("Fix Rounded Fullscreen UI", "Updated 19:24", "CodePulse", QRect(20, 40, 180, 30))
    qapp.processEvents()
    assert card.title.font().weight() == 500
    assert card.title.geometry().bottom() < card.meta.geometry().top()
    assert not card.project.isHidden()
    assert not card.separator.isHidden()
    assert not card.time.isHidden()
    assert card.project.geometry().right() < card.separator.geometry().left()
    assert card.separator.geometry().right() < card.time.geometry().left()

    card.show_for("只有工作区", "", "CodePulse", QRect(20, 40, 180, 30))
    qapp.processEvents()
    assert not card.meta.isHidden()
    assert not card.project.isHidden()
    assert card.separator.isHidden()
    assert card.time.isHidden()

    card.show_for("无元信息", "", "", QRect(20, 40, 180, 30))
    qapp.processEvents()
    assert card.meta.isHidden()
    card.close()


def test_hover_card_cjk_title_and_meta_never_clip_and_strip_inline_code_ticks(qapp, popup_owner):
    """混排中文回退字体（Noto Sans SC）行高高于主字体 Inter，不能被 lineSpacing()*2+2 裁切，且去掉行内代码反引号。"""
    from codepulse.desktop.theme.desktop_popup import _shaped_height
    from codepulse.sessions import Message, title_from_messages

    raw = "我要开发一个单文件 HTML（`index.html`）的雨夜港口 3D 第一人称视角探索网页"
    assert "`" not in title_from_messages([Message("user", raw)])
    assert "index.html" in title_from_messages([Message("user", raw)])

    popup_owner.resize(900, 500)
    card = HoverCard(popup_owner)
    card.show_for(raw, "5 天前", "默认工作区", QRect(20, 40, 200, 28))
    qapp.processEvents()
    assert "`" not in card.title.text()
    assert card.title.height() >= _shaped_height(card.title, card.title.text(), card.title.width())
    assert card.title.height() >= card.title.heightForWidth(card.title.width()) - 1
    meta_need = max(
        _shaped_height(card.project, card.project.text(), card.project.width()),
        _shaped_height(card.time, card.time.text(), card.time.width()),
    )
    assert card.meta.height() >= meta_need
    assert card.title.geometry().bottom() < card.meta.geometry().top()
    card.close()


def test_popup_gaussian_shadow_has_smooth_decay_and_subtle_border(qapp, popup_owner):
    """全项目浮层在浅色下应具备轻柔连续扩散的底部阴影与极细轮廓，不留平直灰条。"""
    from codepulse.desktop.theme.desktop_popup import WhitePopup, popup_card_border
    from codepulse.desktop.theme.desktop_ui import StatusToast

    theme.set_theme(theme.LIGHT)
    edge = popup_card_border()
    assert 16 <= edge.alpha() <= 28
    assert WhitePopup.corner_radius == 14

    popup_owner.resize(480, 260)
    popup_owner.setStyleSheet("background: #ffffff;")
    popup_owner.show()
    card = HoverCard(popup_owner)
    card.show_for("Fix Rounded Fullscreen UI", "Updated 19:24", "CodePulse", QRect(16, 40, 120, 30))
    qapp.processEvents()

    image = popup_owner.grab(card.geometry()).toImage()
    ratio = image.devicePixelRatio() or 1.0
    cx = round(card.width() * ratio / 2)
    surface_bottom = round((card.height() - POPUP_MARGIN) * ratio)
    samples = [
        image.pixelColor(cx, min(image.height() - 1, surface_bottom + round(d * ratio))).red()
        for d in range(1, 14)
    ]
    # 从贴近下边线处温和变亮到接近纯白，且相邻像素不能出现大段卡死灰条
    assert samples[0] >= 225
    assert samples[-1] >= 252
    assert all(b >= a for a, b in zip(samples, samples[1:])), samples

    toast = StatusToast(popup_owner)
    toast.show_message("已保存")
    qapp.processEvents()
    t_img = popup_owner.grab(toast.geometry()).toImage()
    t_ratio = t_img.devicePixelRatio() or 1.0
    t_bottom = round((toast.height() - StatusToast.SHADOW_PAD) * t_ratio)
    t_edge = t_img.pixelColor(round(toast.width() * t_ratio / 2), t_bottom + 1).red()
    assert 236 <= t_edge <= 252
    card.close()
    toast.hide()


def test_session_popup_keyboard_focus_only_lights_up_on_navigation(qapp, popup_owner):
    """鼠标打开菜单时首行不亮默认焦点底色，按方向键后才亮，鼠标进入再清回纯悬停。"""
    popup_owner.resize(400, 300)
    popup_owner.show()
    menu = GlassSessionPopup(
        popup_owner,
        [("打开文件夹", lambda: None), ("复制文件路径", lambda: None), (None, None), ("删除", lambda: None)],
        width=None,
        compact=True,
    )
    menu.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    menu.show()
    qapp.processEvents()

    assert menu.corner_radius == 12
    assert not any(bool(row.property("keyboardFocus")) for row in menu.rows)

    QTest.keyClick(menu, Qt.Key.Key_Down)
    qapp.processEvents()
    assert menu.keyboard_focus is True
    assert any(bool(row.property("keyboardFocus")) for row in menu.rows)

    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent

    menu.rows[0].enterEvent(QEnterEvent(QPointF(4, 4), QPointF(4, 4), QPointF(4, 4)))
    qapp.processEvents()
    assert menu.keyboard_focus is False
    assert not any(bool(row.property("keyboardFocus")) for row in menu.rows)
    menu.close()


def test_white_popup_clamps_to_screen_when_positioned_outside(qapp, popup_owner):
    """任何 WhitePopup 子类即使被定位到屏幕边缘外，显示时也会被夹回可用屏幕内。"""
    from codepulse.desktop.theme.desktop_popup import WhitePopup

    popup = WhitePopup(popup_owner)
    popup.setFixedSize(180, 120)
    area = qapp.primaryScreen().availableGeometry()
    popup.move(area.right() + 50, area.bottom() + 50)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    popup.show()
    qapp.processEvents()
    assert area.contains(popup.frameGeometry())
    popup.close()


def test_compact_session_popup_has_snug_refined_proportions(qapp, popup_owner):
    """侧栏紧凑右键菜单保持紧凑圆角、统一行高，且置顶/取消置顶状态宽度一致不二次放大。"""
    from codepulse.desktop.theme import desktop_typography as typography

    previous_size = round(typography.BODY_SIZE * typography.ui_scale())
    try:
        typography.set_ui_font_size(16)
        pin_menu = GlassSessionPopup(
            popup_owner,
            [
                {"title": "置顶", "icon_name": "pin", "callback": lambda: None},
                {"title": "重命名", "icon_name": "rename", "callback": lambda: None},
                {"title": "导出", "icon_name": "export", "callback": lambda: None},
                (None, None),
                {"title": "删除", "icon_name": "trash", "callback": lambda: None, "danger": True},
            ],
            width=None,
            compact=True,
        )
        unpin_menu = GlassSessionPopup(
            popup_owner,
            [
                {"title": "取消置顶", "icon_name": "unpin", "callback": lambda: None},
                {"title": "重命名", "icon_name": "rename", "callback": lambda: None},
                {"title": "导出", "icon_name": "export", "callback": lambda: None},
                (None, None),
                {"title": "删除", "icon_name": "trash", "callback": lambda: None, "danger": True},
            ],
            width=None,
            compact=True,
        )
        try:
            assert pin_menu.corner_radius == 12
            assert pin_menu.width() == unpin_menu.width()
            card_w = pin_menu.width() - 2 * POPUP_MARGIN
            card_h = pin_menu.height() - 2 * POPUP_MARGIN
            assert card_w == typography.ui_px(116)
            assert card_h < typography.ui_px(130)
            assert all(row.height() == typography.ui_px(GlassSessionPopup.COMPACT_ROW_HEIGHT) for row in pin_menu.rows)
            assert all(row.font().pixelSize() == typography.ui_px(13) for row in pin_menu.rows)
        finally:
            pin_menu.close()
            unpin_menu.close()
    finally:
        typography.set_ui_font_size(previous_size)


def test_workspace_popup_uses_pill_scrollbar_unaffected_by_window_qss(qapp, popup_owner):
    """WorkspacePopup 使用自绘圆角胶囊滚动条，不受主窗 STYLE margin 级联挤压。"""
    from types import SimpleNamespace
    from codepulse.desktop.shell.desktop_aether import WorkspacePopup
    from codepulse.desktop.theme.desktop_scrollbars import PillScrollBar
    from codepulse.glass.surface import STYLE

    theme.style_window(popup_owner, STYLE)
    entries = [(f"k{i}", f"space_{i}") for i in range(12)]
    popup = WorkspacePopup(popup_owner, entries, "k0", lambda _k: None, lambda: None)
    popup.picker = SimpleNamespace(popup=None, _set_popup_open=lambda _v: None, update=lambda: None)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        popup.show()
        qapp.processEvents()
        bar = popup.scroll.verticalScrollBar()
        assert isinstance(bar, PillScrollBar)
        assert bar.isVisible()
        rect = bar.handle_rect()
        assert rect.width() == PillScrollBar.HANDLE_WIDTH
        assert rect.height() >= rect.width()
        bar._set_hover(rect.center().toPoint())
        assert bar._hover_control == QStyle.SubControl.SC_ScrollBarSlider
        pixmap = bar.grab()
        assert not pixmap.isNull()
    finally:
        popup.close()


def test_popup_forwards_wheel_outside_card_and_keeps_inside_wheel(qapp, popup_owner):
    """Qt::Popup 打开时，卡面外（含透明阴影环）的滚轮应转发给底下可滚动控件，卡面内不透传。"""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QHBoxLayout, QPlainTextEdit, QScrollArea, QVBoxLayout
    from codepulse.desktop.theme.desktop_popup import WhitePopup
    from codepulse.desktop.theme.desktop_scrollbars import ContainWheelMixin, RevealScrollArea

    class _ContainedEdit(ContainWheelMixin, QPlainTextEdit):
        pass

    popup_owner.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)
    popup_owner.resize(620, 320)
    row = QHBoxLayout(popup_owner)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(0)

    plain_scroll = QScrollArea(popup_owner)
    plain_scroll.setFixedSize(200, 180)
    plain_inner = QWidget()
    plain_inner.setFixedSize(180, 900)
    plain_scroll.setWidget(plain_inner)
    row.addWidget(plain_scroll)

    reveal_scroll = RevealScrollArea(popup_owner)
    reveal_scroll.setFixedSize(200, 180)
    reveal_inner = QWidget()
    reveal_inner.setFixedSize(180, 900)
    reveal_scroll.setWidget(reveal_inner)
    row.addWidget(reveal_scroll)

    outer_scroll = QScrollArea(popup_owner)
    outer_scroll.setFixedSize(220, 180)
    outer_inner = QWidget()
    outer_layout = QVBoxLayout(outer_inner)
    outer_layout.setContentsMargins(0, 0, 0, 0)
    nested_edit = _ContainedEdit(outer_inner)
    nested_edit.setFixedSize(180, 120)
    nested_edit.setPlainText("\n".join(f"line {i}" for i in range(40)))
    outer_layout.addWidget(nested_edit)
    spacer = QWidget(outer_inner)
    spacer.setFixedSize(180, 600)
    outer_layout.addWidget(spacer)
    outer_scroll.setWidget(outer_inner)
    row.addWidget(outer_scroll)

    popup_owner.move(100, 100)
    popup_owner.show()
    qapp.processEvents()

    popup = WhitePopup(popup_owner)
    popup.setFixedSize(140, 140)
    # Place popup near the top-left of plain_scroll so its transparent shadow ring
    # overlaps plain_scroll while its card occupies only the inset region.
    popup.move(plain_scroll.mapToGlobal(QPoint(0, 0)))
    popup.show()
    qapp.processEvents()
    try:
        assert QApplication.activePopupWidget() is popup

        def _send_wheel(global_pt: QPoint, *, dy: int = -120, px_y: int = 0) -> None:
            local = QPointF(popup.mapFromGlobal(global_pt))
            ev = QWheelEvent(
                local,
                QPointF(global_pt),
                QPoint(0, px_y),
                QPoint(0, dy),
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            QApplication.sendEvent(popup, ev)
            qapp.processEvents()

        # 1. Inside popup card -> must NOT scroll plain_scroll.
        card_center = popup.mapToGlobal(popup.rect().center())
        _send_wheel(card_center)
        assert plain_scroll.verticalScrollBar().value() == 0

        # 2. On popup's transparent shadow ring over plain_scroll -> MUST scroll plain_scroll.
        ring_pt = popup.mapToGlobal(QPoint(4, 4))
        _send_wheel(ring_pt)
        assert plain_scroll.verticalScrollBar().value() > 0

        # 3. Over RevealScrollArea (outside popup) -> MUST scroll via SmoothWheelScroll.
        reveal_pt = reveal_scroll.mapToGlobal(reveal_scroll.rect().center())
        _send_wheel(reveal_pt)
        assert reveal_scroll._wheel_scroll.target > 0

        # 4. Touchpad pixelDelta-only wheel over plain_scroll -> MUST scroll plain_scroll.
        before_px = plain_scroll.verticalScrollBar().value()
        plain_pt = plain_scroll.mapToGlobal(QPoint(160, 150))
        _send_wheel(plain_pt, dy=0, px_y=-40)
        assert plain_scroll.verticalScrollBar().value() == before_px + 40

        # 5. Nested ContainWheelMixin box at top boundary scrolling up -> MUST stay contained
        #    and NOT scroll outer_scroll.
        nested_pt = nested_edit.mapToGlobal(nested_edit.rect().center())
        nested_edit.verticalScrollBar().setValue(0)
        outer_scroll.verticalScrollBar().setValue(20)
        _send_wheel(nested_pt, dy=120)
        assert outer_scroll.verticalScrollBar().value() == 20

        # 6. Nested ContainWheelMixin box scrolling down -> MUST scroll nested_edit itself.
        _send_wheel(nested_pt, dy=-120)
        assert nested_edit.verticalScrollBar().value() > 0
        assert outer_scroll.verticalScrollBar().value() == 20
        assert popup.isVisible()
    finally:
        popup.close()
        qapp.processEvents()


def test_account_popup_allows_scrolling_underlying_context(qapp, tmp_path):
    """打开 AccountPopup 后，在主窗口聊天区域滚动滚轮仍可正常滑动上下文且弹层保持可用。"""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QHBoxLayout, QScrollArea
    from codepulse.account import AccountStore
    from codepulse.desktop.settings.desktop_login import AccountController
    from codepulse.desktop.shell.desktop_account import AccountChip, AccountPopup, open_account_menu

    class _Win(QWidget):
        def __init__(self, controller):
            super().__init__()
            self._controller = controller

        def account_controller(self):
            return self._controller

        def open_settings(self, *_args):
            pass

        def model_providers(self):
            return []

        def current_provider_name(self):
            return ""

    store = AccountStore(account_dir=tmp_path / "acct", auto_refresh=False)
    controller = AccountController(store)
    win = _Win(controller)
    win.resize(640, 420)
    layout = QHBoxLayout(win)
    chip = AccountChip(None)
    chip.setFixedSize(180, 40)
    layout.addWidget(chip, 0, Qt.AlignmentFlag.AlignBottom)
    chat_scroll = QScrollArea(win)
    chat_inner = QWidget()
    chat_inner.setFixedSize(380, 1200)
    chat_scroll.setWidget(chat_inner)
    layout.addWidget(chat_scroll, 1)
    win.move(100, 100)
    win.show()
    qapp.processEvents()

    popup = open_account_menu(chip, win)
    qapp.processEvents()
    try:
        assert isinstance(popup, AccountPopup)
        assert QApplication.activePopupWidget() is popup
        chat_center = chat_scroll.mapToGlobal(chat_scroll.rect().center())
        ev = QWheelEvent(
            QPointF(popup.mapFromGlobal(chat_center)),
            QPointF(chat_center),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(popup, ev)
        qapp.processEvents()
        assert chat_scroll.verticalScrollBar().value() > 0
        assert popup.isVisible()
    finally:
        popup.close()
        controller.close()
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()



