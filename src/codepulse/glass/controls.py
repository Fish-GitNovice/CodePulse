"""液态玻璃控件：面板、按钮、权限/模型弹窗与下拉选择器。"""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve, QPoint, QPointF, QPropertyAnimation, Property, QRect, QRectF,
    QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import QColor, QCursor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QPushButton, QScrollArea, QVBoxLayout, QWidget

from .. import desktop_theme as theme
from .. import desktop_typography as typography
from ..desktop_popup import MENU_ROW_STYLE, POPUP_MARGIN, POPUP_MUTED, POPUP_RULE, WhitePopup
from ..desktop_tooltip import TIP_SIDE_PROPERTY
from ..desktop_typography import text_font
from .surface import ASSETS_DIR, label, paint_lens, paint_panel_surface, permission_icon


class LiquidPanel(QFrame):
    def __init__(self, *, radius=25, strength=.8):
        super().__init__()
        self.radius, self.strength = radius, strength

    def paintEvent(self, event):
        with QPainter(self) as painter:
            name = self.objectName()
            if paint_panel_surface(self, painter, name):
                return
            if name == "composer":
                # composer 是**浅色岛**：卡面不跟主题翻档（用户要求输入框用白底），
                # 所以这里的颜色是字面量、不是 theme.color()——后者在深色档会把
                # 近白按"实体面"规则映射成深灰。卡上子控件的墨色靠
                # `theme.light_surface()` 翻回浅色档（选择器、圆环、附件芯片），
                # 样式表型的子控件靠 `SilverDesktopApp._style_composer_surface()`。
                # 深色档用**半透明白**：纯白压在深壁纸上太扎眼（用户："淡化点"），
                # 透一点壁纸出来就是磨砂感；浅色档保持原本的近实白，一个字面量不动。
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                outer = QRectF(self.rect()).adjusted(.8, .8, -.8, -.8)
                body = QLinearGradient(0, 0, 0, self.height())
                if theme.is_dark():
                    body.setColorAt(0, QColor(255, 255, 255, 208))
                    body.setColorAt(1, QColor(253, 253, 254, 196))
                else:
                    body.setColorAt(0, QColor(255, 255, 255, 252))
                    body.setColorAt(1, QColor(253, 253, 254, 247))
                painter.setBrush(body)
                painter.setPen(QPen(QColor(182, 188, 196, 190 if theme.is_dark() else 220), 1.25))
                radius = 18 if theme.is_dark() else self.radius
                painter.drawRoundedRect(outer, radius, radius)
                return
            # 附件芯片 / 文件夹芯片是画在白色卡上的玻璃，取色也得按浅色档来。
            lens = theme.light_surface() if self.property("lightIsland") else nullcontext()
            with lens:
                paint_lens(painter, self.rect(), self.radius, strength=self.strength, hover=self.underMouse())


