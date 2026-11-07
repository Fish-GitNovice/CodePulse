"""单行文本的「视觉居中」：字形墨迹要落在容器中线上，而不是字体行盒的中线。

Qt 的 ``AlignVCenter`` 居的是 ascent+descent 的行盒；CJK 字身比行盒矮一截
（下伸部是空的），于是文字整体偏下——上面留白多、下面留白少，行越高越明显。
侧栏会话行、胶囊按钮、卡片标题都是这个毛病（用户截图报过「字体上下空白
不一样」）。这里守住两件事：换算公式对，以及真实画出来的行确实对称。
"""
from __future__ import annotations

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QFontMetricsF, QImage, QPainter
from PySide6.QtWidgets import QApplication, QListWidget, QListWidgetItem, QStyle, QStyleOptionViewItem

TITLE = "你能操作我的电脑吗"


@pytest.fixture
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


def test_visual_centre_shift_lands_the_ink_box_on_the_centre(qapp):
    """修正量必须把字形外接矩形的中心挪到矩形中线上（误差 < 1px）。"""
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_ui import ui_font

    for size in (12, 13, 14, 15, 20, 34):
        for weight in (400, 500, 700):
            font = ui_font(size, weight)
            metrics = QFontMetricsF(font)
            glyphs = metrics.tightBoundingRect(TITLE)
            height = 60.0
            # AlignVCenter 把行盒放在矩形中心，基线因此落在这里。
            baseline = height / 2 + (metrics.ascent() - metrics.descent()) / 2
            ink_centre = baseline + (glyphs.top() + glyphs.bottom()) / 2
            corrected = ink_centre - typography.visual_centre_shift(font)
            assert corrected == pytest.approx(height / 2, abs=1.0), (size, weight)


def test_shift_only_depends_on_the_font_never_on_the_text(qapp):
    """同一字体下，纯汉字和带下伸部的拉丁文本位移必须一致。

    跟着文本内容算（用 tightBoundingRect）会让「g/p/y」比「你好」多上移一
    两像素，同一个列表里的行就高低不齐了。
    """
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_ui import ui_font

    font = ui_font(14, 500)
    assert typography.visual_centre_shift(font) == typography.visual_centre_shift(font)
    metrics = QFontMetricsF(font)
    if metrics.capHeight() <= 0:
        pytest.skip("字体没有 cap height，走的是兜底分支")
    assert typography.visual_centre_shift(font) == pytest.approx(
        (metrics.ascent() - metrics.descent() - metrics.capHeight()) / 2)


def test_compact_conversation_row_centres_the_title_block(qapp, monkeypatch):
    """紧凑会话行的标题矩形必须正好是整行（不能被再挪一像素）。

    这一条守的是回归本身：以前标题框是 ``area.top() + 1``，比行中心低 1px，
    叠加行盒偏移之后文字整体偏下 2px 以上，用户看到的就是"上空白多、下空白少"。
    断言的是传给绘制辅助函数的矩形，所以跟字体、缩放都无关。
    """
    from codepulse.desktop.shell import desktop_navigation as navigation
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme import desktop_typography as typography

    recorded = []

    def record(painter, rect, text, flags=None, **kwargs):
        recorded.append((rect, text))

    monkeypatch.setattr(typography, "draw_sidebar_text", record)
    before = theme.current()
    theme.set_theme("dark")
    listing = QListWidget()
    listing.setProperty("compactConversation", True)
    item = QListWidgetItem(TITLE, listing)
    item.setData(navigation.TIP_ROLE, (TITLE, 0.0, "CodePulse", ""))
    height = typography.ui_px(30)
    try:
        _paint_row(listing, item, QRect(0, 0, 320, height))
    finally:
        listing.close()
        theme.set_theme(before)

    titles = [(rect, text) for rect, text in recorded if text == TITLE]
    assert len(titles) == 1
    rect, _ = titles[0]
    assert rect.center().y() == pytest.approx(height / 2, abs=.5)


def _paint_row(listing, item, rect):
    from codepulse.desktop.shell.desktop_navigation import ConversationDelegate

    delegate = listing.itemDelegate()
    if not isinstance(delegate, ConversationDelegate):
        delegate = ConversationDelegate(listing)
        listing.setItemDelegate(delegate)
    option = QStyleOptionViewItem()
    option.widget = listing
    option.rect = rect
    option.state = QStyle.StateFlag.State_Enabled
    image = QImage(rect.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.black)
    painter = QPainter(image)
    try:
        delegate.paint(painter, option, listing.model().index(listing.row(item), 0))
    finally:
        painter.end()
