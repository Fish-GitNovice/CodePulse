"""Native controls for the settings workspace."""
from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QCheckBox, QPushButton
from .desktop_settings_style import palette


def category_icon(index, color):
    image = QPixmap(36, 36)
    image.setDevicePixelRatio(2)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color), 1.3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if index == 0:
            for y, x in ((4, 6), (9, 12), (14, 8)):
                painter.drawLine(QPointF(2, y), QPointF(16, y))
                painter.setBrush(QColor(color))
                painter.drawEllipse(QPointF(x, y), 1.8, 1.8)
        elif index == 1:
            for x, y in ((6, 5), (12, 8), (6, 12)):
                painter.drawRoundedRect(QRectF(x-3, y-3, 6, 6), 1, 1)
        elif index == 2:
            painter.drawEllipse(QRectF(2, 2, 14, 14))
            painter.setBrush(QColor(color))
            painter.drawChord(QRectF(2, 2, 14, 14), 90*16, 180*16)
        else:
            painter.drawLine(QPointF(4, 14), QPointF(14, 4))
            painter.drawEllipse(QPointF(4, 14), 2, 2)
            painter.drawArc(QRectF(9, 1, 8, 8), 30*16, 270*16)
    icon = QIcon(image)
    icon.addPixmap(image, QIcon.Mode.Selected, QIcon.State.Off)
    return icon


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
            painter.setBrush(QColor("#ffffff"))
            painter.drawEllipse(QPointF(31 if self.isChecked() else 11, 13), 7, 7)
            if self.hasFocus():
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(p["accent"]), 1))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 12, 12)


class ThemeChoice(QPushButton):
    """A one-click theme choice with a miniature surface preview."""

    def __init__(self, text, value, parent=None):
        super().__init__(text, parent)
        self.value = value
        self.setObjectName("themeChoice_" + value)
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(text + "主题")
        self.setMinimumWidth(96)
        self.setFixedHeight(106)

    def sizeHint(self):
        return QSize(128, 106)

    def paintEvent(self, event):
        p = palette()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            area = QRectF(self.rect()).adjusted(1, 1, -1, -1)
            painter.setPen(QPen(QColor(p["accent"] if self.isChecked() else p["border"]), 2 if self.isChecked() else 1))
            painter.setBrush(QColor(p["selected"] if self.isChecked() else p["field"]))
            painter.drawRoundedRect(area, 7, 7)
            screen = area.adjusted(12, 12, -12, -34)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#1a1b2a" if self.value == "dark" else "#f7f5f4"))
            painter.drawRoundedRect(screen, 4, 4)
            if self.value == "system":
                painter.save()
                painter.setClipRect(QRectF(screen.center().x(), screen.top(), screen.width()/2, screen.height()))
                painter.setBrush(QColor("#1a1b2a"))
                painter.drawRoundedRect(screen, 4, 4)
                painter.restore()
            painter.setBrush(QColor("#77718f" if self.value == "dark" else "#d1cddc"))
            painter.drawRoundedRect(QRectF(screen.left()+7, screen.top()+7, screen.width()*.22, screen.height()-14), 2, 2)
            painter.setBrush(QColor("#55516b" if self.value == "dark" else "#d1cddc"))
            for row, width in enumerate((.42, .32, .46)):
                painter.drawRoundedRect(QRectF(screen.left()+screen.width()*.38, screen.top()+10+row*10,
                                               screen.width()*width, 4), 2, 2)
            painter.setFont(self.font())
            painter.setPen(QColor(p["text"] if self.isChecked() else p["sub"]))
            painter.drawText(QRectF(8, self.height()-31, self.width()-16, 24), Qt.AlignmentFlag.AlignCenter, self.text())
            if self.hasFocus():
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(p["accent"]), 1, Qt.PenStyle.DotLine))
                painter.drawRoundedRect(area.adjusted(3, 3, -3, -3), 5, 5)
