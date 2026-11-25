"""Project workbench primitives shared by file and change views."""
from pathlib import Path, PurePosixPath
import re

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QKeySequence, QPainter, QPainterPath, QPalette, QPen, QShortcut, QTextCursor, QTextOption
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton,
    QSizePolicy, QStyledItemDelegate, QStyle, QStyleOptionViewItem, QTreeView, QVBoxLayout, QWidget,
)

from codepulse.desktop.workspace.desktop_file_preview import NumberedCode
from codepulse.desktop.workspace.desktop_diff import ADDED_COLOR, REMOVED_COLOR
from codepulse.desktop.theme.desktop_ui import KeyboardFocusMixin, SectionHeading, draw_chevron
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollAreaMixin
from codepulse.desktop.theme.desktop_typography import draw_text_centred, text_font, workspace_mono_font
from codepulse.desktop.workspace.desktop_workspace_data import VIDEO_SUFFIXES
from codepulse.desktop.theme import desktop_theme as theme


class WorkspaceCode(RevealScrollAreaMixin, NumberedCode):
    """Scrollable code with a native gutter; no fixed snippet height."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('workspaceCode')
        self._diff_bands = False
        self.highlighter.visible_blocks = (0, 0)
        self.setFont(workspace_mono_font(15))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.blockCountChanged.connect(self._sync_lines)
        self.verticalScrollBar().valueChanged.connect(self.refresh_colors)
        self._sync_lines()

    def set_diff_bands(self, enabled: bool):
        self._diff_bands = bool(enabled)
        self.document().setDocumentMargin(4.0)
        self.viewport().update()

    def diff_row_band(self, text):
        dark = theme.is_dark()
        added_bg = QColor('#131f17' if dark else '#f3fbf5')
        removed_bg = QColor('#231416' if dark else '#fef3f3')
        hunk_bg = QColor('#1b1b1e' if dark else '#f5f5f7')
        added_bar = QColor(theme.color(ADDED_COLOR))
        added_bar.setAlpha(140 if dark else 120)
        removed_bar = QColor(theme.color(REMOVED_COLOR))
        removed_bar.setAlpha(140 if dark else 120)
        if theme.animation_enabled():
            added_bg.setAlpha(175)
            removed_bg.setAlpha(175)
            hunk_bg.setAlpha(170)
        if text.startswith('@@'):
            return hunk_bg, None
        if text.startswith('+') and not text.startswith('+++ '):
            return added_bg, added_bar
        if text.startswith('-') and not text.startswith('--- '):
            return removed_bg, removed_bar
        return None, None

    def paintEvent(self, event):
        if self._diff_bands:
            vw = float(self.viewport().width())
            clip_top = event.rect().top()
            clip_bottom = event.rect().bottom()
            with QPainter(self.viewport()) as painter:
                block = self.firstVisibleBlock()
                while block.isValid():
                    if block.isVisible():
                        area = self.blockBoundingGeometry(block).translated(self.contentOffset())
                        if area.top() > clip_bottom:
                            break
                        if area.bottom() >= clip_top:
                            fill, _ = self.diff_row_band(block.text())
                            if fill is not None:
                                painter.fillRect(QRectF(0.0, area.top(), vw, area.height()), fill)
                    block = block.next()
        super().paintEvent(event)

    def setPlainText(self, text):
        self._live_resize = False
        self.highlighter.visible_blocks = (0, 0)
        super().setPlainText(text)
        self.refresh_colors()

    def begin_live_resize(self):
        self._live_resize = True
        return True

    def end_live_resize(self):
        if not getattr(self, '_live_resize', False):
            return
        self._live_resize = False
        self.refresh_colors()

    def refresh_colors(self, *_):
        if getattr(self, '_live_resize', False):
            return
        if self.highlighter.document() is None or getattr(self, '_refreshing_colors', False):
            return
        self._refreshing_colors = True
        try:
            block = self.firstVisibleBlock()
            # Allow a little overscan; actual colors are refreshed on scroll.
            first = block.blockNumber()
            count = max(1, self.viewport().height() // max(1, self.fontMetrics().lineSpacing())) + 4
            self.highlighter.visible_blocks = (first, first + count)
            while block.isValid():
                area = self.blockBoundingGeometry(block).translated(self.contentOffset())
                if area.top() > self.viewport().height():
                    break
                if block.userState() != int(theme.is_dark()):
                    self.highlighter.rehighlightBlock(block)
                block = block.next()
        finally:
            self._refreshing_colors = False

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_colors()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'highlighter'):
            self.refresh_colors()
        overlay = getattr(self, '_scrollbar_overlay', None)
        if overlay is not None:
            overlay.sync()

    def _sync_gutter_metrics(self):
        if getattr(self, '_diff_bands', False):
            digits = len(str(max((n for n in self.line_numbers if n is not None), default=1)))
            width = max(36, self.fontMetrics().horizontalAdvance('9') * digits + 18)
        else:
            digits = len(str(max(1, self.blockCount())))
            width = max(48, self.fontMetrics().horizontalAdvance('9') * digits + 24)
        self.gutter_width = width
        if self.viewportMargins().left() != width:
            self.setViewportMargins(width, 0, 0, 0)
        tab_stop = self.fontMetrics().horizontalAdvance(' ') * 4
        if abs(self.tabStopDistance() - tab_stop) > 0.1:
            self.setTabStopDistance(tab_stop)
        self.place_gutter()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, '_diff_bands'):
            self._sync_gutter_metrics()

    def _sync_lines(self, *_):
        self.line_numbers = range(1, self.blockCount() + 1)
        self._sync_gutter_metrics()

    def set_patch(self, patch):
        self.setPlainText(patch)
        lines = patch.split('\n')
        numbers, old, new = [], None, None
        doc = self.document()
        hid_header = False
        for index, line in enumerate(lines):
            hunk = re.match(r'^@@ -(\d+)(?:,\d+)? \+(\d+)', line)
            number = None
            if hunk:
                old, new = int(hunk[1]), int(hunk[2])
            elif old is not None:
                if line.startswith('+'):
                    number, new = new, new + 1
                elif line.startswith('-'):
                    number, old = old, old + 1
                elif line.startswith(' '):
                    number, old, new = new, old + 1, new + 1
            elif self._diff_bands and line.startswith(('--- ', '+++ ', 'diff --git ', 'index ')):
                block = doc.findBlockByNumber(index)
                if block.isValid():
                    block.setVisible(False)
                    hid_header = True
            numbers.append(number)
        if hid_header:
            doc.markContentsDirty(0, doc.characterCount())
        self.line_numbers = numbers
        self._sync_gutter_metrics()


def drop_item_focus_ring(view):
    """去掉文件树 / 搜索结果选中行外面的焦点框。

    那一圈是样式用调色板的 Highlight 色画的；圆角选中底画在上面，四条直边被
    盖住，只剩四个角的蓝色小括号，看着像凭空多了个小方框。Highlight 置成透明
    就整圈消失——选中态本来就由 QSS 的 selected 底色表达。
    """
    palette = view.palette()
    if not palette.color(QPalette.ColorRole.Highlight).alpha():
        return
    palette.setColor(QPalette.ColorRole.Highlight, QColor(0, 0, 0, 0))
    view.setPalette(palette)


class _NoFocusRing:
    """QSS 抛光、换主题都会把调色板刷回默认值，所以这些时机之后要再补一刀。"""

    _PALETTE_EVENTS = (QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.PaletteChange)

    def event(self, event):
        handled = super().event(event)
        if event.type() in self._PALETTE_EVENTS:
            drop_item_focus_ring(self)
        return handled


class WorkspaceTree(_NoFocusRing, RevealScrollAreaMixin, QTreeView):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setDragDropMode(QTreeView.DragDropMode.DragOnly)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self._hover_row_index = None
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)

    def _set_hover_pos(self, pos):
        hovered = self.indexAt(pos)
        next_index = hovered if hovered.isValid() else None
        if next_index != self._hover_row_index:
            self._hover_row_index = next_index
            self.viewport().update()

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.HoverMove:
            self._set_hover_pos(event.position().toPoint())
        elif event.type() == QEvent.Type.HoverLeave:
            if self._hover_row_index is not None:
                self._hover_row_index = None
                self.viewport().update()
        return super().viewportEvent(event)

    def mouseMoveEvent(self, event):
        self._set_hover_pos(event.pos())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hover_row_index is not None:
            self._hover_row_index = None
            self.viewport().update()
        super().leaveEvent(event)

    def drawRow(self, painter, option, index):
        selected = bool(option.state & QStyle.StateFlag.State_Selected) or bool(
            self.selectionModel() and self.selectionModel().isSelected(index)
        )
        hovered = not selected and self._hover_row_index is not None and index == self._hover_row_index
        if selected or hovered:
            row_rect = QRectF(option.rect)
            fill = theme.token_color('selected' if selected else 'hover')
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(row_rect, 3.0, 3.0)
            painter.restore()
        opt = QStyleOptionViewItem(option)
        opt.state &= ~QStyle.StateFlag.State_HasFocus
        super().drawRow(painter, opt, index)

    def drawBranches(self, painter, rect, index):
        if rect.isEmpty() or not self.model().hasChildren(index):
            return
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        x = rect.left() + self.indentation() / 2 if rtl else rect.right() + 1 - self.indentation() / 2
        y = rect.center().y() + 0.5
        selected = bool(self.selectionModel() and self.selectionModel().isSelected(index))
        hovered = self._hover_row_index is not None and index == self._hover_row_index
        draw_chevron(
            painter,
            QPointF(x, y),
            direction='down' if self.isExpanded(index) else ('left' if rtl else 'right'),
            size=3.0,
            color=theme.token('ink_soft' if (selected or hovered) else 'muted'),
        )


class WorkspaceResults(_NoFocusRing, RevealScrollAreaMixin, QListWidget):
    pass


class ArtifactChipDelegate(QStyledItemDelegate):
    """产物的悬停/选中底贴合文件名，空闲时保持透明。"""

    def sizeHint(self, option, index):
        return QSize(0, 32)

    def paint(self, painter, option, index):
        from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        row = option.rect.adjusted(0, 1, 0, -1)
        font = workbench_ui_font(12.5)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        available = max(24, row.width() - 48)
        text = metrics.elidedText(index.data() or '', Qt.TextElideMode.ElideMiddle, available)
        width = min(row.width(), 36 + metrics.horizontalAdvance(text) + 12)
        chip = row.adjusted(0, 0, -round(row.width() - width), 0)
        painter.setPen(Qt.PenStyle.NoPen)
        if option.state & (QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver):
            painter.setBrush(theme.token_color(
                'selected' if option.state & QStyle.StateFlag.State_Selected else 'hover'))
            painter.drawRoundedRect(chip, 8, 8)
        decoration = index.data(Qt.ItemDataRole.DecorationRole)
        path = index.data(Qt.ItemDataRole.UserRole)
        if path is not None:
            paint_icon(painter, file_icon_kind(path), theme.token('muted'),
                       QRect(chip.x() + 8, row.center().y() - 10, 20, 20))
        elif isinstance(decoration, QIcon):
            decoration.paint(painter, QRect(chip.x() + 8, row.center().y() - 10, 20, 20))
        painter.setPen(theme.token_color('ink'))
        draw_text_centred(painter, chip.adjusted(36, 0, -12, 0), text)
        painter.restore()


def workbench_ui_font(size=12.5, weight=QFont.Weight.Normal):
    font = text_font(size)
    font.setFamilies(['Segoe UI', 'Microsoft YaHei UI', 'PingFang SC', 'Resource Han Rounded CN'])
    font.setWeight(weight)
    return font


class WorkbenchChangeDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(0, 30)

    def paint(self, painter, option, index):
        from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        painter.save()
        rect = QRectF(option.rect).adjusted(6.0, 1.0, -6.0, -1.0)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected or hovered:
            theme.paint_surface(
                painter,
                rect,
                6.0,
                fill=theme.token_color('selected' if selected else 'hover'),
            )
        path = PurePosixPath(str(index.data() or '').replace('\\', '/'))
        status, _, _ = index.data(Qt.ItemDataRole.UserRole) or ('M', 0, 0)
        kind = file_icon_kind(path)
        paint_icon(painter, kind, theme.token('ink_soft' if selected else 'muted'),
                   QRect(round(rect.x()) + 8, round(rect.center().y()) - 8, 15, 15))
        badge_w = 14
        painter.setFont(workbench_ui_font(10))
        badge_color = QColor(theme.token_color('muted'))
        badge_color.setAlpha(185 if selected else 140)
        painter.setPen(badge_color)
        draw_text_centred(painter, QRectF(rect.right() - badge_w - 6, rect.y(), badge_w, rect.height()),
                          str(status or 'M'), Qt.AlignmentFlag.AlignCenter)
        painter.setFont(workbench_ui_font(12.5))
        painter.setPen(theme.token_color('ink' if selected else 'ink_soft'))
        available = max(12, int(rect.width() - badge_w - 38))
        title = painter.fontMetrics().elidedText(path.name, Qt.TextElideMode.ElideRight, available)
        draw_text_centred(painter, QRectF(rect.x() + 29, rect.y(), available, rect.height()), title)
        painter.restore()


class WorkbenchAction(KeyboardFocusMixin, QPushButton):
    """空面板里的一行动作：图标微卡在左、动作名称在右，整行可点。"""

    HEIGHT = 46
    PAD = 14
    TILE = 28
    GAP = 12
    GLYPH = 15

    def __init__(self, label, kind, pixmap_factory, parent=None):
        super().__init__(label, parent)
        self.setObjectName('workbenchAction')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(self.HEIGHT)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(label)
        self.kind = kind
        self._factory = pixmap_factory
        self._glyph = None
        self.sync_theme()

    def sync_theme(self):
        self._glyph = self._factory(self.kind)
        self.update()

    def _is_active(self):
        return self.underMouse() or self.isDown() or self.paints_keyboard_focus()

    def _repaint_row(self):
        self.update()
        parent = self.parentWidget()
        if parent is not None:
            parent.update()

    # 自绘的行不经过原生样式，悬停/焦点要自己触发重绘并同步父卡片隐藏相邻分隔线。
    def enterEvent(self, event):
        self._repaint_row()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._repaint_row()
        super().leaveEvent(event)

    def focusInEvent(self, event):
        self._repaint_row()
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self._repaint_row()
        super().focusOutEvent(event)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        self._repaint_row()

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._repaint_row()

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon

        active = self._is_active()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if active:
                pill = QRectF(self.rect()).adjusted(6, 3, -6, -3)
                pill_fill = theme.token_color('selected' if self.isDown() else 'hover')
                theme.paint_surface(painter, pill, 8, fill=pill_fill)
            tile = QRectF(self.PAD, (self.height() - self.TILE) / 2, self.TILE, self.TILE)
            if theme.animation_enabled():
                tile_fill = QColor(theme.token_color('table_header' if active else 'wash'))
                tile_fill.setAlpha(210 if active else 155)
            elif theme.is_dark():
                tile_fill = QColor(theme.token_color('composer_hover' if active else 'hover'))
                tile_fill.setAlpha(220 if active else 170)
            else:
                tile_fill = QColor(theme.token_color('sheet' if active else 'field'))
            tile_border = QColor(theme.token_color('border'))
            tile_border.setAlpha(175 if active else 115)
            theme.paint_surface(painter, tile, 7, fill=tile_fill, border=tile_border)
            glyph_inset = (self.TILE - self.GLYPH) / 2
            icon_rect = QRectF(
                tile.x() + glyph_inset, tile.y() + glyph_inset, self.GLYPH, self.GLYPH
            )
            paint_icon(painter, self.kind, theme.token('ink' if active else 'ink_soft'), icon_rect)
            painter.setFont(workbench_ui_font(13))
            painter.setPen(theme.token_color('ink'))
            left = self.PAD + self.TILE + self.GAP
            draw_text_centred(
                painter,
                QRectF(left, 0, max(0, self.width() - left - self.PAD), self.height()),
                self.text(),
            )


class WorkbenchBlock(QFrame):
    """空面板动作卡片容器：圆角纸面 + 行间内缩极细分隔线（悬停时自动避让）。"""

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if theme.animation_enabled():
                card_fill = theme.token_color('table_bg')
            elif theme.is_dark():
                card_fill = theme.token_color('field')
            else:
                card_fill = theme.token_color('sheet')
            theme.paint_surface(painter, QRectF(self.rect()), 12, fill=card_fill, border='border')
            actions = [child for child in self.findChildren(WorkbenchAction) if child.isVisible()]
            if len(actions) < 2:
                return
            ratio = painter.device().devicePixelRatioF() or 1.0
            line_h = 1.0 / ratio
            divider = QColor(theme.token_color('border'))
            divider.setAlpha(110 if theme.is_dark() else 155)
            left = WorkbenchAction.PAD + WorkbenchAction.TILE + WorkbenchAction.GAP
            right = max(left, self.width() - 16)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            for first, second in zip(actions, actions[1:]):
                if first._is_active() or second._is_active():
                    continue
                mid_y = (first.geometry().bottom() + 1 + second.geometry().top()) / 2
                y = round(mid_y * ratio) / ratio
                painter.fillRect(QRectF(left, y, right - left, line_h), divider)


class WorkbenchHome(QFrame):
    """空面板：项目动作居中一列，上下留白对称，不再有标题和文件入口。"""

    ACTIONS = (
        ('browser', '打开浏览器', 'open_in_browser'),
        ('folder', '查看工作空间', 'reveal_workspace'),
        ('history', '查看变更', 'show_changes'),
        ('terminal', '打开终端', 'open_terminal'),
    )
    WIDTH = 320

    def __init__(self, owner, pixmap_factory):
        super().__init__()
        self.setObjectName('workbenchHome')
        self.owner = owner
        outer = QVBoxLayout(self)
        self.outer = outer
        outer.setContentsMargins(24, 28, 24, 28)
        outer.setSpacing(0)
        outer.addStretch(1)
        self.block = WorkbenchBlock()
        self.block.setObjectName('workbenchActions')
        column = QVBoxLayout(self.block)
        column.setContentsMargins(0, 5, 0, 5)
        column.setSpacing(0)
        self.actions = []
        for kind, label, method in self.ACTIONS:
            row = WorkbenchAction(label, kind, pixmap_factory)
            row.clicked.connect(getattr(owner, method))
            column.addWidget(row)
            self.actions.append(row)
        outer.addWidget(self.block, 0, Qt.AlignmentFlag.AlignHCenter)
        self.artifact_section = QWidget()
        artifacts = QVBoxLayout(self.artifact_section)
        artifacts.setContentsMargins(0, 20, 0, 0)
        artifacts.setSpacing(8)
        self.artifact_heading = SectionHeading()
        self.artifact_heading.setObjectName('workbenchArtifactHeading')
        self.artifact_heading.setChecked(True)
        self.artifact_heading.toggled.connect(self._toggle_artifacts)
        artifacts.addWidget(self.artifact_heading, 0, Qt.AlignmentFlag.AlignLeft)
        self.artifact_list = WorkspaceResults()
        self.artifact_list.setObjectName('workbenchArtifacts')
        self.artifact_list.setFrameShape(QFrame.Shape.NoFrame)
        self.artifact_list.setItemDelegate(ArtifactChipDelegate(self.artifact_list))
        self.artifact_list.setIconSize(QSize(20, 20))
        self.artifact_list.setSpacing(5)
        self.artifact_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.artifact_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.artifact_list.itemClicked.connect(self._open_artifact)
        artifacts.addWidget(self.artifact_list)
        outer.addWidget(self.artifact_section, 0, Qt.AlignmentFlag.AlignHCenter)
        self.artifact_section.hide()
        self.artifact_paths = []
        outer.addStretch(1)

    def _open_artifact(self, item):
        from codepulse.desktop.workspace.desktop_artifacts import open_artifact
        open_artifact(self, item.data(Qt.ItemDataRole.UserRole))

    def _toggle_artifacts(self, expanded):
        self.artifact_list.setVisible(expanded)
        self.artifact_heading.setText(f'产物 ({len(self.artifact_paths)})')

    def set_artifacts(self, paths):
        # 本地已删除的文件不再列出：产物列表反映“现在还能打开的东西”。
        paths = [p for p in dict.fromkeys(paths) if p.is_file()]
        if paths == self.artifact_paths:
            return
        from codepulse.desktop.workspace.desktop_artifacts import artifact_icon, file_size
        from codepulse.desktop.workspace.desktop_workspace import icon
        self.artifact_paths = paths
        self.artifact_list.clear()
        for path in paths:
            item = QListWidgetItem(icon(artifact_icon(path), theme.token('muted'), self.devicePixelRatioF(), 20), path.name)
            item.setSizeHint(QSize(0, 32))
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setToolTip(f'{path} · {file_size(path)}')
            self.artifact_list.addItem(item)
        self.artifact_list.setFixedHeight(min(230, max(40, len(paths) * 42)))
        self.artifact_section.setVisible(bool(paths))
        self._toggle_artifacts(self.artifact_heading.isChecked())
        self._size_columns()

    def _size_columns(self):
        width = max(120, min(520 if self.artifact_paths else self.WIDTH, self.width() - 48))
        self.block.setFixedWidth(width)
        self.artifact_section.setFixedWidth(width)

    def sync_theme(self):
        for row in self.actions:
            row.sync_theme()
        self.artifact_list.viewport().update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 固定列宽而不是靠 sizeHint：行只有文字那么宽，居中会缩成一小团。
        self._size_columns()


class WorkbenchEmptyIllustration(QWidget):
    """Minimalist geometric emblem shared by empty workbench views."""

    def __init__(self, kind='browser', parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setFixedSize(56, 56)

    def paintEvent(self, event):
        dark = theme.is_dark()
        halo = QColor(theme.token_color('ink'))
        halo.setAlpha(11 if dark else 9)
        stroke = QColor(theme.token_color('muted'))
        stroke.setAlpha(185 if dark else 170)

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            center = QPointF(self.width() / 2.0, self.height() / 2.0)

            # Soft borderless circular mist instead of a heavy boxed frame.
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawEllipse(center, 24.0, 24.0)

            pen = QPen(stroke, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)

            if self.kind == 'browser':
                r = 12.5
                painter.drawEllipse(center, r, r)
                painter.drawLine(QPointF(center.x() - r, center.y()), QPointF(center.x() + r, center.y()))
                painter.drawEllipse(QRectF(center.x() - 5.4, center.y() - r, 10.8, r * 2.0))
            else:
                top_node = QPointF(center.x() - 6.5, center.y() - 9.0)
                bot_node = QPointF(center.x() - 6.5, center.y() + 9.0)
                branch_node = QPointF(center.x() + 6.5, center.y() - 3.5)
                painter.drawLine(QPointF(top_node.x(), top_node.y() + 3.0),
                                 QPointF(bot_node.x(), bot_node.y() - 3.0))
                branch = QPainterPath(QPointF(bot_node.x(), bot_node.y() - 3.5))
                branch.cubicTo(
                    QPointF(bot_node.x(), center.y() + 2.0),
                    QPointF(branch_node.x(), center.y() + 2.5),
                    QPointF(branch_node.x(), branch_node.y() + 3.0),
                )
                painter.drawPath(branch)
                for node in (top_node, bot_node, branch_node):
                    painter.drawEllipse(node, 3.0, 3.0)


class CodeFind(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setObjectName('workspaceFindBar')
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 6, 12, 6)
        row.setSpacing(6)
        self.query = QLineEdit()
        self.query.setObjectName('workspaceFindQuery')
        self.query.setPlaceholderText('在当前文件中查找…')
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.find_next)
        row.addWidget(self.query, 1)
        next_button = QPushButton('下一处')
        next_button.setObjectName('workspaceFindNext')
        next_button.setCursor(Qt.CursorShape.PointingHandCursor)
        next_button.clicked.connect(self.find_next)
        row.addWidget(next_button)
        close = QPushButton()
        close.setObjectName('workspaceFindClose')
        close.setProperty('workspaceIcon', 'close')
        close.setFixedSize(26, 26)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setToolTip('关闭查找 · Esc')
        close.setAccessibleName('关闭查找')
        close.clicked.connect(self.close_find)
        row.addWidget(close)
        self.hide()
        self.shortcut = QShortcut(QKeySequence.StandardKey.Find, owner)
        self.shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.shortcut.activated.connect(self._activate_shortcut)

    def paintEvent(self, event):
        from codepulse.desktop.theme.desktop_ui import draw_hairline
        with QPainter(self) as painter:
            color = QColor(theme.token_color('sidebar_border'))
            color.setAlpha(175 if theme.is_dark() else 190)
            draw_hairline(painter, 0, self.height() - 1, self.width(), color=color)

    def _activate_shortcut(self):
        owner = self.owner
        if not owner.viewer.isHidden() and owner.pages.currentWidget() is getattr(owner, 'workspace_page', None):
            owner.workspace_page.find()
            return
        self.open()

    def open(self):
        owner = self.owner
        page = owner.pages.currentWidget()
        if page is getattr(owner, '_html_preview_page', None):
            # 网页预览里选不中文字（渲染结果不是文本）：切到「代码」再搜，
            # 命中高亮才看得见。否则这个按钮点了什么都不会发生。
            owner.view_modes.setCurrentIndex(1)
            page = owner.pages.currentWidget()
        if owner.viewer.isHidden() or page not in (
            owner.text, owner.document_preview, owner.document_text, owner.changes_page
        ):
            return
        self.show()
        self.query.setFocus()
        self.query.selectAll()

    def close_find(self):
        self.hide()
        editor = self.owner.active_editor()
        if editor is not None:
            editor.setFocus()

    def find_next(self):
        text = self.query.text()
        editor = self.owner.active_editor()
        if editor is None:
            return
        if text and not editor.find(text):
            cursor = editor.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.Start)
            editor.setTextCursor(cursor)
            editor.find(text)


from codepulse.desktop.workspace.desktop_workspace_browser import WorkspaceBrowser
from codepulse.desktop.workspace.desktop_workspace_terminal import WorkspaceTerminal