class LiquidButton(QPushButton):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._clicked_hover = False
        self._hover_reset_timer = None
        self.pressed.connect(self._hold_clicked_hover)

    def _hold_clicked_hover(self):
        if self.objectName() != "addAttachment" or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            return
        self._clicked_hover = True
        if self._hover_reset_timer is None:
            self._hover_reset_timer = QTimer(self)
            self._hover_reset_timer.setInterval(50)
            self._hover_reset_timer.timeout.connect(self._check_clicked_hover)
        self._hover_reset_timer.start()
        self.update()

    def _check_clicked_hover(self):
        # Popup grabs can emit Leave while the pointer is still over its button.
        # Track the actual pointer only while this click state is active.
        if not self.isVisible() or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self._reset_clicked_hover()

    def _reset_clicked_hover(self):
        self._clicked_hover = False
        if self._hover_reset_timer is not None:
            self._hover_reset_timer.stop()
        self.update()

    def leaveEvent(self, event):
        if self._clicked_hover:
            self._check_clicked_hover()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._reset_clicked_hover()
        super().hideEvent(event)

    def paintEvent(self, event):
        """`lightIsland` 属性的按钮画在 composer 白卡上，墨色按浅色档取。"""
        if self.property("lightIsland"):
            with theme.light_surface():
                self._paint_button(event)
            return
        self._paint_button(event)

    def _paint_button(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            name = self.objectName()
            if name in {"windowButton", "closeButton"}:
                # Clip full-height segments to the shared outer capsule. There
                # are no inset mini-capsules or spaces between the hit areas.
                panel = self.parentWidget()
                outline = QPainterPath()
                area = QRectF(panel.rect()).translated(-self.x(), -self.y()).adjusted(1, 1, -1, -1)
                outline.addRoundedRect(area, panel.radius, panel.radius)
                painter.setClipPath(outline)
                active = self.underMouse() or self.hasFocus()
                if active:
                    painter.fillRect(self.rect(), theme.color(198, 80, 90, 145) if name == "closeButton" else theme.color(255, 255, 255, 48))
                if self.x() > 0:
                    painter.setPen(QPen(theme.color(125, 144, 162, 38), .65))
                    painter.drawLine(QPointF(.5, 5), QPointF(.5, self.height()-5))
                painter.setPen(QPen(theme.color("white" if name == "closeButton" and active else typography.INK), 1.05))
                x, y = self.width()/2, self.height()/2
                if name == "closeButton":
                    painter.drawLine(QPointF(x-4, y-4), QPointF(x+4, y+4))
                    painter.drawLine(QPointF(x+4, y-4), QPointF(x-4, y+4))
                elif self.property("windowAction") == "minimize":
                    painter.drawLine(QPointF(x-5, y+2), QPointF(x+5, y+2))
                else:
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    if self.window().isMaximized():
                        painter.drawRect(QRectF(x-3, y-5, 8, 8))
                        painter.setBrush(theme.color(239, 244, 249, 95))
                        painter.drawRect(QRectF(x-5, y-3, 8, 8))
                    else:
                        painter.drawRect(QRectF(x-4.5, y-4.5, 9, 9))
                return
            if name in {"settingsPrimary", "settingsGhost"} or self.property("settingsControl"):
                from ..desktop_settings_style import palette
                colors = palette()
                area = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
                hover = self.underMouse() and self.isEnabled()
                painter.setFont(self.font())
                if name == "settingsPrimary":
                    fill = colors["accent_end"] if hover else colors["accent"]
                    if self.isDown():
                        fill = colors["accent_end"]
                    if not self.isEnabled():
                        fill = colors["disabled"]
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(fill))
                    painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QColor(colors["primary_ink"]))
                else:
                    painter.setPen(QPen(QColor(colors["accent"] if hover else colors["border"]), 1))
                    painter.setBrush(QColor(colors["selected"] if self.isDown() else colors["hover"] if hover else colors["field"]))
                    painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QColor(colors["sub"] if self.isEnabled() else colors["disabled"]))
                if self.hasFocus():
                    painter.setPen(QPen(QColor(colors["accent"]), 1.5))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRoundedRect(area.adjusted(2, 2, -2, -2), 4, 4)
                    painter.setPen(QColor(colors["primary_ink"] if name == "settingsPrimary" else colors["text"]))
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
                                 self.text())
                return
            if name in {"send", "stop"}:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.color("#2874e5" if self.underMouse() else "#3b82f6") if self.isEnabled() else theme.color("#d3dae3"))
                painter.drawEllipse(QRectF(self.rect()).adjusted(3, 3, -3, -3))
                pen = QPen(theme.color("white"), 1.8)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()/2, self.height()/2
                if name == "stop":
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.color("white"))
                    painter.drawRoundedRect(QRectF(x-4.5, y-4.5, 9, 9), 1, 1)
                    return
                painter.drawLine(QPointF(x, y+6), QPointF(x, y-6))
                painter.drawLine(QPointF(x-4.5, y-1.5), QPointF(x, y-6))
                painter.drawLine(QPointF(x+4.5, y-1.5), QPointF(x, y-6))
                return
            elif name == "addAttachment":
                if self._clicked_hover or self.underMouse():
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.color(207, 212, 219, 225) if self._clicked_hover
                                     else theme.color(234, 237, 241, 170))
                    painter.drawRoundedRect(QRectF(self.rect()), 8, 8)
                pen = QPen(theme.color(typography.INK if self.isEnabled() else typography.MUTED), 1.7)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()/2, self.height()/2
                painter.drawLine(QPointF(x-6, y), QPointF(x+6, y))
                painter.drawLine(QPointF(x, y-6), QPointF(x, y+6))
                return
            elif name == "sidebarNewChat" or name == "sidebarUtility" \
                    or (name == "projectButton" and self.property("sidebarProject")):
                if self.underMouse() or self.isDown():
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.color(220, 225, 231, 160 if self.isDown() else 105))
                    painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 7, 7)
                painter.setPen(QPen(theme.color(typography.INK), 1.6))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                y = self.height()/2
                if name == "sidebarNewChat" and theme.is_dark() and not self.property("sidebarNewLayout"):
                    painter.drawLine(QPointF(10, y), QPointF(22, y))
                    painter.drawLine(QPointF(16, y-6), QPointF(16, y+6))
                elif name == "sidebarNewChat":
                    frame = QPainterPath()
                    frame.moveTo(22, y+1)
                    frame.lineTo(22, y+5)
                    frame.quadTo(22, y+7, 20, y+7)
                    frame.lineTo(11, y+7)
                    frame.quadTo(9, y+7, 9, y+5)
                    frame.lineTo(9, y-5)
                    frame.quadTo(9, y-7, 11, y-7)
                    frame.lineTo(16, y-7)
                    painter.drawPath(frame)
                    pencil = QPainterPath()
                    pencil.moveTo(14, y+2)
                    pencil.lineTo(15, y-2)
                    pencil.lineTo(23, y-10)
                    pencil.lineTo(26, y-7)
                    pencil.lineTo(18, y+1)
                    pencil.closeSubpath()
                    painter.drawPath(pencil)
                elif name == "projectButton":
                    painter.drawRoundedRect(QRectF(9, y-5, 16, 12), 2, 2)
                    painter.drawLine(QPointF(10, y-7), QPointF(16, y-7))
                    painter.drawLine(QPointF(16, y-7), QPointF(18, y-5))
                elif name == "sidebarUtility":
                    # This icon-only button has no trailing text inset. Draw
                    # the plus around its geometric centre, independent of
                    # font side bearings and baseline metrics.
                    pen = painter.pen()
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    center = QRectF(self.rect()).center()
                    painter.drawLine(center+QPointF(-5, 0), center+QPointF(5, 0))
                    painter.drawLine(center+QPointF(0, -5), center+QPointF(0, 5))
                    return
                painter.setFont(self.font())
                inset = 35 if name != "sidebarUtility" else 0
                text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight,
                                                       self.width()-inset-6)
                painter.drawText(QRectF(inset, 0, self.width()-inset-6, self.height()),
                                 Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignLeft
                                 if inset else Qt.AlignmentFlag.AlignHCenter), text)
                return
            elif name == "newChat":
                area = QRectF(self.rect()).adjusted(1, 1, -1, -1)
                painter.setPen(QPen(theme.color(126, 169, 214, 145 if self.underMouse() else 70), 1))
                painter.setBrush(theme.color(246, 251, 255, 188 if self.underMouse() else 115))
                painter.drawRoundedRect(area, 10, 10)
            elif name not in {"projectButton", "attachmentRemove"}:
                radius = 19 if name == "addAttachment" else 12
                paint_lens(painter, self.rect(), radius, strength=1.12 if self.underMouse() else .8)
            painter.setFont(self.font())
            painter.setPen(theme.color("#ffffff" if name == "send" else typography.MUTED if not self.isEnabled() else "#23456a" if name == "newChat" else typography.INK))
            if name == "projectButton":
                inset = 39 if self.property("sidebarProject") else 0
                text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width()-inset-12)
                painter.drawText(QRectF(inset, 0, self.width()-inset-12, self.height()),
                                 Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
            else:
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter, self.text())


