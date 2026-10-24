"""One composer entry for model selection and real reasoning effort."""
from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QPushButton, QScrollArea, QVBoxLayout, QWidget

from . import desktop_theme as theme
from .desktop_popup import POPUP_MARGIN
from .desktop_ui import draw_chevron, elide, ui_font
from .glass.controls import (
    FLAT_SELECTOR_ARROW, FLAT_SELECTOR_PAD, FLAT_SELECTOR_SLACK,
    GlassPopup, GlassSelector,
)


class ModelReasoningSelector(GlassSelector):
    """Retain the model selector's data contract, with one trailing effort label."""
    activated = Signal(int)

    def __init__(self):
        super().__init__("选择模型")
        self.reasoning_selector = None
        self.setObjectName("modelReasoningPicker")
        self.setToolTip("选择模型与推理等级")

    def bind_reasoning(self, selector):
        self.reasoning_selector = selector
        selector.currentIndexChanged.connect(self.refresh_summary)
        self.refresh_summary()

    def level_text(self):
        selector = self.reasoning_selector
        if selector is None:
            return ""
        if not selector.isEnabled():
            return '已关闭' if selector.text() == '已关闭' else ''
        return selector.text() or "默认"

    def refresh_summary(self, *_args):
        self.setAccessibleName(f"模型：{self.text()}，推理等级：{self.level_text() or '不支持'}")
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        metrics = QFontMetrics(ui_font(14, 500))
        suffix = metrics.horizontalAdvance(self.level_text()) + 6 if self.level_text() else 0
        return QSize(min(360, max(85, metrics.horizontalAdvance(self.text()) + suffix
                                 + FLAT_SELECTOR_PAD * 2 + FLAT_SELECTOR_ARROW
                                 + FLAT_SELECTOR_SLACK)), 32)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            hover = not self._hover_suppressed and self.underMouse()
            if hover or self.paints_keyboard_focus() or self.popup is not None:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 15, 15)
            font = ui_font(14, 500)
            painter.setFont(font)
            metrics = QFontMetrics(font)
            suffix = self.level_text()
            suffix_width = metrics.horizontalAdvance(suffix) if suffix else 0
            # 模型名和推理等级是一组内容：左右留白一致，箭头单独占右侧。
            # 旧版把模型名钉在 x=6、右侧留 32，短名字看起来整体偏左。
            text_width = max(1, self.width() - FLAT_SELECTOR_PAD * 2 - FLAT_SELECTOR_ARROW)
            # Preserve an identifiable model name when the pane is narrow.
            # The selected effort remains available in the popup and accessibility label.
            if suffix and text_width-suffix_width-6 < min(64, metrics.horizontalAdvance(self.text())):
                suffix, suffix_width = '', 0
            model_width = max(1, text_width - suffix_width - (6 if suffix else 0))
            model = elide(self.text(), font, model_width)
            left = FLAT_SELECTOR_PAD
            painter.setPen(theme.token_color("ink_soft" if self.isEnabled() else "faint"))
            painter.drawText(QRectF(left, 0, model_width, self.height()),
                             Qt.AlignmentFlag.AlignVCenter, model)
            if suffix:
                suffix_left = left + metrics.horizontalAdvance(model) + 6
                painter.setPen(theme.token_color("faint"))
                painter.drawText(QRectF(suffix_left, 0, suffix_width + 1, self.height()),
                                 Qt.AlignmentFlag.AlignVCenter, suffix)
            draw_chevron(painter, QPointF(self.width() - FLAT_SELECTOR_PAD - 5, self.height()/2),
                         size=3.2, color=theme.token_color("faint"), direction="down",
                         angle=self.arrowAngle)

    def showPopup(self):
        if not self.isEnabled() or not self.items:
            return
        if self.popup is not None:
            self.popup.close()
            return
        self.popup = ModelSettingsPopup(self)
        self.position_popup()
        self.popup.show()
        self._set_popup_open(True)

    def position_popup(self):
        """Keep every page in the same menu anchored to the combined entry."""
        origin = self.mapToGlobal(QPoint(0, 0))
        bounds = self.screen().availableGeometry()
        x = max(bounds.left()+4, min(origin.x()+self.width()-self.popup.width(),
                                     bounds.right()-self.popup.width()-4))
        y = origin.y()-self.popup.height()-6
        if y < bounds.top()+4:
            y = origin.y()+self.height()+6
        self.popup.move(x, max(bounds.top()+4, min(y, bounds.bottom()-self.popup.height()-4)))


class ModelSettingsRow(QPushButton):
    def __init__(self, popup, title, value, selector):
        super().__init__(title, popup)
        self.popup, self.value, self.selector = popup, value, selector
        self.setFixedHeight(38)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f"{title}：{value}")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.clicked.connect(lambda: popup.open_choices(self))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 12, 12)
            font = ui_font(14, 400)
            painter.setFont(font)
            painter.setPen(theme.token_color("ink" if self.isEnabled() else "faint"))
            painter.drawText(QRectF(12, 0, 83, self.height()), Qt.AlignmentFlag.AlignVCenter, self.text())
            painter.setPen(theme.token_color("muted" if self.isEnabled() else "faint"))
            value_width = max(1, self.width()-122)
            painter.drawText(QRectF(96, 0, value_width, self.height()),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                             elide(self.value, font, value_width))
            draw_chevron(painter, QPointF(self.width()-13, self.height()/2), size=3,
                         color=theme.token_color("muted"), direction="right")

    def keyPressEvent(self, event):
        self.popup.keyPressEvent(event)


