"""单行文本的「视觉居中」：字形墨迹要落在容器中线上，而不是字体行盒的中线。

Qt 的 ``AlignVCenter`` 居的是 ascent+descent 的行盒；CJK 字身比行盒矮一截
（下伸部是空的），于是文字整体偏下——上面留白多、下面留白少，行越高越明显。
侧栏会话行、胶囊按钮、卡片标题都是这个毛病（用户截图报过「字体上下空白
不一样」）。这里守住两件事：换算公式对，以及真实画出来的行确实对称。
"""
from __future__ import annotations

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication, QListWidget, QListWidgetItem, QStyle, QStyleOptionViewItem

TITLE = "你能操作我的电脑吗"


@pytest.fixture
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


def test_visual_centre_shift_lands_the_ink_box_on_the_centre(qapp):
    """修正量必须把真实渲染出来的字形墨迹中心挪到容器中线上（误差 ≤ 1px）。"""
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_ui import ui_font

    for size in (12, 13, 14, 15, 20, 34):
        for weight in (400, 500, 700):
            font = ui_font(size, weight)
            dpr = 2.0
            height = max(48.0, size * 2.5)
            width = max(180.0, size * (len(TITLE) + 2))
            image = QImage(round(width * dpr), round(height * dpr),
                           QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(dpr)
            image.fill(Qt.GlobalColor.transparent)
            with QPainter(image) as painter:
                painter.setPen(QColor(255, 255, 255))
                typography.draw_text_centred(
                    painter, QRectF(0, 0, width, height), TITLE,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, font=font)
            rows = [y for y in range(image.height())
                    if any(image.pixelColor(x, y).alpha() > 48 for x in range(image.width()))]
            assert rows, (size, weight)
            ink_centre = (rows[0] + rows[-1] + 1) / 2.0 / dpr
            assert ink_centre == pytest.approx(height / 2.0, abs=1.0), (size, weight)


def test_shift_only_depends_on_the_font_never_on_the_text(qapp):
    """同一字体下，纯汉字和带下伸部的拉丁文本位移必须一致且具备稳定缓存。

    跟着文本内容算（用 tightBoundingRect）会让「g/p/y」比「你好」多上移一
    两像素，同一个列表里的行就高低不齐了。
    """
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_ui import ui_font

    font = ui_font(14, 500)
    first = typography.visual_centre_shift(font)
    second = typography.visual_centre_shift(font)
    assert first == second
    assert first > 0.0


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


def test_cancel_edit_button_centres_ink_symmetrically(qapp, monkeypatch):
    """编辑提示条「取消」按钮的悬停底色内上下留白必须视觉对称。"""
    from PySide6.QtGui import QColor
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.glass.controls import LiquidButton

    before = theme.current()
    theme.set_theme("light")
    btn = LiquidButton("取消")
    btn.setObjectName("cancelEdit")
    btn.setFixedSize(46, 24)
    theme.style_widget(
        btn,
        "QPushButton#cancelEdit { background: transparent; border: none; font-size: 12px; padding: 0 11px; }",
    )
    monkeypatch.setattr(btn, "underMouse", lambda: True)
    dpr = 2.0
    image = QImage(round(btn.width() * dpr), round(btn.height() * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(QColor("#ffffff"))
    try:
        btn.render(image)
    finally:
        btn.close()
        theme.set_theme(before)

    ink_rows = [
        y for y in range(image.height())
        if any(image.pixelColor(x, y).red() < 200 for x in range(image.width()))
    ]
    assert ink_rows
    top_pad = ink_rows[0]
    bot_pad = image.height() - 1 - ink_rows[-1]
    assert abs(top_pad - bot_pad) <= 1, (top_pad, bot_pad)


def test_latin_descenders_share_baseline_and_centre_cap_body(qapp):
    """含下伸部（g/j/p/q/y）的拉丁文本不能被整体抬高，且与无下伸部文本共基线。"""
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_ui import ui_font

    font = ui_font(12.5, 500, tracking=0)
    assert typography._shift_for_text(font, "DeepSeek-V4.1-Flash-1017") == typography._shift_for_text(
        font, "Claude-Sonnet-4"
    )
    assert typography._shift_for_text(font, "High") == typography._shift_for_text(font, "Max")

    # 实绘含下伸部的单行文本，量不含下伸部的首字母 `H` 墨迹上下留白应对称。
    dpr = 2.0
    width, height = 120.0, 28.0
    image = QImage(round(width * dpr), round(height * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        painter.setPen(QColor(255, 255, 255))
        typography.draw_text_centred(
            painter,
            QRectF(0, 0, width, height),
            "High",
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            font=font,
        )
    # 扫描首个字形 `H` 的列区间（避开 `g` 的下伸部）
    h_cols = []
    for x in range(image.width()):
        if any(image.pixelColor(x, y).alpha() > 48 for y in range(image.height())):
            h_cols.append(x)
        elif h_cols:
            break
    assert h_cols
    cap_rows = [
        y for y in range(image.height())
        if any(image.pixelColor(x, y).alpha() > 48 for x in h_cols)
    ]
    assert cap_rows
    top_pad = cap_rows[0]
    bot_pad = image.height() - 1 - cap_rows[-1]
    assert abs(top_pad - bot_pad) <= 1, (top_pad, bot_pad)
