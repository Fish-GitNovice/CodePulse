"""Project workbench primitives shared by file and change views."""
from pathlib import PurePosixPath
import re

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QStyledItemDelegate, QStyle, QVBoxLayout, QWidget

from .desktop_file_preview import NumberedCode
from .desktop_diff import ADDED_COLOR, REMOVED_COLOR
from .desktop_typography import text_font
from . import desktop_theme as theme


class WorkspaceCode(NumberedCode):
    """Scrollable code with a native gutter; no fixed snippet height."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('workspaceCode')
        self.setFont(text_font(14, mono=True))
        self.blockCountChanged.connect(self._sync_lines)
        self.verticalScrollBar().valueChanged.connect(self.refresh_colors)
        self._sync_lines()

    def refresh_colors(self, *_):
        if self.highlighter.document() is None or getattr(self, '_refreshing_colors', False):
            return
        self._refreshing_colors = True
        try:
            block = self.firstVisibleBlock()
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

    def _sync_lines(self, *_):
        self.line_numbers = range(1, self.blockCount() + 1)
        self.gutter_width = max(48, self.fontMetrics().horizontalAdvance('9') * len(str(self.blockCount())) + 24)
        self.setViewportMargins(self.gutter_width, 0, 0, 0)
        self.gutter.setGeometry(0, 0, self.gutter_width, self.viewport().height())
        self.gutter.update()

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
        self.gutter.setGeometry(0, 0, self.gutter_width, self.viewport().height())
        self.gutter.update()


class WorkbenchChangeDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(0, 44)

    def paint(self, painter, option, index):
        painter.save()
        rect = option.rect.adjusted(2, 2, -2, -2)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('selected'))
            painter.drawRoundedRect(rect, 6, 6)
        path = PurePosixPath(str(index.data() or '').replace('\\', '/'))
        state, added, removed = index.data(Qt.ItemDataRole.UserRole) or ('M', 0, 0)
        painter.setFont(text_font(12))
        painter.setPen(theme.token_color('muted'))
        painter.drawText(QRect(rect.x() + 6, rect.y() + 2, 18, 20), Qt.AlignmentFlag.AlignVCenter, state)
        stats = ((f'+{added}', ADDED_COLOR), (f' −{removed}', REMOVED_COLOR))
        width = sum(painter.fontMetrics().horizontalAdvance(text) for text, _ in stats)
        x = rect.right() - width - 6
        for text, color in stats:
            span = painter.fontMetrics().horizontalAdvance(text)
            painter.setPen(theme.color(color))
            painter.drawText(QRect(x, rect.y() + 2, span, 20), Qt.AlignmentFlag.AlignVCenter, text)
            x += span
        painter.setFont(text_font(13))
        painter.setPen(theme.token_color('ink'))
        available = max(16, rect.width() - width - 37)
        title = painter.fontMetrics().elidedText(path.name, Qt.TextElideMode.ElideMiddle, available)
        painter.drawText(QRect(rect.x() + 24, rect.y() + 2, available, 20), Qt.AlignmentFlag.AlignVCenter, title)
        painter.setFont(text_font(11))
        painter.setPen(theme.token_color('muted'))
        folder = path.parent.as_posix() if path.parent.as_posix() != '.' else '项目根目录'
        folder = painter.fontMetrics().elidedText(folder, Qt.TextElideMode.ElideMiddle, max(16, rect.width() - 30))
        painter.drawText(QRect(rect.x() + 24, rect.y() + 22, rect.width() - 30, 16), Qt.AlignmentFlag.AlignVCenter, folder)
        painter.restore()


class WorkbenchHome(QFrame):
    def __init__(self, owner):
        super().__init__()
        self.setObjectName('workbenchHome')
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 18, 16, 18)
        card = QFrame()
        card.setObjectName('workbenchCard')
        outer.addWidget(card)
        outer.addStretch(1)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(24, 28, 24, 24)
        layout.setSpacing(16)
        eyebrow = QLabel('项目工作台')
        eyebrow.setObjectName('workbenchEyebrow')
        layout.addWidget(eyebrow)
        self.project = QLabel()
        self.project.setWordWrap(True)
        self.project.setObjectName('workbenchProjectTitle')
        layout.addWidget(self.project)
        self.caption = QLabel('查看项目文件、检查本次改动，或把相关代码加入当前对话。')
        self.caption.setWordWrap(True)
        self.caption.setObjectName('workspaceMuted')
        layout.addWidget(self.caption)
        self.open_file = QPushButton('打开文件')
        self.open_file.clicked.connect(owner.choose_files)
        self.open_file.setObjectName('workbenchPrimary')
        self.changes = QPushButton('查看本会话变更')
        self.changes.clicked.connect(owner.show_changes)
        for button in (self.open_file, self.changes):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(36)
            layout.addWidget(button)
        heading = QLabel('项目入口')
        heading.setObjectName('workspaceMuted')
        layout.addWidget(heading)
        self.entries = QVBoxLayout()
        self.entries.setSpacing(4)
        layout.addLayout(self.entries)
        self.owner = owner

    def sync_project(self, root):
        self.project.setText(root.name)
        while self.entries.count():
            child = self.entries.takeAt(0).widget()
            child.deleteLater()
        for name in ('README.md', 'AGENTS.md', 'pyproject.toml', 'package.json', 'pom.xml'):
            path = root / name
            if path.is_file():
                button = QPushButton(name)
                button.setObjectName('workbenchEntry')
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.clicked.connect(lambda checked=False, path=path: self.owner.open_file(path))
                self.entries.addWidget(button)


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
        self.shortcut.activated.connect(self.open)

    def open(self):
        if self.owner.viewer.isHidden() or self.owner.pages.currentWidget() not in (
            self.owner.text, self.owner.document_preview, self.owner.changes_page
        ):
            return
        self.show()
        self.query.setFocus()
        self.query.selectAll()

    def close_find(self):
        self.hide()
        self.owner.active_editor().setFocus()

    def find_next(self):
        text = self.query.text()
        editor = self.owner.active_editor()
        if text and not editor.find(text):
            cursor = editor.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.Start)
            editor.setTextCursor(cursor)
            editor.find(text)