class ModelSettingsPopup(GlassPopup):
    corner_radius = 18

    def __init__(self, selector):
        super().__init__(selector)
        self.selector = selector
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.choice_page = None
        self.active_row = None
        self.setFixedWidth(300)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+5, POPUP_MARGIN+5, POPUP_MARGIN+5, POPUP_MARGIN+5)
        layout.setSpacing(0)
        self.main_page = QWidget(self)
        main_layout = QVBoxLayout(self.main_page)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        layout.addWidget(self.main_page)
        effort = selector.reasoning_selector
        self.rows = [ModelSettingsRow(self, "模型", selector.text(), selector),
                     ModelSettingsRow(self, "推理等级", selector.level_text() or "不支持", effort)]
        self.rows[1].setEnabled(effort is not None and effort.isEnabled() and effort.count() > 0)
        for row in self.rows:
            main_layout.addWidget(row)
        self.setFixedHeight(2*(POPUP_MARGIN+5) + 38*len(self.rows))

    def showEvent(self, event):
        super().showEvent(event)
        self.setFocus(Qt.FocusReason.PopupFocusReason)

    def open_choices(self, row):
        if not self.isVisible() or not row.isEnabled() or not self.selector.isEnabled():
            return
        if self.choice_page is not None:
            return
        self.active_row = row
        self.main_page.hide()
        self.choice_page = CompactModelChoices(self, row.selector)
        self.layout().addWidget(self.choice_page)
        self.setFixedHeight(2*(POPUP_MARGIN+5) + self.choice_page.sizeHint().height())
        self.layout().activate()
        self.selector.position_popup()
        self.choice_page.show()
        self.choice_page.focus_current()

    def show_main_page(self):
        if self.choice_page is None:
            return
        page, self.choice_page = self.choice_page, None
        self.layout().removeWidget(page)
        page.hide()
        page.deleteLater()
        self.main_page.show()
        self.setFixedHeight(2*(POPUP_MARGIN+5) + 38*len(self.rows))
        self.layout().activate()
        self.selector.position_popup()
        self.active_row.setFocus(Qt.FocusReason.PopupFocusReason)

    def keyPressEvent(self, event):
        if self.choice_page is not None:
            self.choice_page.keyPressEvent(event)
            return
        key = event.key()
        rows = [row for row in self.rows if row.isEnabled()]
        current = next((i for i, row in enumerate(rows) if row.hasFocus()), 0)
        if key == Qt.Key.Key_Escape:
            self.close()
            self.selector.setFocus()
        elif key in {Qt.Key.Key_Down, Qt.Key.Key_Up}:
            rows[(current+(1 if key == Qt.Key.Key_Down else -1)) % len(rows)].setFocus()
        elif key in {Qt.Key.Key_Right, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.open_choices(rows[current])
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def closeEvent(self, event):
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
            self.selector.update()
        super().closeEvent(event)


class CompactModelChoiceRow(QPushButton):
    def __init__(self, popup, index, title, checked):
        super().__init__(title, popup)
        self.popup, self.index, self.checked = popup, index, checked
        self.label_font = ui_font(14, 500 if checked else 400, tracking=0)
        self.setFixedHeight(34)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.clicked.connect(lambda: popup.choose(index))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 15, 15)
            font = self.label_font
            painter.setFont(font)
            painter.setPen(theme.token_color("ink"))
            painter.drawText(QRectF(10, 0, self.width()-42, self.height()),
                             Qt.AlignmentFlag.AlignVCenter,
                             elide(self.text(), font, self.width()-42))
            if self.checked:
                pen = QPen(theme.token_color("ink_soft"), 1.4)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()-19, self.height()/2
                painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.popup.choose(self.index)
        else:
            self.popup.keyPressEvent(event)


class CompactModelChoices(QWidget):
    """Embedded choice page; the owning popup remains the only window."""

    def __init__(self, root, selector):
        super().__init__(root)
        self.root, self.selector = root, selector
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        choices = QVBoxLayout(content)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(0)
        self.rows = []
        for index, item in enumerate(selector.items):
            row = CompactModelChoiceRow(self, index, item[0], index == selector.currentIndex())
            choices.addWidget(row)
            self.rows.append(row)
        self.scroll = scroll
        scroll.setWidget(content)
        scroll.setFixedHeight(min(306, len(self.rows)*34))
        layout.addWidget(scroll)

    def focus_current(self):
        if self.rows:
            self.rows[max(0, self.selector.currentIndex())].setFocus(Qt.FocusReason.PopupFocusReason)

    def choose(self, index):
        if (not self.root.isVisible() or not self.root.selector.isEnabled()
                or self.root.choice_page is not self or not self.selector.isEnabled()):
            return
        self.root.close()
        self.selector.setCurrentIndex(index)
        if self.selector is self.root.selector:
            # Confirming a temporary fallback is user intent even when the
            # displayed index is unchanged. Rebuilding controls never emits it.
            self.selector.activated.emit(index)
        self.root.selector.setFocus()

    def keyPressEvent(self, event):
        key = event.key()
        if key in {Qt.Key.Key_Escape, Qt.Key.Key_Left}:
            self.root.show_main_page()
        elif key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), 0)
            target = (0 if key == Qt.Key.Key_Home else len(self.rows)-1 if key == Qt.Key.Key_End
                      else (current+(1 if key == Qt.Key.Key_Down else -1)) % len(self.rows))
            self.rows[target].setFocus()
            self.scroll.ensureWidgetVisible(self.rows[target])
        else:
            event.ignore()
            return
        event.accept()