def button(text, callback, name="", width=None):
    item = LiquidButton(text)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    if name:
        item.setObjectName(name)
    if width:
        item.setFixedWidth(width)
    item.clicked.connect(callback)
    return item


def flat_button(text, callback, name, *, size=None):
    """顶栏用的扁平按钮（普通 QPushButton）。

    顶栏是不透明实体条：``LiquidButton`` 那套 paint_lens 玻璃透镜压上去会显脏，
    所以这里交给样式表画（描边胶囊 / 悬停块），主题切换由 ``style_widget`` 负责。
    """
    item = QPushButton(text)
    item.setObjectName(name)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    item.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    if size is not None:
        item.setFixedSize(size, size)
    if callback is not None:
        item.clicked.connect(callback)
    return item


class GlassChoiceRow(QPushButton):
    def __init__(self, popup, index, title, description, icon=""):
        super().__init__(popup)
        self.popup, self.index = popup, index
        self.title, self.description = title, description
        self.icon = icon
        self.setFixedHeight(52 if description else 36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setToolTip(title)
        self.clicked.connect(lambda: popup.choose(index))

    def paintEvent(self, event):
        with theme.light_surface(), QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            selected = self.popup.selector.currentIndex() == self.index
            if selected or self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#edf0f4" if self.underMouse() or self.hasFocus() else "#f4f5f7"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 8, 8)
            # 强调色只留给「完全访问权限」这一档（高风险提示）：选中它整行走橙色，
            # 其余档位无论是否选中一律普通黑，选中与否只靠右侧的勾选标记区分。
            selected = self.popup.selector.currentIndex() == self.index
            highlight = selected and self.popup.selector.itemData(self.index) == "bypassPermissions"
            accent = theme.color(theme.accent()) if highlight else theme.color(typography.INK)
            title_color = accent
            body_color = accent
            left = 10
            if self.icon:
                painter.drawPixmap(left + 1, 7 if self.description else (self.height()-18)//2,
                                   permission_icon(self.icon,
                                                   theme.accent() if highlight else typography.INK,
                                                   dpr=self.devicePixelRatioF()))
                left += 24
            painter.setFont(SilverDesktopApp._text_font(14))
            painter.setPen(title_color)
            painter.drawText(QRectF(left, 4 if self.description else 0, self.width()-left-33, 24 if self.description else self.height()), Qt.AlignmentFlag.AlignVCenter, self.title)
            if self.description:
                painter.setFont(SilverDesktopApp._text_font(12))
                painter.setPen(body_color)
                # 说明与图标左缘对齐，不缩进到标题那一列（参考图就是这个排布），
                # 顺带把整行宽度都让给长句，避免「可不受限制地访问…」被截断。
                painter.drawText(QRectF(10, 28, self.width()-20, 18), Qt.AlignmentFlag.AlignVCenter, self.description)
            if selected:
                x, y = self.width()-22, 18 if self.description else self.height()/2
                painter.setPen(QPen(accent, 1.5))
                painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Escape}:
            self.popup.keyPressEvent(event)
        elif event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.popup.choose(self.index)
        else:
            super().keyPressEvent(event)


