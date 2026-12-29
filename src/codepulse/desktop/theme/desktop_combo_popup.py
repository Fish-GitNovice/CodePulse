"""Rounded, checked choice menus shared by settings dropdowns."""
import math
import re

from PySide6.QtCore import (QEvent, QPoint, QPointF, QRect, QRectF, QSize,
                            QSortFilterProxyModel, Qt, Signal)
from PySide6.QtGui import QFontMetrics, QPainter, QPen, QPixmap, QTextCharFormat, QTextLayout
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QHBoxLayout, QLabel, QLineEdit, QListView,
                               QStyle, QStyledItemDelegate, QVBoxLayout, QWidget)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, WhitePopup
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_ui import draw_text_centred, enable_item_view_hover, ui_font, visual_centre_shift


class ContainsFilterProxy(QSortFilterProxyModel):
    """大小写无关的"包含全部关键词"过滤，供可编辑下拉的搜索用。

    原生 `QCompleter` 默认是**前缀**匹配（MatchStartsWith），必须从第一个字符
    对齐才命中——这就是"搜索必须输入全部模型名"的来源。模型 ID 很长且前后缀
    都可能记不全（`qwen3.7-flash` 想只敲 `3.7`），所以这里改成子串匹配，
    多个空格分隔的词还要同时命中（`qwen flash` → `qwen3.7-flash`）。
    """

    def __init__(self, parent=None, *, rank_models=False):
        super().__init__(parent)
        self._tokens: tuple[str, ...] = ()
        self._rank_models = rank_models
        self._sort_keys = {}
        if rank_models:
            self.sort(0)

    def set_query(self, text: str) -> None:
        tokens = tuple(part for part in str(text).casefold().split() if part)
        if tokens == self._tokens:
            return
        if self._rank_models:
            self._tokens = tokens
            self._sort_keys.clear()
            # Matching and relevance order must change in one layout update.
            self.invalidate()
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

    def _sort_key(self, text):
        if text in self._sort_keys:
            return self._sort_keys[text]
        value = text.casefold()
        query = self.query()
        relevance = (0 if value == query else 1 if query and value.startswith(query)
                     else 2 if self._tokens and value.startswith(self._tokens[0]) else 3)
        # Numeric segments descend, so 3.10 precedes 3.8 and 72b precedes 7b.
        # Text segments retain their normal order; no catalogue order is mutated.
        natural = tuple((1, tuple(-int(n) for n in (part.split('.') + ['0'] * 8)[:8]))
                        if re.fullmatch(r'\d+(?:\.\d+)*', part) else (0, part)
                        for part in re.split(r'(\d+(?:\.\d+)*)', value))
        result = (relevance, natural, value)
        self._sort_keys[text] = result
        return result

    def lessThan(self, left, right):  # noqa: N802 (Qt API)
        if not self._rank_models:
            return super().lessThan(left, right)
        return self._sort_key(str(left.data() or '')) < self._sort_key(str(right.data() or ''))


class SearchGlyph(QLabel):
    """搜索框左侧的放大镜。

    项目里没有现成的放大镜资源，自绘比引一张灰图更可控：描边颜色跟着主题走，
    深浅主题都不用额外准备两套图。
    """

    SIZE = 14

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(theme.token_color('muted'), 1.3)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            radius = self.SIZE * 0.32
            center = QPointF(self.SIZE * 0.42, self.SIZE * 0.42)
            painter.drawEllipse(center, radius, radius)
            painter.drawLine(QPointF(center.x() + radius*0.75, center.y() + radius*0.75),
                             QPointF(self.SIZE - 1.5, self.SIZE - 1.5))


_HIGHLIGHT_PATTERNS: dict = {}


def _highlight_pattern(query: str):
    """Compile the search-fragment alternation once per query.

    搜索时每敲一个字所有可见行都要重绘：正则的 compile 逐行逐次重跑纯属
    重复劳动。按查询串缓存编译结果（容量封顶，旧查询自然淘汰）。
    """
    pattern = _HIGHLIGHT_PATTERNS.get(query)
    if pattern is None:
        if len(_HIGHLIGHT_PATTERNS) > 16:
            _HIGHLIGHT_PATTERNS.clear()
        pattern = re.compile('|'.join(re.escape(token) for token in query.split()),
                             re.IGNORECASE)
        _HIGHLIGHT_PATTERNS[query] = pattern
    return pattern


