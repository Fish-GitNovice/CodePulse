"""Rounded, checked choice menus shared by settings dropdowns."""
from PySide6.QtCore import (QEvent, QPoint, QPointF, QRect, QRectF, QSize,
                            QSortFilterProxyModel, Qt, Signal)
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (QAbstractItemView, QLabel, QListView, QStyle,
                               QStyledItemDelegate, QVBoxLayout)
from shiboken6 import isValid

from . import desktop_theme as theme
from .desktop_popup import POPUP_MARGIN, WhitePopup
from .desktop_tooltip import anchored_position
from .desktop_ui import ui_font


class ContainsFilterProxy(QSortFilterProxyModel):
    """大小写无关的"包含全部关键词"过滤，供可编辑下拉的搜索用。

    原生 `QCompleter` 默认是**前缀**匹配（MatchStartsWith），必须从第一个字符
    对齐才命中——这就是"搜索必须输入全部模型名"的来源。模型 ID 很长且前后缀
    都可能记不全（`qwen3.7-flash` 想只敲 `3.7`），所以这里改成子串匹配，
    多个空格分隔的词还要同时命中（`qwen flash` → `qwen3.7-flash`）。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tokens: tuple[str, ...] = ()

    def set_query(self, text: str) -> None:
        tokens = tuple(part for part in str(text).casefold().split() if part)
        if tokens == self._tokens:
            return
        # Qt 6.9+ 的写法：先声明要改过滤条件，改完再让它失效重算。
        self.beginFilterChange()
        self._tokens = tokens
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)

    def query(self) -> str:
        return " ".join(self._tokens)

    def filterAcceptsRow(self, row, parent):  # noqa: N802 (Qt API)
        if not self._tokens:
            return True
        source = self.sourceModel()
        if source is None:
            return True
        value = str(source.data(source.index(row, self.filterKeyColumn(), parent)) or "").casefold()
        return all(token in value for token in self._tokens)


class ChoiceDelegate(QStyledItemDelegate):
    HEIGHT = 34

    def __init__(self, combo, parent, source_row=None):
        super().__init__(parent)
        self.combo = combo
        # 过滤后的行号不是 combo 里的下标：勾选标记要按**源模型**的行号判断，
        # 否则搜索时"当前使用"的勾会跳到别的行上。
        self.source_row = source_row or (lambda index: index.row())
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
        chosen = self.source_row(index) == self.combo.currentIndex()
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
    """下拉列表弹层。

    **可编辑下拉（如模型 ID 选择）把它当搜索框用**：弹层打开时焦点留在输入框里，
    输入的内容实时过滤列表（子串匹配，见 :class:`ContainsFilterProxy`），
    ↑↓ 选行、Enter 落定、Esc 放弃。不可编辑下拉保持原来的行为——焦点在列表上，
    由 `QListView` 自己处理键盘。
    """

    closed = Signal()
    corner_radius = 12
    EMPTY_HINT = "没有匹配的模型"

    def __init__(self, combo):
        super().__init__(combo)
        self.combo = combo
        self._committed = False
        self._line = combo.lineEdit() if combo.isEditable() else None
        # 打开那一刻的模型名：Esc 要能退回去，否则半截搜索词会被当成模型存下去。
        self._restore_text = combo.itemText(combo.currentIndex())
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
        self._proxy = self._build_proxy()
        self.view.setModel(self._proxy if self._proxy is not None else combo.model())
        self.view.setModelColumn(combo.modelColumn())
        self.view.setRootIndex(self._map_root())
        self._delegate = ChoiceDelegate(combo, self.view, self._source_row)
        self.view.setItemDelegate(self._delegate)
        self.view.setSpacing(0)
        self.view.setStyleSheet('QListView { background:transparent; border:0; padding:0; outline:none; }')
        self.view.viewport().setAutoFillBackground(False)
        self.view.installEventFilter(self)
        self.view.clicked.connect(self.choose)
        self.view.activated.connect(self.choose)
        layout.addWidget(self.view)
        self._empty = QLabel(self.EMPTY_HINT)
        self._empty.setObjectName('roundedComboEmpty')
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setFont(ui_font(13, 400))
        theme.style_widget(self._empty, 'color:@muted; background:transparent;')
        self._empty.hide()
        layout.addWidget(self._empty)
        self._fit()
        self.view.setCurrentIndex(self._current_index())
        if self._line is not None:
            self._line.installEventFilter(self)
            self._line.textEdited.connect(self._on_edit)

    # ── 过滤 ──────────────────────────────────────────────

    def _build_proxy(self):
        if self._line is None:
            return None
        proxy = ContainsFilterProxy(self)
        proxy.setSourceModel(self.combo.model())
        proxy.setFilterKeyColumn(self.combo.modelColumn())
        proxy.set_query(self._pending_query())
        return proxy

    def _pending_query(self) -> str:
        """打开弹层时的初始搜索词。

        只有"输入了、但还没落到某个模型上"的文本才算搜索词：字段里显示的就是
        当前模型名时不该把列表缩成一行——那样用户想换个模型反而没得选。
        """
        if self._line is None:
            return ''
        text = self._line.text().strip()
        return '' if not text or text == self._restore_text.strip() else text

    def _map_root(self):
        root = self.combo.rootModelIndex()
        return self._proxy.mapFromSource(root) if self._proxy is not None else root

    def _source_row(self, index) -> int:
        if self._proxy is None:
            return index.row()
        source = self._proxy.mapToSource(index)
        return source.row() if source.isValid() else -1

    def _row_count(self) -> int:
        return self.view.model().rowCount(self.view.rootIndex())

    def _current_index(self):
        """当前模型在（可能被过滤的）列表里的位置；被过滤掉就退到第一行。"""
        combo = self.combo
        column = combo.modelColumn()
        source = combo.model().index(combo.currentIndex(), column, combo.rootModelIndex())
        index = self._proxy.mapFromSource(source) if self._proxy is not None else source
        if index.isValid():
            return index
        first = self.view.model().index(0, column, self.view.rootIndex())
        return first if first.isValid() else index

    def _on_edit(self, text):
        if self._proxy is None:
            return
        self._proxy.set_query(text)
        self._sync_rows()
        first = self.view.model().index(0, self.combo.modelColumn(), self.view.rootIndex())
        if first.isValid():
            self.view.setCurrentIndex(first)
            self.view.scrollTo(first)

    def _sync_rows(self):
        rows = self._row_count()
        self.view.setVisible(rows > 0)
        self._empty.setVisible(rows == 0)
        self._fit(rows)
        if self.isVisible():
            self._place()

    def _fit(self, rows=None):
        rows = self._row_count() if rows is None else rows
        # 过滤到空时留一行的高度给"没有匹配"的提示，弹层不会缩成一条缝。
        height = min(max(rows, 1), 8)*ChoiceDelegate.HEIGHT+2*(POPUP_MARGIN+6)
        width = max(146, self.combo.width()+2*POPUP_MARGIN, min(480, self._delegate.text_width+74))
        screen = self.combo.screen()
        if screen is not None:
            height = min(height, screen.availableGeometry().height()-24)
            width = min(width, screen.availableGeometry().width()-16)
        self.resize(width, height)

    # ── 定位与交互 ────────────────────────────────────────

    def _place(self):
        combo = self.combo
        anchor = QRect(combo.mapToGlobal(QPoint(-POPUP_MARGIN, 0)), combo.size())
        bounds = combo.screen().availableGeometry() if combo.screen() is not None else None
        position = anchored_position(self.size(), anchor, 'below', gap=-POPUP_MARGIN+3, bounds=bounds, align='start')
        if bounds is not None and position.y()+self.height() > bounds.bottom()-POPUP_MARGIN:
            position = anchored_position(self.size(), anchor, 'above', gap=-POPUP_MARGIN+3, bounds=bounds, align='start')
        self.move(position)

    def open_at_combo(self):
        self._place()
        self.show()
        self.view.scrollTo(self.view.currentIndex())
        if self._line is not None:
            # 焦点留在输入框：继续打字就是搜索，不是让列表按首字母跳行。
            self._line.setFocus(Qt.FocusReason.PopupFocusReason)
            self._line.selectAll()
        else:
            self.view.setFocus(Qt.FocusReason.PopupFocusReason)

    def choose(self, index):
        if self._committed or not index.isValid() or not (index.flags() & Qt.ItemFlag.ItemIsEnabled):
            return
        if not (index.flags() & Qt.ItemFlag.ItemIsSelectable):
            return
        row = self._source_row(index)
        if row < 0:
            return
        self._committed = True
        combo = self.combo
        self.close()
        combo.setCurrentIndex(row)
        if isValid(combo):
            combo.activated.emit(row)
            combo.textActivated.emit(combo.currentText())

    def _step(self, forward: bool):
        model = self.view.model()
        rows = model.rowCount(self.view.rootIndex())
        row = self.view.currentIndex().row()
        row = (0 if forward else rows-1) if row < 0 else row + (1 if forward else -1)
        while 0 <= row < rows:
            index = model.index(row, self.combo.modelColumn())
            if index.flags() & Qt.ItemFlag.ItemIsEnabled:
                self.view.setCurrentIndex(index)
                self.view.scrollTo(index)
                return
            row += 1 if forward else -1

    def _restore(self):
        line = self._line
        if line is not None and isValid(line):
            self.combo.setEditText(self._restore_text)
        self.close()

    def eventFilter(self, watched, event):
        if watched is self.view and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.close()
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.choose(self.view.currentIndex())
                return True
        # 搜索时焦点在输入框里，方向键/回车/Esc 得从这里转给列表。
        if watched is self._line and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                self._step(key == Qt.Key.Key_Down)
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.choose(self.view.currentIndex())
                return True
            if key == Qt.Key.Key_Escape:
                self._restore()
                return True
        return super().eventFilter(watched, event)

    def hideEvent(self, event):
        self.closed.emit()
        self.deleteLater()
        super().hideEvent(event)