class GlassPopup(WhitePopup):
    def mousePressEvent(self, event):
        trigger = self.parentWidget()
        if event.button() == Qt.MouseButton.LeftButton \
                and not self.rect().contains(event.position().toPoint()) \
                and isinstance(trigger, QPushButton) \
                and trigger.rect().contains(trigger.mapFromGlobal(event.globalPosition().toPoint())):
            # Qt closes popups before replaying outside presses. Don't replay
            # this press onto the trigger, which would immediately reopen it.
            self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        super().mousePressEvent(event)


class GlassChoicePopup(GlassPopup):
    def __init__(self, selector):
        super().__init__(selector, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.selector = selector
        self.setFont(text_font(14))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+6, POPUP_MARGIN+7, POPUP_MARGIN+6, POPUP_MARGIN+6)
        layout.setSpacing(5)
        heading = label(selector.heading, "muted")
        heading.setContentsMargins(10, 0, 0, 0)
        theme.style_widget(heading, f"color:{POPUP_MUTED}; font-size:12px;", light=True)
        layout.addWidget(heading)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        choices = QVBoxLayout(content)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(3)
        self.rows = []
        for index, (title, _data, description, icon, _short) in enumerate(selector.items):
            row = GlassChoiceRow(self, index, title, description, icon)
            self.rows.append(row)
            choices.addWidget(row)
        self.scroll.setWidget(content)
        content.setAutoFillBackground(False)
        row_height = sum(row.height() for row in self.rows)+3*max(0, len(self.rows)-1)
        self.scroll.setFixedHeight(min(330, row_height))
        layout.addWidget(self.scroll)
        self.setFixedWidth(300 if selector.heading == "工具权限" else 260)
        self.adjustSize()

    def showEvent(self, event):
        super().showEvent(event)
        if self.rows:
            self.rows[max(0, self.selector.currentIndex())].setFocus()

    def choose(self, index):
        self.selector.setCurrentIndex(index)
        self.close()
        self.selector.setFocus()

    def keyPressEvent(self, event):
        current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), max(0, self.selector.currentIndex()))
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            self.selector.setFocus()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            target = 0 if event.key() == Qt.Key.Key_Home else len(self.rows)-1 if event.key() == Qt.Key.Key_End else (current+(1 if event.key() == Qt.Key.Key_Down else -1)) % len(self.rows)
            self.rows[target].setFocus()
            self.scroll.ensureWidgetVisible(self.rows[target])
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
        super().closeEvent(event)


