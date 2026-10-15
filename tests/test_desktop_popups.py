"""Detached menus remain readable white cards in either window theme."""
import pytest

from PySide6.QtCore import QEvent, QRect, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QComboBox, QWidget

from codepulse import desktop_theme as theme
from codepulse.desktop_chat import TextContextPopup
from codepulse.desktop_glass import GlassAddPopup, GlassChoicePopup, GlassSelector, GlassSessionPopup
from codepulse.desktop_popup import (
    CARD_GAP, CARD_MAX_TITLE_W, CARD_META_GAP, CARD_PAD_X, HoverCard, POPUP_INK,
    POPUP_MARGIN, style_combo_popup,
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


def card_pixel(popup):
    image = popup.grab().toImage()
    ratio = popup.devicePixelRatioF()
    return image.pixelColor(round(popup.width()*ratio/2), round((POPUP_MARGIN+3)*ratio))


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("kind", ["choice", "add", "session", "text"])
def test_popup_surface_and_text_stay_white_and_dark_after_theme_refresh(qapp, popup_owner, mode, kind):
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
        white = card_pixel(popup)
        assert min(white.red(), white.green(), white.blue()) >= 245
        assert white.alpha() == 255
        for row in popup.rows:
            color = row.palette().color(QPalette.ColorRole.ButtonText)
            assert max(color.red(), color.green(), color.blue()) < (140 if row.isEnabled() else 180)
    popup.close()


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


def test_settings_combo_popup_remains_white_across_theme_switches(qapp, popup_owner):
    combo = QComboBox(popup_owner)
    combo.addItems(["浅色", "深色"])
    style_combo_popup(combo)
    for mode in (theme.LIGHT, theme.DARK, theme.LIGHT):
        theme.set_theme(mode)
        theme.refresh_widgets(popup_owner)
        view = combo.view()
        assert view.palette().color(QPalette.ColorRole.Base).name() == "#ffffff"
        assert view.palette().color(QPalette.ColorRole.Text).name() == "#202124"
        assert "background: #ffffff" in view.styleSheet()
        assert "selection-background-color: #f0f2f5" in view.styleSheet()


# ── 悬停信息卡 ────────────────────────────────────────────────
#
# 会话行的悬停信息原本是原生提示：它按光标摆放、这一侧放不下就自己翻到另一侧，
# 结果落在行的右下方、把下面那条会话记录整条盖住；内容还铺的是完整项目路径，很长。
# 现在换成固定摆在行**右侧**的 `HoverCard`。这几条守的是"固定"和"不长"。


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_hover_card_surface_stays_white_and_ink_stays_dark(qapp, popup_owner, mode):
    """卡片是窗口的子控件（不是独立弹层），主题整批刷新会连它一起走一遍。

    `theme.refresh_widgets` 只重设**登记过模板**的控件；卡片自己是 `light=True`
    登记的恒白岛，标签走的是字面量样式表，两边都不该被深色档染指。
    """
    popup_owner.resize(640, 420)
    theme.set_theme(mode)
    card = HoverCard(popup_owner)
    card.show_for("重构提示气泡", "3 分钟前", "CodePulse", QRect(20, 40, 200, 30))
    qapp.processEvents()
    for current in (mode, theme.DARK if mode == theme.LIGHT else theme.LIGHT, mode):
        theme.set_theme(current)
        theme.refresh_widgets(popup_owner)
        qapp.processEvents()
        surface = card_pixel(card)
        assert min(surface.red(), surface.green(), surface.blue()) >= 245
        assert surface.alpha() == 255
        assert POPUP_INK in card.title.styleSheet()
        assert POPUP_INK in card.project.styleSheet()
    card.close()


def test_hover_card_sits_to_the_right_of_its_row_top_aligned(qapp, popup_owner):
    """位置只跟锚点有关：右边缘贴出去 `CARD_GAP`，上边跟锚点行齐平。"""
    popup_owner.resize(900, 500)
    card = HoverCard(popup_owner)
    row = QRect(30, 120, 180, 28)
    card.show_for("你好", "刚刚", "CodePulse", row)
    qapp.processEvents()
    assert card.x() == row.right() + 1 + CARD_GAP
    assert card.y() == row.top()
    # 整张卡都在锚点右侧，绝不压住这一行本身、也不遮住下一行
    assert card.geometry().left() > row.right()
    assert card.geometry().bottom() < popup_owner.height()
    card.close()


def test_hover_card_wraps_a_long_project_path_instead_of_stretching(qapp, popup_owner):
    """用户原话"不要这么长"：长标题折行，宽度封顶，而不是把卡片拉长。"""
    popup_owner.resize(1200, 600)
    card = HoverCard(popup_owner)
    row = QRect(30, 60, 180, 28)
    card.show_for("你好", "刚刚", "CodePulse", row)
    qapp.processEvents()
    narrow_width, narrow_height = card.width(), card.height()

    card.show_for("C:" + "\\very-long-folder-name" * 6, "刚刚", "CodePulse", row)
    qapp.processEvents()
    ceiling = (POPUP_MARGIN * 2 + CARD_PAD_X * 2 + CARD_MAX_TITLE_W
               + CARD_META_GAP + card.meta.sizeHint().width())
    assert card.width() == ceiling            # 标题被截到上限，宽度不再跟着内容涨
    assert card.width() < 520                 # 拿整条路径铺开要 400+，这里必须收住
    assert card.height() > narrow_height      # 多出来的字换行，而不是撑宽
    assert card.width() > narrow_width
    card.close()

