"""键盘快捷键速查表：分组列表 + 即时搜索。

帮助菜单和 Ctrl+/ 都落到这一个窗口。只登记桌面上真的接了线的组合——速查表
和实际行为对不上，比没有这张表更糟；新增快捷键时在 ``SECTIONS`` 里补一行即可。
"""
from __future__ import annotations

import re

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPalette
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import popup_card_border
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_ui import MONO_STACK, font_css
from codepulse.glass.dialog import GlassDialog

# (分组标题, ((动作, (组合键, …)), …))：一个动作可以有多套组合键，右侧按顺序排成胶囊。
SECTIONS = (
    ("聊天", (
        ("发送消息", ("Enter",)),
        ("插入换行", ("Shift+Enter",)),
        ("调取上一条输入", ("↑",)),
        ("调取下一条输入", ("↓",)),
        ("补全斜杠命令", ("Tab",)),
        ("附加剪贴板图片", ("Ctrl+V",)),
    )),
    ("导航", (
        ("打开键盘快捷键", ("Ctrl+/",)),
        ("打开设置", ("Ctrl+,",)),
        ("显示 / 收起项目栏", ("Ctrl+\\",)),
        ("显示 / 收起右侧栏", ("Ctrl+B",)),
        ("在右侧栏中查找", ("Ctrl+F",)),
        ("选择最近项目", ("Ctrl+Alt+Shift+O",)),
        ("退出查找 / 收起右侧栏", ("Esc",)),
    )),
    ("编辑", (
        ("撤销", ("Ctrl+Z",)),
        ("重做", ("Ctrl+Y",)),
        ("剪切", ("Ctrl+X",)),
        ("复制", ("Ctrl+C",)),
        ("粘贴", ("Ctrl+V",)),
        ("全选", ("Ctrl+A",)),
    )),
    ("内置浏览器", (
        ("聚焦地址栏", ("Ctrl+L",)),
        ("后退", ("Alt+←",)),
        ("前进", ("Alt+→",)),
        ("刷新页面", ("Ctrl+R",)),
    )),
)

# 搜索忽略大小写与组合键的分隔符：输入 "ctrl b" 也能命中 "Ctrl+B"。
_SEPARATORS = re.compile(r"[\s+＋]")

# 窗口内留出的透明边距，用来画卡片外的一圈柔和投影：卡片因此读起来是
# "浮在父窗口上的一层"，而不是一块平铺的白底。窗口裁剪圆角取两者之和，
# 让渐变带在四角完整落在可见区域内（见 ShortcutsDialog 的说明）。
SHADOW_MARGIN = 12
SHEET_RADIUS = 16


def _fold(text: str) -> str:
    return _SEPARATORS.sub("", text.casefold())


class ShortcutRow(QWidget):
    """一行：左侧动作名，右侧右对齐的键位胶囊。"""

    def __init__(self, title, keys, parent=None):
        super().__init__(parent)
        self.search_text = _fold(f"{title} {' '.join(keys)}")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.title = QLabel(title)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        theme.style_widget(self.title,
            "QLabel { background:transparent; border:none; color:@ink_soft;"
            f" font-size:{ui_px(13)}px; font-weight:400; }}")
        row.addWidget(self.title, 1)
        self.caps = []
        for key in keys:
            cap = QLabel(key)
            cap.setTextFormat(Qt.TextFormat.PlainText)
            cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            # 键帽是分层里最上面的一格：比列表纸面更醒目（浅色更深、暗色更亮），
            # 两种主题里都读得成"压在最上面的一块"。
            theme.style_widget(cap,
                "QLabel { background:@selected; border:1px solid @border; border-radius:6px;"
                " color:@ink_soft; padding:2px 7px;"
                f" font-size:{ui_px(11)}px; font-weight:400; font-family:{font_css(MONO_STACK)}; }}")
            row.addWidget(cap, 0, Qt.AlignmentFlag.AlignVCenter)
            self.caps.append(cap)
        self.setFixedHeight(ui_px(38))