class GlassAddRow(QPushButton):
    def __init__(self, icon, title, english, detail, callback, parent):
        super().__init__(parent)
        self.title, self.english, self.detail = title, english, detail
        self.setIcon(QIcon(str(ASSETS_DIR / f"add-{icon}.svg")))
        self.setFixedHeight(49)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.clicked.connect(lambda: parent.choose(callback))

    def paintEvent(self, event):
        with theme.light_surface(), QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#f0f2f5"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 11, 11)
            painter.drawPixmap(QRect(13, 15, 19, 19), self.icon().pixmap(19, 19))
            title_font = text_font(16)
            painter.setFont(title_font)
            painter.setPen(theme.color(typography.INK))
            painter.drawText(QRectF(42, 0, self.width()-54, self.height()), Qt.AlignmentFlag.AlignVCenter, self.title)
            title_width = painter.fontMetrics().horizontalAdvance(self.title)
            painter.setFont(text_font(13))
            painter.setPen(theme.color(typography.MUTED))
            painter.drawText(QRectF(50+title_width, 0, 110, self.height()), Qt.AlignmentFlag.AlignVCenter, self.english)
            if self.detail:
                painter.drawText(QRectF(self.width()-365, 0, 350, self.height()),
                                 Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.detail)


class GlassAddPopup(GlassPopup):
    def __init__(self, owner, actions, width, heading="添加"):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedWidth(width)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+7, POPUP_MARGIN+8, POPUP_MARGIN+7, POPUP_MARGIN+8)
        layout.setSpacing(2)
        heading_label = label(heading, "muted")
        heading_label.setContentsMargins(12, 0, 0, 0)
        theme.style_widget(heading_label, f"color:{POPUP_MUTED}; font-size:13px;", light=True)
        heading_label.setFixedHeight(29)
        layout.addWidget(heading_label)
        self.rows = []
        for icon, title, english, detail, callback in actions:
            row = GlassAddRow(icon, title, english, detail, callback, self)
            layout.addWidget(row)
            self.rows.append(row)
        self.setFixedHeight(2*POPUP_MARGIN + 16 + 29 + len(self.rows)*49 + max(0, len(self.rows)-1)*2)

    def showEvent(self, event):
        super().showEvent(event)
        if self.rows:
            self.rows[0].setFocus()

    def choose(self, callback):
        self.close()
        callback()

    def closeEvent(self, event):
        owner = self.parentWidget().window()
        if getattr(owner, "_add_menu", None) is self:
            owner._add_menu = None
        super().closeEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down}:
            current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), 0)
            self.rows[(current + (1 if event.key() == Qt.Key.Key_Down else -1)) % len(self.rows)].setFocus()
            event.accept()
            return
        super().keyPressEvent(event)


