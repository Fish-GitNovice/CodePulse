"""Rounded, checked choice menus shared by settings dropdowns."""
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QAbstractItemView, QListView, QStyle, QStyledItemDelegate, QVBoxLayout
from shiboken6 import isValid

from . import desktop_theme as theme
from .desktop_popup import POPUP_MARGIN, WhitePopup
from .desktop_tooltip import anchored_position
from .desktop_ui import ui_font


class ChoiceDelegate(QStyledItemDelegate):
    HEIGHT = 34

    def __init__(self, combo, parent):
        super().__init__(parent)
        self.combo = combo
        self.fonts = {False: ui_font(14, 400), True: ui_font(14, 500)}
        self.metrics = {chosen: QFontMetrics(font) for chosen, font in self.fonts.items()}
        self.text_width = max((self.metrics[row == combo.currentIndex()].horizontalAdvance(combo.itemText(row))
                               for row in range(combo.count())), default=0)

    def sizeHint(self, option, index):
        if index.data(Qt.ItemDataRole.AccessibleDescriptionRole) == 'separator':
            return QSize(100, 10)
        return QSize(100, self.HEIGHT)

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect).adjusted(0, 1, 0, -1)
        if index.data(Qt.ItemDataRole.AccessibleDescriptionRole) == 'separator':
            painter.setPen(QPen(theme.token_color('border'), 1))
            painter.drawLine(QPointF(rect.left()+10, rect.center().y()), QPointF(rect.right()-10, rect.center().y()))
            painter.restore()
            return
        chosen = index.row() == self.combo.currentIndex()
        active = bool(option.state & (QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_Selected))
        enabled = bool(index.flags() & Qt.ItemFlag.ItemIsEnabled)
        painter.setPen(Qt.PenStyle.NoPen)
        if (chosen or active) and enabled:
            painter.setBrush(theme.token_color('hover' if active else 'sheet_alt'))
            painter.drawRoundedRect(rect, 9, 9)
        painter.setFont(self.fonts[chosen])
        painter.setPen(theme.token_color('ink' if enabled else 'faint'))
        text = self.metrics[chosen].elidedText(str(index.data() or ''), Qt.TextElideMode.ElideRight,
                                              max(0, int(rect.width())-46))
        painter.drawText(rect.adjusted(10, 0, -34, 0), Qt.AlignmentFlag.AlignVCenter, text)
        if chosen:
            pen = QPen(QColor('#00bfa5'), 1.5)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            x, y = rect.right()-17, rect.center().y()
            painter.drawLine(QPointF(x-5, y), QPointF(x-1, y+4))
            painter.drawLine(QPointF(x-1, y+4), QPointF(x+6, y-4))
        painter.restore()


class ComboPopup(WhitePopup):
    closed = Signal()
    corner_radius = 12

    def __init__(self, combo):
        super().__init__(combo)
        self.combo = combo
        self._committed = False
        self.setObjectName('roundedComboPopup')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*([POPUP_MARGIN+6]*4))
        layout.setSpacing(0)
        self.view = QListView(self)
        self.view.setObjectName('roundedComboChoices')
        self.view.setFrameShape(QListView.Shape.NoFrame)
        self.view.setMouseTracking(True)
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.view.setModel(combo.model())
        self.view.setModelColumn(combo.modelColumn())
        self.view.setRootIndex(combo.rootModelIndex())
        delegate = ChoiceDelegate(combo, self.view)
        self.view.setItemDelegate(delegate)
        self.view.setSpacing(0)
        self.view.setStyleSheet('QListView { background:transparent; border:0; padding:0; outline:none; }')
        self.view.viewport().setAutoFillBackground(False)
        self.view.installEventFilter(self)
        self.view.clicked.connect(self.choose)
        self.view.activated.connect(self.choose)
        layout.addWidget(self.view)
        height = min(combo.count(), 8)*ChoiceDelegate.HEIGHT+2*(POPUP_MARGIN+6)
        width = max(146, combo.width()+2*POPUP_MARGIN, min(480, delegate.text_width+74))
        screen = combo.screen()
        if screen is not None:
            height = min(height, screen.availableGeometry().height()-24)
            width = min(width, screen.availableGeometry().width()-16)
        self.resize(width, height)
        self.view.setCurrentIndex(combo.model().index(combo.currentIndex(), combo.modelColumn(), combo.rootModelIndex()))

    def open_at_combo(self):
        combo = self.combo
        anchor = QRect(combo.mapToGlobal(QPoint(-POPUP_MARGIN, 0)), combo.size())
        bounds = combo.screen().availableGeometry() if combo.screen() is not None else None
        position = anchored_position(self.size(), anchor, 'below', gap=-POPUP_MARGIN+3, bounds=bounds, align='start')
        if bounds is not None and position.y()+self.height() > bounds.bottom()-POPUP_MARGIN:
            position = anchored_position(self.size(), anchor, 'above', gap=-POPUP_MARGIN+3, bounds=bounds, align='start')
        self.move(position)
        self.show()
        self.view.scrollTo(self.view.currentIndex())
        self.view.setFocus(Qt.FocusReason.PopupFocusReason)

    def choose(self, index):
        if self._committed or not index.isValid() or not (index.flags() & Qt.ItemFlag.ItemIsEnabled):
            return
        if not (index.flags() & Qt.ItemFlag.ItemIsSelectable):
            return
        self._committed = True
        combo, row = self.combo, index.row()
        self.close()
        combo.setCurrentIndex(row)
        if isValid(combo):
            combo.activated.emit(row)
            combo.textActivated.emit(combo.currentText())

    def eventFilter(self, watched, event):
        if watched is self.view and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.close()
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.choose(self.view.currentIndex())
                return True
        return super().eventFilter(watched, event)

    def hideEvent(self, event):
        self.closed.emit()
        self.deleteLater()
        super().hideEvent(event)