class ShortcutSection(QWidget):
    """一个分组：标题 + 若干行；过滤后整组没有命中就整块收起。"""

    def __init__(self, title, rows, parent=None):
        super().__init__(parent)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        self.heading = QLabel(title)
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        # 标题的上留白挂在标题自己的内容边距上：整组隐藏时留白随之消失，
        # 不会在过滤结果里留下一段空档。
        self.heading.setContentsMargins(0, ui_px(14), 0, ui_px(4))
        theme.style_widget(self.heading,
            "QLabel { background:transparent; border:none; color:@ink;"
            f" font-size:{ui_px(14)}px; font-weight:700; }}")
        column.addWidget(self.heading)
        self.rows = [ShortcutRow(name, keys, self) for name, keys in rows]
        for row in self.rows:
            column.addWidget(row)

    def apply_filter(self, query: str) -> int:
        hits = 0
        for row in self.rows:
            matched = not query or query in row.search_text
            row.setVisible(matched)
            hits += matched
        self.setVisible(bool(hits))
        return hits


class ShortcutsDialog(GlassDialog):
    """键盘快捷键速查表窗口。"""

    CARD_WIDTH = 590
    CARD_HEIGHT = 500

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("键盘快捷键")
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        # 阴影边距与卡片圆角都跟着界面字号缩放；窗口裁剪圆角取两者之和，
        # 渐变带和卡片角的圆心因此重合，四角既不会露直角也不会切掉阴影。
        self.shadow = ui_px(SHADOW_MARGIN)
        self.sheet_radius = ui_px(SHEET_RADIUS)
        self.corner_radius = self.shadow + self.sheet_radius
        inset = self.shadow
        column = QVBoxLayout(self)
        column.setContentsMargins(inset + ui_px(22), inset + ui_px(16),
                                  inset + ui_px(22), inset + ui_px(16))
        column.setSpacing(ui_px(12))
        column.addLayout(self._build_header())
        column.addWidget(self._build_search())
        column.addWidget(self._build_list(), 1)
        self.resize(ui_px(self.CARD_WIDTH) + 2 * inset, ui_px(self.CARD_HEIGHT) + 2 * inset)
        self.setMinimumSize(ui_px(430) + 2 * inset, ui_px(300) + 2 * inset)
        self.apply_filter("")

    def _build_header(self):
        header = QHBoxLayout()
        header.setSpacing(8)
        title = QLabel("键盘快捷键")
        title.setTextFormat(Qt.TextFormat.PlainText)
        theme.style_widget(title,
            "QLabel { background:transparent; border:none; color:@ink;"
            f" font-size:{ui_px(17)}px; font-weight:700; }}")
        header.addWidget(title)
        header.addStretch(1)
        self.close_button = QPushButton("×")
        self.close_button.setAccessibleName("关闭")
        self.close_button.setFixedSize(ui_px(24), ui_px(24))
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        theme.style_widget(self.close_button,
            "QPushButton { background:transparent; border:none; border-radius:6px;"
            f" color:@ink; font-size:{ui_px(19)}px; padding:0; }}"
            "QPushButton:hover { background:@hover; }")
        self.close_button.clicked.connect(self.reject)
        header.addWidget(self.close_button)
        return header

    def _build_search(self):
        from codepulse.desktop.shell.desktop_aether import glyph
        self.search = QLineEdit()
        self.search.setObjectName("shortcutSearch")
        self.search.setPlaceholderText("搜索快捷键")
        self.search.setAccessibleName("搜索快捷键")
        self.search.addAction(glyph("search", theme.token("faint"), self.devicePixelRatioF(), 15),
                              QLineEdit.ActionPosition.LeadingPosition)
        set_ui_height(self.search, 34)
        theme.style_widget(self.search,
            "QLineEdit { background:@field; border:1px solid transparent; border-radius:17px;"
            " color:@ink; padding:0 11px;"
            f" font-size:{ui_px(13)}px; font-weight:400; }}"
            "QLineEdit:focus { background:@sheet_alt; border-color:@border_strong; }")
        # QSS 的 color 会顺带写进占位符，样式表落定后再单独压回弱一档的灰。
        palette = self.search.palette()
        palette.setColor(QPalette.ColorRole.PlaceholderText, theme.token_color("faint"))
        self.search.setPalette(palette)
        self.search.textChanged.connect(self.apply_filter)
        return self.search

    def _build_list(self):
        # 列表整块坐在比窗口低一档的纸面上：窗口（sheet）→ 列表分区（field）
        # → 键帽（selected），三层靠明度差分开，不需要再加分割线。
        self.sheet = QFrame()
        self.sheet.setObjectName("shortcutSheet")
        theme.style_widget(self.sheet,
            "QFrame#shortcutSheet { background:@field; border:1px solid @border; border-radius:12px; }")
        shell = QVBoxLayout(self.sheet)
        shell.setContentsMargins(ui_px(12), ui_px(6), ui_px(6), ui_px(8))
        shell.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("shortcutScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 列表必须能被键盘滚动：打开时焦点在搜索框里，Tab 一下就该落到列表上，
        # 然后 PageUp / PageDown / Home / End 走 QAbstractScrollArea 的原生按键。
        self.scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        theme.style_widget(self.scroll,
            "QScrollArea { background:transparent; border:none; }"
            "QWidget#shortcutContent { background:transparent; }")
        self.scroll.viewport().setAutoFillBackground(False)
        self.content = QWidget()
        self.content.setObjectName("shortcutContent")
        rows = QVBoxLayout(self.content)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(0)
        self.sections = []
        for title, entries in SECTIONS:
            section = ShortcutSection(title, entries, self.content)
            self.sections.append(section)
            rows.addWidget(section)
        self.empty = QLabel("没有匹配的快捷键")
        self.empty.setTextFormat(Qt.TextFormat.PlainText)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setContentsMargins(0, ui_px(32), 0, ui_px(32))
        theme.style_widget(self.empty,
            "QLabel { background:transparent; border:none; color:@muted;"
            f" font-size:{ui_px(13)}px; font-weight:400; }}")
        self.empty.hide()
        rows.addWidget(self.empty)
        rows.addStretch(1)
        self.scroll.setWidget(self.content)
        shell.addWidget(self.scroll)
        return self.sheet

    def paintEvent(self, event):
        # 自绘"卡片 + 投影"：窗口最外圈保持透明，靠近卡片的几圈极低透明度
        # 黑色叠成柔和投影，卡片本体不透明（壁纸不会把正文搅灰）。参数和
        # desktop_popup 的弹层一致，两种浮层看起来是同一套层次。
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            inset = self.shadow
            surface = QRectF(self.rect()).adjusted(inset, inset, -inset, -inset)
            for spread in range(inset - 1, 0, -1):
                shadow = surface.adjusted(-spread, -spread + 2, spread, spread + 2)
                painter.setPen(Qt.PenStyle.NoPen)
                alpha = (inset - spread) * 2 + 4
                painter.setBrush(QColor(0, 0, 0, round(alpha * 1.6) if theme.is_dark() else alpha))
                painter.drawRoundedRect(shadow, self.sheet_radius + spread, self.sheet_radius + spread)
            theme.paint_surface(painter, surface, self.sheet_radius,
                                fill=theme.token_color("sheet"),
                                border=popup_card_border())

    def apply_filter(self, text: str) -> None:
        query = _fold(text)
        hits = sum(section.apply_filter(query) for section in self.sections)
        self.empty.setVisible(hits == 0)
        self.scroll.verticalScrollBar().setValue(0)

    def wheelEvent(self, event) -> None:
        """窗口内任何位置的滚轮都滚动列表。

        列表自己只收到"落在视口上"的滚轮；指针停在搜索框（打开时正好在它上面）、
        卡片留白或行尾空白时，事件落在一个无可滚动内容的控件上，冒泡到这里就没了
        ——表现就是"速查表滚不动，得把鼠标挪到行上才行"。这里兜住兜底的一层：
        只要列表还有可滚区间，就按滚轮的格数推进。
        """
        bar = self.scroll.verticalScrollBar()
        delta = event.angleDelta().y()
        if delta and bar.maximum() > 0:
            step = max(1, bar.singleStep()) * 3
            bar.setValue(bar.value() - round(delta / 120 * step))
            event.accept()
            return
        super().wheelEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def keyPressEvent(self, event):
        # 窗口里的 Ctrl+F 回到搜索框，和外面"查找"的直觉一致。
        if event.matches(QKeySequence.StandardKey.Find):
            self.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
            self.search.selectAll()
            event.accept()
            return
        super().keyPressEvent(event)