class GlassSessionPopup(GlassAddPopup):
    def __init__(self, owner, actions):
        GlassPopup.__init__(self, owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedWidth(236)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+6, POPUP_MARGIN+6, POPUP_MARGIN+6, POPUP_MARGIN+6)
        layout.setSpacing(3)
        self.rows = []
        for title, callback in actions:
            if title is None:
                rule = QFrame(self)
                rule.setFixedHeight(1)
                theme.style_widget(rule, f"background: {POPUP_RULE}; border: none;", light=True)
                layout.addWidget(rule)
                continue
            row = QPushButton(title, self)
            row.setFixedHeight(37)
            row.setFont(text_font(15))
            row.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(row, MENU_ROW_STYLE, light=True)
            row.clicked.connect(lambda _checked=False, fn=callback: self.choose(fn))
            layout.addWidget(row)
            self.rows.append(row)
        self.adjustSize()


class GlassSelector(QPushButton):
    currentIndexChanged = Signal(int)

    def __init__(self, heading):
        super().__init__()
        self.heading = heading
        self.hover_tip = {
            "工具权限": "更改权限",
            "选择模型": "更改模型",
            "能力模式": "更改能力模式",
        }.get(heading, heading)
        self.items = []
        self._current = -1
        self._icon = ""
        self.popup = None
        self._arrow_angle = 0.0
        self._arrow_animation = QPropertyAnimation(self, b"arrowAngle", self)
        self._arrow_animation.setDuration(180)
        self._arrow_animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.setFixedHeight(32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(heading)
        # 气泡固定在胶囊**正上方**（用户给的参考图四）。不写这一句的话走默认规则
        # （下半部弹上方），结果是同一件事——但显式声明让"这个组件固定在哪儿"变成
        # 代码里读得出来的事实，而不是靠锚点位置倒推出来的巧合。
        self.setProperty(TIP_SIDE_PROPERTY, "above")
        self.clicked.connect(self.showPopup)

    def addItem(self, title, data=None, description="", icon="", short=""):
        """登记一个候选项。`short` 是折叠态胶囊上的短名，缺省与标题相同。"""
        self.items.append((title, data, description, icon, short or title))
        if self._current < 0:
            self.setCurrentIndex(0)

    def count(self):
        return len(self.items)

    def currentIndex(self):
        return self._current

    def currentData(self):
        return self.items[self._current][1] if self._current >= 0 else None

    def itemData(self, index):
        return self.items[index][1]

    def clear(self):
        """Drop every item so the selector can be refilled.

        Used when the workspace changes and the provider list is rebuilt.
        """
        if self.popup is not None:
            self.popup.close()
            self.popup = None
        self.items.clear()
        self._current = -1
        self._icon = ""
        self.setText("")
        self.setToolTip("")
        self.updateGeometry()
        self.update()

    def setCurrentIndex(self, index):
        if not 0 <= index < len(self.items) or index == self._current:
            return
        self._current = index
        title, _data, description, icon, short = self.items[index]
        self._icon = icon
        self.setText(short)
        self.setToolTip(self.hover_tip)
        self.updateGeometry()
        self.update()
        self.currentIndexChanged.emit(index)

    def sizeHint(self):
        # 带图标时左侧要多留图标与间距；箭头那侧本来就含在余量里。
        extra = 66 if self._icon else 44
        if self.property("composerFlat"):
            extra = 34 if self.property("hideArrow") else 54 if self.property("modelSelector") else 38
        return QSize(min(300, max(85, self.fontMetrics().horizontalAdvance(self.text())+extra)), 30)

    @Property(float)
    def arrowAngle(self):
        return self._arrow_angle

    @arrowAngle.setter
    def arrowAngle(self, angle):
        self._arrow_angle = angle
        self.update()

    def _set_popup_open(self, is_open):
        self._arrow_animation.stop()
        self._arrow_animation.setStartValue(self._arrow_angle)
        self._arrow_animation.setEndValue(180.0 if is_open else 0.0)
        self._arrow_animation.start()

    def paintEvent(self, event):
        """composer 里的选择器画在白卡上，墨色要按浅色档取。

        `composerFlat` 只有 composer 里那三个选择器（权限 / 模型 / 能力）会设，
        所以它同时就是"在白底上画"的标志——不用再额外挂一个属性。
        """
        if self.property("composerFlat"):
            with theme.light_surface():
                self._paint_selector(event)
            return
        self._paint_selector(event)

    def _paint_selector(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            flat = bool(self.property("composerFlat"))
            if not flat:
                paint_lens(painter, self.rect(), 10, strength=1.08 if self.underMouse() else .94,
                           hover=self.hasFocus())
            elif self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.color(237, 240, 244, 170))
                painter.drawRoundedRect(QRectF(self.rect()), 7, 7)
            # 带图标的选择器（权限档位）只在「完全访问权限」档走强调色，与弹层规则一致；
            # 其余档位普通黑，避免用户误以为橙=选中态。
            # 回复期间禁用切换仅锁定操作，当前权限档位的强调色仍需保留。
            accent = self.currentData() == "bypassPermissions"
            left = 6 if flat else 12
            if self._icon:
                painter.drawPixmap(left, (self.height()-16)//2,
                                   permission_icon(self._icon, theme.accent() if accent else typography.MUTED, 16,
                                                   dpr=self.devicePixelRatioF()))
                left += 22
            elif self.property("modelSelector"):
                bolt = QPainterPath()
                center = self.height()/2
                bolt.moveTo(left+9, center-6)
                bolt.lineTo(left+3, center+1)
                bolt.lineTo(left+8, center+1)
                bolt.lineTo(left+6, center+7)
                bolt.lineTo(left+14, center-1)
                bolt.lineTo(left+9, center-1)
                bolt.closeSubpath()
                painter.fillPath(bolt, theme.color(typography.INK if self.isEnabled() else typography.MUTED))
                left += 22
            painter.setFont(SilverDesktopApp._text_font(14))
            painter.setPen(theme.color(theme.accent() if accent else typography.INK if self.isEnabled() else typography.MUTED))
            trailing = 6 if self.property("hideArrow") else 24
            text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width()-left-trailing)
            painter.drawText(QRectF(left, 0, self.width()-left-trailing, self.height()), Qt.AlignmentFlag.AlignVCenter, text)
            if self.property("hideArrow"):
                return
            painter.setPen(QPen(theme.color(typography.MUTED), 1.1))
            x, y = self.width()-15, self.height()/2
            painter.translate(x, y)
            painter.rotate(self._arrow_angle)
            painter.translate(-x, -y)
            painter.drawLine(QPointF(x-3, y-1.5), QPointF(x, y+1.5))
            painter.drawLine(QPointF(x, y+1.5), QPointF(x+3, y-1.5))

    def showPopup(self):
        if not self.isEnabled() or not self.items:
            return
        if self.popup is not None:
            self.popup.close()
            return
        self.popup = GlassChoicePopup(self)
        anchor = self.mapToGlobal(QPoint(0, 0))
        available = self.screen().availableGeometry()
        x = anchor.x() if self.heading == "工具权限" else anchor.x()+self.width()-self.popup.width()
        x = max(available.left()+8, min(x, available.right()-self.popup.width()-8))
        y = anchor.y()-self.popup.height()-8
        if y < available.top()+8:
            y = anchor.y()+self.height()+8
        y = max(available.top()+8, min(y, available.bottom()-self.popup.height()-8))
        self.popup.move(x, y)
        self.popup.show()
        self._set_popup_open(True)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.showPopup()
        else:
            super().keyPressEvent(event)

    def changeEvent(self, event):
        if not self.isEnabled() and self.popup is not None:
            self.popup.close()
        super().changeEvent(event)