class ChoiceDelegate(QStyledItemDelegate):
    HEIGHT = 26
    PAD_LEFT = 10
    ICON = 16
    ICON_GAP = 10
    PAD_RIGHT = 34
    ELIDE_SLACK = 12

    def __init__(self, combo, parent, source_row=None, query=None):
        super().__init__(parent)
        self.combo = combo
        # 过滤后的行号不是 combo 里的下标：勾选标记要按**源模型**的行号判断，
        # 否则搜索时"当前使用"的勾会跳到别的行上。
        self.source_row = source_row or (lambda index: index.row())
        self.query = query or (lambda: '')
        self.refresh_typography()

    def row_chrome_width(self) -> int:
        gutter = (ui_px(self.ICON) + ui_px(self.ICON_GAP)) if self.icon_gutter else 0
        return ui_px(self.PAD_LEFT) + gutter + ui_px(self.PAD_RIGHT) + ui_px(self.ELIDE_SLACK)

    def _icon(self, index) -> QPixmap | None:
        """行首图标（品牌 logo）。没有图标就返回 None，行内不留空位。"""
        data = index.data(Qt.ItemDataRole.DecorationRole)
        return data if isinstance(data, QPixmap) else None

    def refresh_typography(self):
        combo = self.combo
        self.fonts = {False: ui_font(14, 400), True: ui_font(14, 500)}
        self.metrics = {chosen: QFontMetrics(font) for chosen, font in self.fonts.items()}
        self.text_width = max((self.metrics[row == combo.currentIndex()].horizontalAdvance(combo.itemText(row))
                               for row in range(combo.count())), default=0)
        # 只要有任意一行带品牌图标，整列就统一留出图标槽位：否则没有 logo 的
        # 那一行文字会顶到最左边，看起来像是排版错了。
        self.icon_gutter = any(
            isinstance(combo.itemData(row, Qt.ItemDataRole.DecorationRole), QPixmap)
            for row in range(combo.count()))

    def sizeHint(self, option, index):
        role = index.data(Qt.ItemDataRole.AccessibleDescriptionRole)
        if role == 'separator':
            return QSize(100, 8)
        if role == 'group':
            # 组标题只是分隔，比选项矮一截：一眼能看出"下面这组属于谁"，
            # 又不会抢走选项的视觉重量。
            return QSize(100, ui_px(22))
        return QSize(100, ui_px(self.HEIGHT))

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect).adjusted(0, 1, 0, -1)
        role = index.data(Qt.ItemDataRole.AccessibleDescriptionRole)
        if role == 'group':
            painter.setFont(ui_font(13, 500))
            painter.setPen(theme.token_color('faint'))
            draw_text_centred(painter, rect.adjusted(ui_px(12), 2, -ui_px(10), 0), str(index.data() or ''))
            painter.restore()
            return
        if role == 'separator':
            from codepulse.desktop.theme.desktop_ui import draw_hairline
            draw_hairline(painter, rect.left() + ui_px(10), rect.center().y(), rect.right() - ui_px(10),
                          color=theme.token('border'))
            painter.restore()
            return
        chosen = self.source_row(index) == self.combo.currentIndex()
        if self.combo.property('modelCatalogue'):
            # QComboBox retains index 0 even while its edit contains a search
            # fragment or is empty. That is not a committed model selection.
            chosen = chosen and self.combo.currentText() == self.combo.itemText(self.combo.currentIndex())
        active = bool(option.state & (QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_Selected))
        enabled = bool(index.flags() & Qt.ItemFlag.ItemIsEnabled)
        painter.setPen(Qt.PenStyle.NoPen)
        if (chosen or active) and enabled:
            painter.setBrush(theme.token_color('hover' if active else 'sheet_alt'))
            painter.drawRoundedRect(rect, 8, 8)
        if active and enabled and not (option.state & QStyle.StateFlag.State_MouseOver):
            # 键盘高亮态在悬停底色之上加一圈 1px 内描边：纯键盘导航也看得清落点。
            # 内缩由 `paint_outline` 统一吸附到设备像素网格（以前写死 1/2，横竖不等宽）。
            theme.paint_outline(painter, rect, 8, 'border_strong')
        painter.setFont(self.fonts[chosen])
        painter.setPen(theme.token_color('ink' if enabled else 'faint'))
        # 行首图标（品牌 logo）：只要这一列有图标，就统一留槽位（见 icon_gutter），
        # 缺图标的那一行才不会比邻居靠左。
        left = ui_px(self.PAD_LEFT)
        icon_sz = ui_px(self.ICON)
        icon = self._icon(index)
        if icon is not None:
            # drawPixmap 没有 (QRectF, QPixmap) 这个重载，源矩形必须显式给出。
            # 源坐标是设备像素（位图按 dpr 生成），目标矩形是逻辑像素。
            source = QRectF(0, 0, icon.width(), icon.height())
            painter.drawPixmap(QRectF(rect.left() + left, rect.center().y() - icon_sz / 2,
                                      icon_sz, icon_sz), icon, source)
        if icon is not None or self.icon_gutter:
            left += icon_sz + ui_px(self.ICON_GAP)
        area = rect.adjusted(left, 0, -ui_px(self.PAD_RIGHT), 0)
        text = self.metrics[chosen].elidedText(str(index.data() or ''), Qt.TextElideMode.ElideRight,
                                              max(0, int(area.width()) - ui_px(self.ELIDE_SLACK)))
        query = self.query()
        if query and self.combo.property('modelCatalogue'):
            pattern = _highlight_pattern(query)
            if pattern.search(text) is None:
                # 没有命中就别建 QTextLayout 了：搜索过滤后的列表大多行行无高亮。
                draw_text_centred(painter, area, text)
            else:
                layout = QTextLayout(text, self.fonts[chosen])
                formats = []
                for match in pattern.finditer(text):
                    span = QTextLayout.FormatRange()
                    # QTextLayout offsets are UTF-16, whereas regex offsets are
                    # Python codepoints (model IDs may include non-BMP characters).
                    span.start = len(text[:match.start()].encode('utf-16-le')) // 2
                    span.length = len(match.group().encode('utf-16-le')) // 2
                    span.format = QTextCharFormat()
                    span.format.setForeground(theme.token_color('accent'))
                    formats.append(span)
                layout.setFormats(formats)
                layout.beginLayout()
                line = layout.createLine()
                line.setLineWidth(area.width())
                layout.endLayout()
                layout.draw(painter, QPointF(area.left(), area.center().y()-line.height()/2
                                            - visual_centre_shift(self.fonts[chosen])))
        else:
            draw_text_centred(painter, area, text)
        if chosen and enabled:
            # 参考交互里的选中项是一颗绿勾：用 positive 而不是 accent，
            # 深浅主题下都读得出"这就是当前选中的那个"。
            # 组标题是禁用项：即使它恰好是当前行也不该打勾。
            pen = QPen(theme.token_color('positive'), 1.5)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            x, y = rect.right() - ui_px(17), rect.center().y()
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
        self._catalogue = bool(combo.property('modelCatalogue'))
        self._committed = False
        self._line = combo.lineEdit() if combo.isEditable() else None
        if self._line is not None:
            self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        # 不可编辑的下拉（供应商选择器）同样要能搜：弹层自带输入框。
        # 它和可编辑下拉的输入框是两回事——后者就是模型 ID 输入框本身，
        # 前者只负责过滤，改它不影响下拉的当前选择。
        self._search = None if self._line is not None else self._build_search(combo)
        # 打开那一刻的模型名：Esc 要能退回去，否则半截搜索词会被当成模型存下去。
        self._restore_text = combo.itemText(combo.currentIndex())
        self.setObjectName('roundedComboPopup')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*([POPUP_MARGIN+4]*4))
        layout.setSpacing(0)
        self._summary = QLabel(self)
        self._summary.setObjectName('modelSearchSummary')
        self._summary.setFont(ui_font(12, 400))
        set_ui_height(self._summary, 22)
        self._summary.setContentsMargins(8, 0, 8, 0)
        theme.style_widget(self._summary, 'color:@muted; background:transparent; font-size:12px;')
        self._summary.setVisible(self._catalogue or self._search is not None)
        if self._search is not None:
            # 供应商选择器：搜索框在最上面（WorkBuddy 那套交互），统计行垫在下面。
            layout.addWidget(self._search)
        layout.addWidget(self._summary)
        self.view = QListView(self)
        self.view.setObjectName('roundedComboChoices')
        self.view.setFrameShape(QListView.Shape.NoFrame)
        enable_item_view_hover(self.view)
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.view.setUniformItemSizes(self._catalogue)
        self._proxy = self._build_proxy()
        self.view.setModel(self._proxy if self._proxy is not None else combo.model())
        self.view.setModelColumn(combo.modelColumn())
        self.view.setRootIndex(self._map_root())
        self._delegate = ChoiceDelegate(combo, self.view, self._source_row,
                                        self._proxy.query if self._proxy is not None else None)
        self.view.setItemDelegate(self._delegate)
        self.view.setSpacing(0)
        self.view.setStyleSheet('QListView { background:transparent; border:0; padding:0; outline:none; }')
        self.view.viewport().setAutoFillBackground(False)
        self.view.installEventFilter(self)
        self.view.clicked.connect(self.choose)
        self.view.activated.connect(self.choose)
        layout.addWidget(self.view)
        self._empty = QLabel('没有匹配的供应商' if self._search is not None else self.EMPTY_HINT)
        self._empty.setObjectName('roundedComboEmpty')
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setFont(ui_font(13, 400))
        theme.style_widget(self._empty, 'color:@muted; background:transparent; font-size:13px;')
        self._empty.hide()
        layout.addWidget(self._empty)
        self._sync_rows()
        self.view.setCurrentIndex(self._current_index())
        if self._line is not None:
            self._line.installEventFilter(self)
            self._line.textEdited.connect(self._on_edit)
        if self._search is not None:
            self._search.edit.installEventFilter(self)
            self._search.edit.textEdited.connect(self._on_edit)

    # ── 弹层内搜索框 ──────────────────────────────────────

    def _build_search(self, combo) -> QWidget | None:
        """给不可编辑的下拉配一个自带搜索框。

        只有下拉显式声明 `popupSearch` 时才建：普通的协议下拉、模型下拉不需要
        搜索框，多一个输入框反而让人以为能往里打字。
        """
        if not bool(combo.property('popupSearch')):
            return None
        holder = QWidget(self)
        holder.setObjectName('comboPopupSearch')
        box = QVBoxLayout(holder)
        box.setContentsMargins(0, 0, 0, 8)
        box.setSpacing(0)
        row = QWidget(holder)
        row.setObjectName('comboPopupSearchRow')
        line = QHBoxLayout(row)
        line.setContentsMargins(10, 0, 10, 0)
        line.setSpacing(8)
        line.addWidget(SearchGlyph(row))
        edit = QLineEdit(row)
        edit.setObjectName('comboPopupSearchInput')
        edit.setPlaceholderText('搜索')
        edit.setClearButtonEnabled(True)
        line.addWidget(edit, 1)
        theme.style_widget(row, 'QLineEdit { background:@hover; border:1px solid @border;'
                                ' border-radius:9px; padding:7px 10px; font-size:13px; color:@ink; }'
                                ' QLineEdit:focus { border-color:@border_strong; }')
        box.addWidget(row)
        holder.edit = edit
        return holder

    # ── 过滤 ──────────────────────────────────────────────

    def refresh_typography(self):
        super().refresh_typography()
        if hasattr(self, '_delegate'):
            self._sync_rows()

    def _build_proxy(self):
        if self._line is None and self._search is None:
            return None
        proxy = ContainsFilterProxy(self, rank_models=self._catalogue)
        proxy.setSourceModel(self.combo.model())
        proxy.setFilterKeyColumn(self.combo.modelColumn())
        proxy.set_query(self._pending_query())
        return proxy

    def _pending_query(self) -> str:
        """打开弹层时的初始搜索词。

        只有"输入了、但还没落到某个模型上"的文本才算搜索词：字段里显示的就是
        当前模型名时不该把列表缩成一行——那样用户想换个模型反而没得选。
        """
        if self._search is not None:
            return self._search.edit.text().strip()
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
        if self._catalogue and self._proxy is not None and self._proxy.query():
            return self.view.model().index(0, column, self.view.rootIndex())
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
        unit = '供应商' if self._search is not None else '模型'
        self._summary.setText(f'找到 {rows} 个{unit}' if self._proxy is not None and self._proxy.query()
                              else f'共 {rows} 个{unit}')
        self.view.setVisible(rows > 0)
        self._empty.setVisible(rows == 0)
        self._fit(rows)
        if self.isVisible():
            self._place()

    def _fit(self, rows=None):
        rows = self._row_count() if rows is None else rows
        # 过滤到空时留一行的高度给"没有匹配"的提示，弹层不会缩成一条缝。
        list_h = min(max(rows, 1), 8) * ui_px(ChoiceDelegate.HEIGHT)
        # QListView 默认 minimumSizeHint().height() 约 55px；选项只有 1~2 行时
        # 会把弹层撑高并在底部多出一段空白。显式锁住高度才能上下完全对称。
        self.view.setFixedHeight(list_h)
        self._empty.setFixedHeight(ui_px(ChoiceDelegate.HEIGHT))
        height = list_h + 2 * (POPUP_MARGIN + 4)
        if self._catalogue or self._search is not None:
            height += self._summary.height()
        pad_x = 2 * (POPUP_MARGIN + 4)
        width = min(
            ui_px(360),
            max(
                ui_px(122) + 2 * POPUP_MARGIN,
                self.combo.width() + 2 * POPUP_MARGIN,
                math.ceil(self._delegate.text_width) + self._delegate.row_chrome_width() + pad_x,
            ),
        )
        if self._search is not None:
            # 供应商选择器：搜索框 + 品牌图标，弹层要比普通下拉宽一点才排得下。
            height += self._search.sizeHint().height()
            width = max(width, ui_px(300))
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
        if self._search is not None:
            # 焦点留在搜索框：打开就能打字，不用先点一下输入框。
            self._search.edit.setFocus(Qt.FocusReason.PopupFocusReason)
            self._search.edit.selectAll()
        elif self._line is not None:
            # 焦点留在输入框：继续打字就是搜索，不是让列表按首字母跳行。
            self._line.setFocus(Qt.FocusReason.PopupFocusReason)
            if not self._catalogue or not self._pending_query():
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

    def _step(self, forward: bool, count=1):
        model = self.view.model()
        rows = model.rowCount(self.view.rootIndex())
        row = self.view.currentIndex().row()
        row = (0 if forward else rows-1) if row < 0 else row + (1 if forward else -1)
        while 0 <= row < rows:
            index = model.index(row, self.combo.modelColumn())
            if index.flags() & Qt.ItemFlag.ItemIsEnabled and index.flags() & Qt.ItemFlag.ItemIsSelectable:
                self.view.setCurrentIndex(index)
                self.view.scrollTo(index)
                count -= 1
                if count <= 0:
                    return
            row += 1 if forward else -1

    def _restore(self):
        line = self._line
        if line is not None and isValid(line):
            self.combo.setEditText(self._restore_text)
        if self._search is not None:
            self._search.edit.clear()
        self.close()

    def _handle_line_key(self, event) -> bool | None:
        """Handle list navigation/commit/cancel keys while editing `_line`.

        Returns ``True`` if handled, ``False`` if the event must keep propagating
        to `_line` (e.g. manual model-ID submission), or ``None`` if it is a normal
        editing key that belongs to `_line`.
        """
        key = event.key()
        if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            self._step(key == Qt.Key.Key_Down)
            return True
        if self._catalogue and key in (Qt.Key.Key_PageDown, Qt.Key.Key_PageUp):
            self._step(key == Qt.Key.Key_PageDown, max(1, self.view.viewport().height() // ui_px(ChoiceDelegate.HEIGHT) - 1))
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self._catalogue and not self.view.currentIndex().isValid():
                self.close()
                return False  # Keep manual model-ID submission available.
            self.choose(self.view.currentIndex())
            return True
        if key == Qt.Key.Key_Escape:
            self._restore()
            return True
        return None

    def keyPressEvent(self, event):
        # While ComboPopup is Qt's activePopupWidget(), OS keystrokes route to
        # the popup window instead of `self._line` (which lives in the parent dialog).
        line = self._line
        if line is not None and isValid(line):
            handled = self._handle_line_key(event)
            if handled is True:
                event.accept()
                return
            self._forwarding_line_key = True
            try:
                QApplication.sendEvent(line, event)
            finally:
                self._forwarding_line_key = False
            event.accept()
            return
        super().keyPressEvent(event)

    def inputMethodEvent(self, event):
        line = self._line
        if line is not None and isValid(line):
            QApplication.sendEvent(line, event)
            event.accept()
            return
        super().inputMethodEvent(event)

    def eventFilter(self, watched, event):
        if watched is self.view and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.close()
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.choose(self.view.currentIndex())
                return True
        # 搜索时焦点在输入框里，方向键/回车/Esc 得从这里转给列表。
        if (watched is self._line and event.type() == QEvent.Type.KeyPress
                and not getattr(self, '_forwarding_line_key', False)):
            handled = self._handle_line_key(event)
            if handled is not None:
                return handled
        # 弹层自带搜索框：同样的键盘约定。
        if self._search is not None and watched is self._search.edit \
                and event.type() == QEvent.Type.KeyPress:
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
