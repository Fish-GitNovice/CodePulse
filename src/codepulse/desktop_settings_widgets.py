"""Native controls for the settings workspace."""
from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QCheckBox, QPushButton, QFrame, QLabel, QBoxLayout, QGridLayout, QVBoxLayout, QScrollArea, QSizePolicy, QWidget
from .desktop_settings_style import palette
from .desktop_ui import mono_font, ui_font
from .desktop_ui import AnimatedComboBox, draw_chevron
from .desktop_typography import ui_px, set_ui_height
from . import desktop_theme as theme


class FontSizeChoice(AnimatedComboBox):
    """Application font size, keeping the existing saved preference compatible."""

    def __init__(self, value=14, parent=None):
        super().__init__(parent)
        for size in range(12, 25):
            self.addItem(str(size), size)
        self.setValue(value)
        self.refresh_typography()
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def refresh_typography(self):
        # Scale both axes and the painted contents from the same design sizes.
        # A growing height with a fixed width distorts the field and clips “px”.
        self.setFixedWidth(ui_px(126))
        set_ui_height(self, 36)
        height = ui_px(36)
        # Qt reapplies stylesheet geometry after parent styles change. Declare
        # the same bounds here so native combo padding cannot shrink this field.
        theme.style_widget(self, "QComboBox { background:transparent; border:0; padding:0;"
                           f" min-height:{height}px; max-height:{height}px; }}")
        self.updateGeometry()
        self.update()

    def value(self):
        return self.currentData()

    def setValue(self, value):
        self.setCurrentIndex(max(0, self.findData(value)))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('hover'))
            field = QRectF(0, 0, ui_px(72), self.height())
            painter.drawRoundedRect(field, ui_px(10), ui_px(10))
            painter.setFont(ui_font(14))
            painter.setPen(theme.token_color('ink'))
            painter.drawText(field, Qt.AlignmentFlag.AlignCenter, self.currentText())
            painter.setPen(theme.token_color('muted'))
            painter.drawText(QRectF(ui_px(80), 0, ui_px(24), self.height()), Qt.AlignmentFlag.AlignVCenter, 'px')
            draw_chevron(painter, QPointF(ui_px(118), self.height()/2), size=3, angle=self.chevron.angle)
            if self.hasFocus():
                painter.setPen(QPen(theme.token_color('focus'), 1))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(field.adjusted(.5, .5, -.5, -.5), ui_px(10), ui_px(10))


class CenteredSettingsPage(QScrollArea):
    """Default settings template: a page intro and a centered, bounded form.

    All categories, including future additions, share this width rule.
    """

    CONTENT_MAX_WIDTH = 640

    def __init__(self, category, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        canvas = QWidget()
        canvas.setObjectName("settingsScrollCanvas")
        self.canvas_layout = QVBoxLayout(canvas)
        self.canvas_layout.setContentsMargins(40, 28, 40, 32)
        self.canvas_layout.setSpacing(28)
        self.intro_layout = QVBoxLayout()
        self.intro_layout.setSpacing(6)
        self.canvas_layout.addLayout(self.intro_layout)
        self.content = QWidget()
        self.content.setObjectName("settingsContentColumn")
        self.content.setProperty("settingsCategory", category)
        self.content.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(20)
        self.canvas_layout.addWidget(self.content, 1, Qt.AlignmentFlag.AlignHCenter)
        self.setWidget(canvas)
        self._sync_width()

    def _sync_width(self):
        available = self.viewport().width()
        gutter = 20 if available < 560 else 40
        self.canvas_layout.setContentsMargins(gutter, 28, gutter, 32)
        self.content.setFixedWidth(max(1, min(self.CONTENT_MAX_WIDTH, available - gutter * 2)))

    def viewportEvent(self, event):
        result = super().viewportEvent(event)
        if event.type() == QEvent.Type.Resize and hasattr(self, "content"):
            self._sync_width()
        return result


class ThemeChoiceGroup(QWidget):
    """Equal theme cards, stacked only when the content column is narrow."""

    def __init__(self, choices, parent=None):
        super().__init__(parent)
        self.choices = choices
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(14)
        self._columns = 0
        self._reflow(3)

    def _reflow(self, columns):
        if columns == self._columns:
            return
        while self.grid.count():
            self.grid.takeAt(0)
        for column in range(3):
            self.grid.setColumnStretch(column, 0)
        for index, choice in enumerate(self.choices):
            self.grid.addWidget(choice, index // columns, index % columns)
        for column in range(columns):
            self.grid.setColumnStretch(column, 1)
        self._columns = columns

    def resizeEvent(self, event):
        self._reflow(1 if self.width() < 360 else 3)
        super().resizeEvent(event)


class SettingRow(QFrame):
    """A labelled form row which stacks before its text becomes cramped."""

    def __init__(self, title, control, description="", parent=None):
        super().__init__(parent)
        self.setObjectName("settingRow")
        self.search_text = f"{title} {description} {control.objectName()}".lower()
        self.row = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.row.setContentsMargins(0, 14, 0, 14)
        self.row.setSpacing(16)
        self.copy = QWidget()
        copy = QVBoxLayout(self.copy)
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(5)
        self.title = QLabel(title)
        self.title.setFont(ui_font(14, 400))
        self.title.setWordWrap(True)
        copy.addWidget(self.title)
        if description:
            note = QLabel(description)
            note.setObjectName("settingDescription")
            note.setWordWrap(True)
            note.setFont(ui_font(13, 400))
            copy.addWidget(note)
        self.copy.setMinimumWidth(0)
        self.row.addWidget(self.copy, 1)
        self.control = control
        control.setAccessibleName(control.accessibleName() or title)
        self.title.setBuddy(control)
        self.row.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._stacked = False

    def resizeEvent(self, event):
        stacked = self.width() < max(510, self.control.minimumSizeHint().width() + 270)
        if stacked != self._stacked:
            self._stacked = stacked
            self.row.setDirection(QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight)
            self.row.setSpacing(10 if stacked else 16)
            self.row.setAlignment(self.control, Qt.AlignmentFlag.AlignLeft if stacked else Qt.AlignmentFlag.AlignVCenter)
        super().resizeEvent(event)


class SettingsSwitch(QCheckBox):
    """Keep the native checkbox keyboard/accessibility contract with a switch face."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(42, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def hitButton(self, point):
        return self.rect().contains(point)

    def paintEvent(self, event):
        p = palette()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            fill = p["accent"] if self.isChecked() else p["border"]
            if not self.isEnabled():
                fill = p["soft"]
            painter.setBrush(QColor(fill))
            painter.drawRoundedRect(QRectF(1, 3, 40, 20), 10, 10)
            painter.setBrush(QColor(p["primary_ink"] if self.isChecked() else p["text"] if p["page"] == "#141414" else "#ffffff"))
            painter.drawEllipse(QPointF(31 if self.isChecked() else 11, 13), 7, 7)
