"""Project workbench primitives shared by file and change views."""
from pathlib import Path, PurePosixPath
import re

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPainterPath, QPalette, QPen, QShortcut, QTextCursor, QTextOption
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton,
    QSizePolicy, QStyledItemDelegate, QStyle, QTreeView, QVBoxLayout, QWidget,
)

from codepulse.desktop.workspace.desktop_file_preview import NumberedCode
from codepulse.desktop.workspace.desktop_diff import ADDED_COLOR, REMOVED_COLOR
from codepulse.desktop.theme.desktop_ui import KeyboardFocusMixin, SectionHeading
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollAreaMixin
from codepulse.desktop.theme.desktop_typography import draw_text_centred, text_font
from codepulse.desktop.workspace.desktop_workspace_data import VIDEO_SUFFIXES
from codepulse.desktop.theme import desktop_theme as theme


class WorkspaceCode(RevealScrollAreaMixin, NumberedCode):
    """Scrollable code with a native gutter; no fixed snippet height."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('workspaceCode')
        self.highlighter.visible_blocks = (0, 0)
        self.setFont(text_font(15, mono=True))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.blockCountChanged.connect(self._sync_lines)
        self.verticalScrollBar().valueChanged.connect(self.refresh_colors)
        self._sync_lines()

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

    def _sync_lines(self, *_):
        self.line_numbers = range(1, self.blockCount() + 1)
        self.gutter_width = max(48, self.fontMetrics().horizontalAdvance('9') * len(str(self.blockCount())) + 24)
        self.setViewportMargins(self.gutter_width, 0, 0, 0)
        self.place_gutter()

    def set_patch(self, patch):
        self.setPlainText(patch)
        numbers, old, new = [], None, None
        for line in patch.split('\n'):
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
            numbers.append(number)
        self.line_numbers = numbers
        digits = len(str(max((number for number in numbers if number is not None), default=1)))
        self.gutter_width = max(48, self.fontMetrics().horizontalAdvance('9') * digits + 24)
        self.setViewportMargins(self.gutter_width, 0, 0, 0)
        self.place_gutter()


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

    def drawBranches(self, painter, rect, index):
        super().drawBranches(painter, rect, index)
        # A QSS branch background suppresses Qt's native disclosure indicator.
        # Draw it separately so hover and selection cannot replace the arrow.
        if rect.isEmpty() or not self.model().hasChildren(index):
            return
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        x = rect.left()+self.indentation()/2 if rtl else rect.right()+1-self.indentation()/2
        y = rect.center().y()+.5
        if self.isExpanded(index):
            points = ((x-4, y-2), (x+4, y-2), (x, y+2))
        else:
            direction = -1 if rtl else 1
            points = ((x-2*direction, y-4), (x+2*direction, y), (x-2*direction, y+4))
        arrow = QPainterPath()
        arrow.moveTo(*points[0])
        for point in points[1:]:
            arrow.lineTo(*point)
        arrow.closeSubpath()
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillPath(arrow, theme.token_color('muted'))
        painter.restore()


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
        font = text_font(14)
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


class WorkbenchChangeDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(0, 42)

    def paint(self, painter, option, index):
        from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        painter.save()
        rect = option.rect.adjusted(4, 2, -4, -2)
        if option.state & (QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('selected' if option.state & QStyle.StateFlag.State_Selected else 'hover'))
            painter.drawRoundedRect(rect, 7, 7)
        path = PurePosixPath(str(index.data() or '').replace('\\', '/'))
        _, added, removed = index.data(Qt.ItemDataRole.UserRole) or ('M', 0, 0)
        kind = file_icon_kind(path)
        paint_icon(painter, kind, theme.token('muted'),
                   QRect(rect.x() + 8, rect.center().y() - 9, 18, 18))
        painter.setFont(text_font(10, mono=True))
        stats = [(f'+{added}', ADDED_COLOR)] if added else []
        if removed:
            stats.append((f' -{removed}', REMOVED_COLOR))
        width = sum(painter.fontMetrics().horizontalAdvance(text) for text, _ in stats)
        x = rect.right() - width - 8
        for text, color in stats:
            span = painter.fontMetrics().horizontalAdvance(text)
            painter.setPen(theme.color(color))
            draw_text_centred(painter, QRect(x, rect.y(), span, rect.height()), text)
            x += span
        painter.setFont(text_font(13, mono=True))
        painter.setPen(theme.token_color('ink'))
        available = max(12, rect.width() - width - 54)
        title = painter.fontMetrics().elidedText(path.name, Qt.TextElideMode.ElideRight, available)
        draw_text_centred(painter, QRect(rect.x() + 36, rect.y(), available, rect.height()), title)
        painter.restore()


class WorkbenchAction(KeyboardFocusMixin, QPushButton):
    """空面板里的一行动作：图标在左、文字在右，整行可点。

    自绘而不是让按钮原生排图标：原生图标与文字固定 4px 间距，QSS 调不动，
    参考稿是 11px。分隔线也画在行底，整列因此只有一条 1px 的接缝。
    """

    HEIGHT = 46
    PAD = 14
    GAP = 11
    GLYPH = 17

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

    # 自绘的行不经过原生样式，悬停/焦点要自己触发重绘。
    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def focusInEvent(self, event):
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self.update()
        super().focusOutEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self.underMouse() or self.isDown() or self.paints_keyboard_focus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color('selected' if self.isDown() else 'hover'))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(0, 1, 0, -1), 7, 7)
            from codepulse.desktop.theme.desktop_ui import draw_hairline
            draw_hairline(painter, 0, self.height() - 1, self.width())
            if self._glyph is not None:
                painter.drawPixmap(QPointF(self.PAD, (self.height() - self.GLYPH) / 2), self._glyph)
            painter.setFont(text_font(14))
            painter.setPen(theme.token_color('ink'))
            left = self.PAD + self.GLYPH + self.GAP
            draw_text_centred(painter, QRectF(left, 0, max(0, self.width() - left - 8), self.height()),
                              self.text())


class WorkbenchBlock(QFrame):
    """动作列：顶边补一条 1px 线，其余分隔线由每行自己画在行底。"""

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            from codepulse.desktop.theme.desktop_ui import draw_hairline
            draw_hairline(painter, 0, 0, self.width())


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
        column.setContentsMargins(0, 0, 0, 0)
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


class CodeFind(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 6, 12, 6)
        self.query = QLineEdit()
        self.query.setPlaceholderText('在当前文件中查找…')
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.find_next)
        row.addWidget(self.query, 1)
        next_button = QPushButton('下一处')
        next_button.clicked.connect(self.find_next)
        row.addWidget(next_button)
        close = QPushButton('关闭')
        close.clicked.connect(self.close_find)
        row.addWidget(close)
        self.hide()
        self.shortcut = QShortcut(QKeySequence.StandardKey.Find, owner)
        self.shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.shortcut.activated.connect(self._activate_shortcut)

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
