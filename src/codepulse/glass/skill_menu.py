"""Searchable skill list and submenu controls."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import QFrame, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_popup import popup_font, POPUP_MARGIN
from codepulse.desktop.theme.desktop_ui import elide
from .surface import label

from .control_panels import GlassPopup
from .add_menu import ADD_ROW_HEIGHT, ADD_ROW_INSET, ADD_ROW_RADIUS, _pointer_over


# ── 技能面板 ────────────────────────────────────────────────────
#
# 形态照参考稿（WorkBuddy「技能」子面板，2026-11-20 用户逐项比对后定稿）：
# 卡里**没有标题行**，第一眼就是一块圆角搜索胶囊；列表每项是「圆形彩色徽标 +
# 名称 + 一行灰说明」，说明只占一行、放不下就省略（不换行）；底部两条管理
# 动作。卡面里没有任何分隔线——分组靠留白和色阶，线一多就退回表格。
#
# 与「添加」卡刻意不共用行高：那是动作菜单（34 行），这是浏览器。但参考稿
# （WorkBuddy 2026-11-20 第三次比对）里子卡的行距**和父卡菜单行一样紧**——两行
# 文字塞进一行菜单行的高度，卡宽约父卡的 1.6 倍，整卡只比父卡高一点。照这个比例
# 定数：行高压到 38，宽压到 305，两张卡才读成同一层（"太大了"两轮反馈的终值）。

SKILL_CARD_WIDTH = 264
SKILL_CARD_MIN_WIDTH = 228
# 列表区最高 252。它只是**设计上限**——真正能长多高由 `fit_to_height`
# 按屏幕剩余高度决定。
SKILL_LIST_MAX_HEIGHT = 252
SKILL_ROW_GAP = 1
# 两行式行：3 上留白 + 15 标题 + 1 缝 + 说明行 + 3 下留白。
SKILL_ROW_HEIGHT = 35
# 底部动作行（只有一行字 + 一枚线性图标），与「添加」卡行高同档。
SKILL_ACTION_HEIGHT = 28
SKILL_BADGE_SIZE = 16
SKILL_TITLE_HEIGHT = 15
# 行内左右留白、徽标到文字的间距。量宽与绘制共用这一套数（见 `_text_width`）。
# 行内只留 2：徽标左缘要与搜索框左缘对齐——参考稿那两条竖线是齐的，多缩一格
# 就能看出"列表比搜索框往里挪了一截"。
SKILL_ROW_PAD_X = 2
SKILL_BADGE_GAP = 7
# 列表与底部动作之间：**不画线**，用一段比行距更宽的留白分段（参考稿如此）。
SKILL_ACTION_GAP = 6

# 列表宽度不再给滚动条留位：纵向条在子卡里改成常隐（滚轮仍可滚），行块左右
# 才会对称——参考稿那两侧是等宽的。
SUB_SEARCH_HEIGHT = 28
SUB_SEARCH_RADIUS = 7
SUB_SEARCH_ICON = 12
SUB_SEARCH_ICON_INSET = 8

# 徽标配色：饱和实心圆 + 压在上面的字。只求"相邻两项颜色不同、能一眼分开"，
# 不做语义映射（技能类别本来也不稳定）。
_SKILL_BADGE_TOKENS = ("accent", "positive", "warning", "danger")


def _skill_badge_colors(name: str) -> tuple[QColor, QColor]:
    """返回 (字色, 圆底色)：彩底圆徽标，浅底自动换近黑的字。"""
    seed = sum(ord(char) for char in name) if name else 0
    token = _SKILL_BADGE_TOKENS[seed % len(_SKILL_BADGE_TOKENS)]
    fill = theme.token_color(token)
    ink = QColor("#ffffff") if fill.lightness() < 200 else QColor("#1a1a1c")
    return ink, fill


def _paint_row_glyph(painter, rect: QRectF, kind: str):
    """子卡里的线性图标：`import`（托盘+上箭头）与 `settings`（同心圆环）。

    参考稿这两枚是细笔画图标，不是文字符号——`+`/`◎` 这类字在 15 号下重心
    会偏，两行摆在一起看得出来。
    """
    color = theme.token_color("muted")
    painter.save()
    painter.setBrush(Qt.BrushStyle.NoBrush)
    pen = QPen(color, max(1.0, rect.width() / 13.0))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    inner = rect.adjusted(rect.width() * 0.22, rect.width() * 0.22,
                          -rect.width() * 0.22, -rect.width() * 0.22)
    cx = inner.center().x()
    if kind == "import":
        # 向上箭头 + 托盘：箭头指向卡外（"从本地拿进来"），底下一横是托盘。
        top, bottom = inner.top(), inner.bottom()
        painter.drawLine(QPointF(cx, top), QPointF(cx, bottom - inner.height() * 0.22))
        painter.drawLine(QPointF(cx, top), QPointF(cx - inner.width() * 0.26, top + inner.height() * 0.26))
        painter.drawLine(QPointF(cx, top), QPointF(cx + inner.width() * 0.26, top + inner.height() * 0.26))
        painter.drawLine(QPointF(inner.left(), bottom), QPointF(inner.right(), bottom))
    elif kind == "add":
        # 细线加号：用于「添加连接器」等新建动作，与托盘图标统一笔画粗细。
        cy = inner.center().y()
        arm = min(inner.width(), inner.height()) * 0.38
        painter.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
        painter.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy + arm))
    else:
        # 同心圆环（设置）：外环 + 中心实点。
        painter.drawEllipse(inner)
        painter.setBrush(color)
        painter.setPen(Qt.PenStyle.NoPen)
        dot = inner.width() * 0.26
        painter.drawEllipse(QRectF(cx - dot / 2, inner.center().y() - dot / 2, dot, dot))
    painter.restore()


class PanelSearch(QLineEdit):
    """子卡顶部的搜索框：圆角填充胶囊 + 左侧一枚放大镜。

    QSS 画不出"图标压在输入框里"（border/padding 撑不出图标定位），所以底色
    与圆角自己画、文字靠 `setTextMargins` 从图标后面起排。底色取
    `composer_hover`——它比卡面 `sheet` 亮一档；通用 `hover` 是"变暗"，压在
    卡面上等于没画。
    """

    def __init__(self, placeholder, parent=None):
        super().__init__(parent)
        self.setPlaceholderText(placeholder)
        self.setClearButtonEnabled(True)
        self.setFixedHeight(ui_px(SUB_SEARCH_HEIGHT))
        icon = ui_px(SUB_SEARCH_ICON)
        self.setTextMargins(ui_px(SUB_SEARCH_ICON_INSET) * 2 + icon, 0, ui_px(6), 0)
        theme.style_widget(
            self,
            "QLineEdit { background:transparent; border:none; color:@ink;"
            " font-size:13px; }")

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("composer_hover"))
            radius = ui_px(SUB_SEARCH_RADIUS)
            painter.drawRoundedRect(QRectF(self.rect()), radius, radius)
            size = ui_px(SUB_SEARCH_ICON)
            x = ui_px(SUB_SEARCH_ICON_INSET)
            centre = QPointF(x + size * 0.42, self.height() / 2 - size * 0.06)
            ring = size * 0.36
            pen = QPen(theme.token_color("muted"), max(1.2, ui_px(1.5)))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(centre, ring, ring)
            # 手柄：从环的右下缘 45° 探出。
            offset = ring * 0.72
            painter.drawLine(QPointF(centre.x() + offset, centre.y() + offset),
                             QPointF(centre.x() + offset + ring * 0.62,
                                     centre.y() + offset + ring * 0.62))
        super().paintEvent(event)


def _owner_panel(widget):
    parent = widget.parentWidget()
    while parent is not None and not hasattr(parent, "keyboard_focus"):
        parent = parent.parentWidget()
    return parent


class SkillRow(QPushButton):
    """技能行：圆形徽标 + 名称 + 一行说明（放不下就省略，不换行）。

    说明只占一行是刻意的：一列技能扫读时，用户靠"名字 + 前半句"就能定位，
    换行会让每行高度各不相同、列表看起来参差不齐（参考稿就是这么排的）。
    完整描述留在 tooltip / 无障碍描述里。

    `detail` 为空时退化成动作行（底部「从本地添加技能」「管理技能」），此时
    `glyph` 是矢量图标名（``import`` / ``settings``），占徽标位。
    """

    def __init__(self, title, detail, callback, parent, *, content_width=0,
                 glyph=None, active=False, on_pick=None):
        super().__init__(parent)
        self.title, self.detail, self.active, self.glyph = title, detail, active, glyph
        self.title_font = popup_font(13, 500)
        self.detail_font = popup_font(11)
        self.setFont(self.title_font)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        # 宽度由面板给：QPushButton 的 sizeHint 跟着文本走，一条长描述能把卡片
        # 撑得比屏幕还宽。
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._content_width = content_width
        self._sync_tooltip()
        self.setFixedHeight(self.preferred_height())
        # `on_pick` 是"就地翻转"的路子（技能行）：面板不收起，用户能连着挑
        # 好几个。不给就走 `choose`——动作行（添加/管理）点完就该关。
        if on_pick is None:
            self.clicked.connect(lambda: parent.choose(callback))
        else:
            self.clicked.connect(lambda: on_pick(self, callback))

    def _text_width(self):
        """说明/标题的可用宽度：量宽和绘制必须用同一个数。

        以前量高按 26 的内缩、绘制按 14，差出 12 px：卡在边界上的那句话会被量
        成两行、画成一行，行里留下一条看不见的空白。现在说明是单行省略，宽度
        仍然只在这里算一次，绘制与 elide 都取它——两处一分开，省略号就会提前
        或滞后。
        """
        width = self.width()
        if width <= 200:      # 构造期还没进布局，宽度是默认值
            width = self._content_width
        return max(60.0, width - (ui_px(SKILL_ROW_PAD_X) + ui_px(SKILL_BADGE_SIZE)
                                  + ui_px(SKILL_BADGE_GAP)) - ui_px(SKILL_ROW_PAD_X))

    def preferred_height(self):
        # 固定行高：说明单行省略以后，行高与文本长度无关——这也是列表整齐的
        # 前提（`_whole_rows_height` 按固定高度累加，不会出现半行）。
        return ui_px(SKILL_ACTION_HEIGHT if not self.detail else SKILL_ROW_HEIGHT)

    def _sync_tooltip(self):
        if not self.detail:
            self.setToolTip("")
            return
        reserve = ui_px(22) if self.active else 0
        available = max(1.0, self._text_width() - reserve)
        clipped = QFontMetricsF(self.detail_font).horizontalAdvance(self.detail) > available
        self.setToolTip(self.detail if clipped else "")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_tooltip()

    def enterEvent(self, event):
        # enter/leave 只当重绘触发器：底色画不画由 `_pointer_over` 现算。子卡
        # 抓着指针时父卡收不到这些事件，也不需要——重绘只发生在状态真变的
        # 时候，光标几何那时自愈。
        self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not getattr(self, "_lit_drawn", False) and self.rect().contains(event.position().toPoint()):
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            block = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if _pointer_over(self) or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            panel = _owner_panel(self)
            if self.hasFocus() and getattr(panel, "keyboard_focus", False):
                painter.setPen(QPen(theme.token_color("focus"), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            badge = ui_px(SKILL_BADGE_SIZE)
            pad = ui_px(SKILL_ROW_PAD_X)
            # 有说明时徽标与**标题行**对齐（不是与整行居中）：下面那行说明是
            # 附属信息，徽标跟着它一起往下沉会让首行文字看起来"低了一截"。
            top = ui_px(4) if self.detail else 0
            title_h = ui_px(SKILL_TITLE_HEIGHT)
            badge_y = (top + (title_h - badge) / 2 if self.detail
                       else (self.height() - badge) / 2)
            if self.glyph:
                _paint_row_glyph(painter, QRectF(pad, badge_y, badge, badge), self.glyph)
            else:
                foreground, background = _skill_badge_colors(self.title)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(background)
                painter.drawEllipse(QRectF(pad, badge_y, badge, badge))
                painter.setFont(popup_font(11, 600))
                painter.setPen(foreground)
                initial = (self.title[:1] or "?").upper()
                typography.draw_text_centred(
                    painter, QRectF(pad, badge_y, badge, badge), initial,
                    Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            left = pad + badge + ui_px(SKILL_BADGE_GAP)
            # 已激活的行尾有一枚勾，标题要让出那一格；说明行同理。
            reserve = ui_px(22) if self.active else 0
            text_width = max(1.0, self._text_width() - reserve)
            painter.setFont(self.title_font)
            painter.setPen(theme.token_color("ink"))
            if self.detail:
                typography.draw_text_centred(
                    painter, QRectF(left, top, text_width, title_h),
                    elide(self.title, self.title_font, text_width))
                painter.setFont(self.detail_font)
                painter.setPen(theme.token_color("muted"))
                detail_rect = QRectF(left, top + title_h + ui_px(1), text_width,
                                     self.height() - top - title_h - ui_px(3))
                typography.draw_text_centred(
                    painter, detail_rect,
                    elide(self.detail, self.detail_font, detail_rect.width()))
            else:
                typography.draw_text_centred(
                    painter, QRectF(left, 0, text_width, self.height()),
                    elide(self.title, self.title_font, text_width))
            if self.active:
                x = self.width() - ui_px(16)
                y = (top + title_h / 2 if self.detail else self.height() / 2)
                painter.setPen(QPen(theme.token_color("accent"), 1.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawLine(QPointF(x - 4, y), QPointF(x - 1, y + 3))
                painter.drawLine(QPointF(x - 1, y + 3), QPointF(x + 5, y - 4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.click()
            event.accept()
            return
        panel = _owner_panel(self)
        if panel is not None:
            panel.keyPressEvent(event)
            return
        super().keyPressEvent(event)


def _list_chrome_height(panel):
    """卡片里**除列表滚动区以外**的固定开销（外沿留白、标题、搜索框、分隔线、底部动作）。

    列表高度要按"屏幕能给多少"倒推，就得先知道这些拿走多少。全部子控件都被
    `setFixedHeight` 钉过，所以布局最小尺寸是一本准账。
    """
    return panel.layout().minimumSize().height() - panel.scroll.height()


def _whole_rows_height(heights, gap, cap):
    """在 `cap` 里能**整行**放下的高度：宁可少露一行，也不留半截行。

    以前直接 `min(cap, 总和)`，列表底边经常把一行切成两半——用户看到的是一句话
    被卡片边缘削掉（2026-11-20 截图）。这里按行累加，最后一行放不下就停在上一行。
    """
    total = 0
    for index, height in enumerate(heights):
        step = height if index == 0 else height + gap
        if index and total + step > cap:
            break
        total += step
    return total


class SkillPanel(GlassPopup):
    """技能面板：搜索 + 可滚动列表 + 底部管理动作。

    `skills` 每项：``name`` / ``detail`` / ``active`` / ``callback``。
    与「添加」卡共用同一条收起通知路径（`on_close` 只发一次）。

    它是「技能」这一行的**下一层**：由调用方摆在那一行右侧（参考稿 2026-11-20），
    所以自己的高度不能由内容想长多长就长多长——`fit_to_height` 按屏幕给的高度
    反推列表能放几行，卡片整体永不越出屏幕。
    """

    corner_radius = 12
    on_close = None
    on_resize = None
    _close_notified = False
    keyboard_focus = False

    def __init__(self, owner, skills, width=None, *, heading="技能",
                 install=None, manage=None, on_close=None, max_list_height=None,
                 on_resize=None):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.on_close = on_close
        self.on_resize = on_resize
        self._close_notified = False
        self.keyboard_focus = False
        # 列表上限既受设计高度约束，也要给屏幕留位置。`_design_list_cap` 是设计
        # 上限（不随一次摆放而变），`_max_list_height` 是本次实际可用值。
        self._design_list_cap = min(ui_px(SKILL_LIST_MAX_HEIGHT),
                                    int(max_list_height) if max_list_height else 10**6)
        self._max_list_height = self._design_list_cap
        limit = ui_px(SKILL_CARD_WIDTH)
        requested = (limit if width is None
                     else max(ui_px(SKILL_CARD_MIN_WIDTH), min(int(width), limit)))
        self.setFixedWidth(requested)
        inset = POPUP_MARGIN + ADD_ROW_INSET
        # 纵向滚动条常隐（滚轮/键盘照样滚），行块才会左右对称。
        self._content_width = requested - 2 * inset
        layout = QVBoxLayout(self)
        layout.setContentsMargins(inset, POPUP_MARGIN + 6, inset, POPUP_MARGIN + 6)
        layout.setSpacing(ui_px(4))
        # 标题**不上屏**：参考稿的第一行就是搜索框。控件留着只是为了
        # `_sync_heading` 有个地方写「已激活 N」——它是无障碍与测试读的状态，
        # 屏幕上由行尾那枚勾回显。
        self.heading = label(heading, "muted")
        theme.style_widget(self.heading, "color:@muted; font-size:13px;")
        set_ui_height(self.heading, 20)
        self.heading.hide()
        layout.addWidget(self.heading)
        self._heading_base = heading

        self.search = PanelSearch("搜索技能", self)
        self.search.textChanged.connect(self.filter_rows)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)

        self.scroll = QScrollArea(self)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        content.setAutoFillBackground(False)
        rows_layout = QVBoxLayout(content)
        rows_layout.setContentsMargins(0, 0, 0, 0)
        rows_layout.setSpacing(ui_px(SKILL_ROW_GAP))
        self.rows = []
        for entry in skills:
            row = SkillRow(entry["name"], entry.get("detail", ""), entry["callback"], self,
                           content_width=self._content_width, active=entry.get("active", False),
                           on_pick=self._pick)
            self.rows.append(row)
            rows_layout.addWidget(row)
        rows_layout.addStretch(1)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll)

        self.actions = []
        if install is not None or manage is not None:
            # 分段用留白，不画线：卡里一有条线就退回"表格"，参考稿整张卡没有线。
            layout.addSpacing(ui_px(SKILL_ACTION_GAP))
            if install is not None:
                self.actions.append(self._action("从本地添加技能", "import", install))
            if manage is not None:
                self.actions.append(self._action("管理技能", "settings", manage))
            for row in self.actions:
                layout.addWidget(row)
        self._sync_heading()
        self._sync_list_height()

    def _action(self, title, glyph, callback):
        return SkillRow(title, "", callback, self, content_width=self._content_width, glyph=glyph)

    def filter_rows(self, text):
        needle = text.strip().casefold()
        for row in self.rows:
            # 名称与描述都参与匹配：只背得出"图像处理"这种描述词的用户，
            # 也应该能把 buddy-image-processing 筛出来。
            haystack = f"{row.title} {row.detail}".casefold()
            row.setVisible(not needle or needle in haystack)
        self._sync_list_height()

    def _sync_list_height(self):
        visible = [row for row in self.rows if not row.isHidden()]
        heights = [row.height() for row in visible]
        gap = round(ui_px(SKILL_ROW_GAP))
        natural = sum(heights) + gap * max(0, len(visible) - 1)
        floor = min(ui_px(SKILL_ROW_HEIGHT), natural) if visible else ui_px(28)
        cap = max(self._max_list_height, floor)
        if natural > cap:
            natural = max(_whole_rows_height(heights, gap, cap), floor)
        self.scroll.setFixedHeight(natural)
        self.layout().activate()
        # 卡片高度取**布局最小值**，不是 sizeHint：QScrollArea 的 sizeHint 与它被
        # 钉死的高度是两个数，按 sizeHint 定高会让卡片比内容矮一截，最后一行
        # （「管理技能」）被卡边裁掉——2026-11-20 用户截图。
        self.setFixedHeight(self.layout().minimumSize().height())
        self._notify_resized()

    def fit_to_height(self, budget):
        """把整张卡片的高压进 `budget`（屏幕可用高度）：列表自己滚，卡片不越界。"""
        cap = int(budget) - _list_chrome_height(self)
        self._max_list_height = max(ui_px(ADD_ROW_HEIGHT),
                                    min(self._design_list_cap, cap))
        self._sync_list_height()
        return self.height()

    def min_card_height(self):
        """再压也要放得下的部分：固定开销 + 两行列表（列表还能滚）。

        `fit_to_height` 只保证"放得进预算"——给 10 像素它也会老实压成一条。
        调用方拿这个当下界：行贴着屏幕底边时，宁可让卡片往上借一点空间，也不要
        压成只剩标题（两行是"还看得出这是个列表"的最小值）。
        """
        return (_list_chrome_height(self) + ui_px(SKILL_ROW_HEIGHT) * 2
                + ui_px(SKILL_ROW_GAP))

    def refresh_typography(self):
        """换字号档/主题后重算一次高度账。

        `WhitePopup.refresh_typography` 会把子控件钉回**建卡那一刻**记下的固定
        高度（`_popupTypographyHeight`）——列表的滚动区也在里面。不接这一棒，
        换一次主题，按屏幕预算收窄过的列表就弹回构造时的高度，卡片又长出屏幕。
        """
        changed = super().refresh_typography()
        # 构造期的 StyleChange 会挂一个延迟调用，那时滚动区可能还没建好。
        if changed and getattr(self, "scroll", None) is not None:
            self._sync_list_height()
        return changed

    def _notify_resized(self):
        notify = self.on_resize
        if notify is not None and self.isVisible():
            notify(self)

    def enabled_rows(self):
        return [row for row in [*self.rows, *self.actions]
                if not row.isHidden() and row.isEnabled()]

    def choose(self, callback):
        self.close()
        callback()

    def _pick(self, row, callback):
        """技能行：就地翻转，面板不收起。

        装技能很少只装一个——关掉面板再开一次是白白打断。勾选态本身就是
        回执，所以这里不再弹提示条：浮层上再叠一条反而挡住下一行。
        `callback` 返回真实状态（预算不够时激活会失败），面板以它为准。
        """
        wanted = not row.active
        typing = self.search.hasFocus()
        result = callback(wanted)
        row.active = wanted if result is None else bool(result)
        row._sync_tooltip()
        row.update()
        self._sync_heading()
        # 正在搜索框里筛技能的人，点一行只是想装它：焦点别被按钮抢走，
        # 不然接着敲的两个字就落进空气里了。键盘上下选行时搜索框本来没有
        # 焦点，这里自然也不会把焦点环从那一行挪开。
        if typing:
            self.search.setFocus(Qt.FocusReason.OtherFocusReason)

    def active_count(self):
        return sum(1 for row in self.rows if row.active)

    def _sync_heading(self):
        count = self.active_count()
        self.heading.setText(
            self._heading_base if not count else f"{self._heading_base} · 已激活 {count}")

    def notify_closed(self):
        if self._close_notified:
            return
        self._close_notified = True
        if self.on_close is not None:
            self.on_close()

    def closeEvent(self, event):
        self.notify_closed()
        super().closeEvent(event)

    def hideEvent(self, event):
        self.notify_closed()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        # 行高是按真实宽度量的；真实宽度要进了布局才拿得到，所以这里补一次
        # 复量，否则构造期按兜底宽度算出来的行高会多留或少留一两行。
        for row in self.rows:
            row.setFixedHeight(row.preferred_height())
        self._sync_list_height()
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in {Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Escape}:
                self.keyPressEvent(event)
                return True
            if key in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                # 回车进搜索结果里的第一条：多条不猜用户想要哪条是空想——
                # 列表里永远有"最上面那条"，和鼠标点第一行是同一个结果。
                rows = [row for row in self.rows if not row.isHidden()]
                if rows:
                    rows[0].click()
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
            return
        rows = self.enabled_rows()
        if not rows:
            super().keyPressEvent(event)
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            self.keyboard_focus = True
            current = next((index for index, row in enumerate(rows) if row.hasFocus()), -1)
            if key == Qt.Key.Key_Home:
                target = 0
            elif key == Qt.Key.Key_End:
                target = len(rows) - 1
            elif current < 0:
                target = 0 if key == Qt.Key.Key_Down else len(rows) - 1
            else:
                target = (current + (1 if key == Qt.Key.Key_Down else -1)) % len(rows)
            rows[target].setFocus()
            if rows[target] in self.rows:
                self.scroll.ensureWidgetVisible(rows[target])
            event.accept()
            return
        super().keyPressEvent(event)
