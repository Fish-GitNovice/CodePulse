"""Opaque white popup surfaces, independent of the wallpaper and window theme."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPalette, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from . import desktop_theme as theme
from .desktop_tooltip import anchored_position
from .desktop_typography import FONT_STACK_CSS, text_font


POPUP_MARGIN = 8
POPUP_INK = "#202124"
POPUP_MUTED = "#70757d"
POPUP_HOVER = "#f0f2f5"
POPUP_RULE = "#e4e9f1"
POPUP_STYLE = f"""
QWidget {{ background: transparent; color: {POPUP_INK}; font-family: {FONT_STACK_CSS}; font-size: 14px; }}
QLabel {{ border: none; }}
QPushButton {{ background: transparent; color: {POPUP_INK}; border: none; border-radius: 8px; padding: 0; }}
QPushButton:hover, QPushButton:focus {{ background: {POPUP_HOVER}; }}
QPushButton:pressed {{ background: #e4e8ee; }}
QPushButton:disabled {{ color: #a0a4aa; }}
QScrollArea, QAbstractItemView {{ background: transparent; border: none; outline: none; }}
QScrollBar:vertical {{ background: transparent; width: 8px; }}
QScrollBar::handle:vertical {{ background: #c5cad1; border-radius: 3px; min-height: 25px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
"""
MENU_ROW_STYLE = f"""
QPushButton {{ background: transparent; border: none; border-radius: 8px;
 text-align: left; padding: 0 15px; color: {POPUP_INK}; }}
QPushButton:hover, QPushButton:focus {{ background: {POPUP_HOVER}; }}
QPushButton:pressed {{ background: #e4e8ee; }}
QPushButton:disabled {{ color: #a0a4aa; }}
"""
COMBO_VIEW_STYLE = f"""
QAbstractItemView {{ background: #ffffff; color: {POPUP_INK}; border: 1px solid {POPUP_RULE};
 border-radius: 9px; padding: 5px; selection-background-color: {POPUP_HOVER};
 selection-color: {POPUP_INK}; outline: none; }}
QAbstractItemView::item {{ min-height: 30px; border: none; padding: 3px 10px; }}
QAbstractItemView::item:selected {{ background: {POPUP_HOVER}; color: {POPUP_INK}; }}
"""


def _bold(size: int) -> QFont:
    font = text_font(size)
    font.setWeight(QFont.Weight.DemiBold)
    return font


def white_palette(widget):
    palette = widget.palette()
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
        for role in (QPalette.ColorRole.Window, QPalette.ColorRole.Base, QPalette.ColorRole.Button):
            palette.setColor(group, role, QColor("#ffffff"))
        for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
            palette.setColor(group, role, QColor(POPUP_MUTED if group == QPalette.ColorGroup.Disabled else POPUP_INK))
        palette.setColor(group, QPalette.ColorRole.Highlight, QColor(POPUP_HOVER))
        palette.setColor(group, QPalette.ColorRole.HighlightedText, QColor(POPUP_INK))
    widget.setPalette(palette)


class WhitePopup(QWidget):
    """A white rounded card with a soft shadow drawn inside its own bounds."""
    def __init__(self, owner, flags=Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint):
        super().__init__(owner, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setFont(text_font(14))
        white_palette(self)
        theme.style_widget(self, POPUP_STYLE, light=True)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            # The outer pixels stay transparent. Each band only contributes to
            # the shadow; the solid card prevents wallpaper from muddying text.
            for spread in range(POPUP_MARGIN-1, 0, -1):
                shadow = surface.adjusted(-spread, -spread+2, spread, spread+2)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(28, 35, 46, 2 + (POPUP_MARGIN-spread)//2))
                painter.drawRoundedRect(shadow, 12+spread, 12+spread)
            painter.setPen(QPen(QColor("#eceef2"), .8))
            painter.setBrush(QColor("#ffffff"))
            painter.drawRoundedRect(surface.adjusted(.4, .4, -.4, -.4), 12, 12)


def style_combo_popup(combo):
    """Keep the settings combo's detached list white across theme refreshes."""
    view = combo.view()
    white_palette(view)
    white_palette(view.viewport())
    theme.style_widget(view, COMBO_VIEW_STYLE, light=True)
    container = view.parentWidget()
    if container is not None:
        white_palette(container)
        theme.style_widget(container, "QFrame { background: #ffffff; border: none; border-radius: 9px; }", light=True)


# ── 悬停信息卡 ────────────────────────────────────────────────
#
# 白色信息卡，固定在锚点旁边。和 `WhitePopup` 的关键区别：
#
# * 它是**子控件**，画在窗口自己的 backing store 里，不是独立顶层窗口——没有焦点 /
#   激活 / 层级问题，也不会被 Windows 的 popup 语义当成菜单抢走点击；
# * `WA_TransparentForMouseEvents`：鼠标穿透。悬停卡绝不能把悬停从底下的列表抢走，
#   否则鼠标一进卡片就触发 leave、卡片自己闪掉；
# * 尺寸是**算出来的**（宽度有上限、标题最多两行），不是让内容撑开——用户明确要求
#   "不要这么长"：把整条项目路径铺开会把卡片撑到四百多像素。

CARD_MAX_TITLE_W = 300
CARD_PAD_X = 14
CARD_PAD_Y = 12
CARD_META_GAP = 10
CARD_ROW_GAP = 8
CARD_TITLE_MIN_W = 96
# 卡片与锚点（会话行）之间的缝。跟原生提示的 `TIP_GAP` 同源：两处都是"贴着锚点
# 留一口气"，数值一致才不会看起来是两套东西。
CARD_GAP = 10

HOVER_CARD_STYLE = f"""
QWidget {{ background: transparent; color: {POPUP_INK}; font-family: {FONT_STACK_CSS}; font-size: 14px; }}
QLabel {{ border: none; background: transparent; }}
"""

_GLYPH_CACHE = {}


def glyph_pixmap(name: str, colour: str, size: int = 14, dpr: float = 1.0) -> QPixmap:
    """把 assets 下的字形按指定颜色渲染成位图。

    和 `desktop_glass.permission_icon()` 是同一套做法（SVG 里 `currentColor` 占位），
    但没有复用它——`desktop_glass` 反过来 import 本模块，顶层互相 import 会成环。
    """
    ratio = max(1.0, float(dpr))
    key = (name, colour, size, ratio)
    cached = _GLYPH_CACHE.get(key)
    if cached is not None:
        return cached
    source = Path(__file__).parent / "assets" / f"{name}.svg"
    svg = source.read_text(encoding="utf-8").replace("currentColor", colour)
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(0, 0, size, size))
    _GLYPH_CACHE[key] = pixmap
    return pixmap


class HoverCard(QWidget):
    """一张固定在锚点旁边的白色信息卡；位置由锚点几何算出，不跟光标。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setVisible(False)
        theme.style_widget(self, HOVER_CARD_STYLE, light=True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN + CARD_PAD_X, POPUP_MARGIN + CARD_PAD_Y,
                                  POPUP_MARGIN + CARD_PAD_X, POPUP_MARGIN + CARD_PAD_Y)
        layout.setSpacing(CARD_ROW_GAP)

        head = QHBoxLayout()
        head.setSpacing(CARD_META_GAP)
        self.title = QLabel("")
        self.title.setWordWrap(True)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setFont(_bold(14))
        self.title.setStyleSheet(f"color: {POPUP_INK};")
        head.addWidget(self.title)
        head.addStretch(1)
        self.meta = QWidget()
        meta = QHBoxLayout(self.meta)
        meta.setContentsMargins(0, 2, 0, 0)
        meta.setSpacing(5)
        self.device = QLabel()
        meta.addWidget(self.device)
        self.time = QLabel("")
        self.time.setFont(text_font(12))
        self.time.setStyleSheet(f"color: {POPUP_MUTED};")
        meta.addWidget(self.time)
        head.addWidget(self.meta, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(head)

        row = QHBoxLayout()
        row.setSpacing(7)
        self.folder = QLabel()
        row.addWidget(self.folder)
        self.project = QLabel("")
        self.project.setTextFormat(Qt.TextFormat.PlainText)
        self.project.setFont(text_font(13))
        self.project.setStyleSheet(f"color: {POPUP_INK};")
        row.addWidget(self.project)
        row.addStretch(1)
        layout.addLayout(row)

    def show_for(self, title: str, meta: str, project: str, anchor: QRect) -> None:
        """填内容、按锚点摆好再显示。`anchor` 是锚点在**父控件坐标**里的矩形。"""
        dpr = self.devicePixelRatioF()
        self.title.setText(title)
        self.time.setText(meta)
        self.project.setText(project)
        self.device.setPixmap(glyph_pixmap("card-monitor", POPUP_MUTED, 14, dpr))
        self.folder.setPixmap(glyph_pixmap("card-folder", POPUP_MUTED, 15, dpr))
        self._fit(title)
        self._place(anchor)
        self.raise_()
        self.show()

    def _fit(self, title: str) -> None:
        """尺寸**算出来**，不靠布局的 sizeHint。

        两条都不能省：

        * 宽度要封顶——用户明确要求"不要这么长"：把整条项目路径铺开会把卡片撑到
          四百多像素。长标题折行，而不是把卡片拉长；
        * 不能依赖 `adjustSize()`——卡片第一次显示前布局还没激活，`sizeHint()` 拿到
          的是激活前的旧值，卡片会定格在一个过窄的框里（实测 197 的意图、80 的实际）。
          所以这里把四项宽度直接加起来 `setFixedSize()`，跟布局什么时候激活无关。
        """
        natural = QFontMetrics(self.title.font()).horizontalAdvance(title)
        title_width = max(CARD_TITLE_MIN_W, min(natural, CARD_MAX_TITLE_W))
        self.title.setFixedWidth(title_width)
        title_height = self.title.heightForWidth(title_width)
        if title_height <= 0:
            title_height = self.title.sizeHint().height()
        self.title.setFixedHeight(title_height)

        meta_width = self.meta.sizeHint().width()
        row_height = max(self.folder.sizeHint().height(),
                         self.project.sizeHint().height(),
                         self.project.fontMetrics().height())
        self.setFixedSize(POPUP_MARGIN * 2 + CARD_PAD_X * 2 + title_width + CARD_META_GAP + meta_width,
                          POPUP_MARGIN * 2 + CARD_PAD_Y * 2 + title_height + CARD_ROW_GAP + row_height)

    def _place(self, anchor: QRect) -> None:
        # 顶对齐锚点行：卡片和它标注的那一行从同一条上边线开始，视线不用来回找。
        position = anchored_position(self.size(), anchor, "right", gap=CARD_GAP,
                                     bounds=self.parentWidget().rect(), align="start")
        self.move(position)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            for spread in range(POPUP_MARGIN - 1, 0, -1):
                shadow = surface.adjusted(-spread, -spread + 2, spread, spread + 2)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(28, 35, 46, 2 + (POPUP_MARGIN - spread) // 2))
                painter.drawRoundedRect(shadow, 12 + spread, 12 + spread)
            painter.setPen(QPen(QColor("#eceef2"), .8))
            painter.setBrush(QColor("#ffffff"))
            painter.drawRoundedRect(surface.adjusted(.4, .4, -.4, -.4), 12, 12)


