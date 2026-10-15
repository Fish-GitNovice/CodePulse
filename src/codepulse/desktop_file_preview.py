"""A compact, read-only source viewer for files opened from the desktop dock."""
from __future__ import annotations

import keyword
from pathlib import Path

from PySide6.QtCore import QPointF, QRect, QSignalBlocker, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QPlainTextEdit, QPushButton, QTabBar, QVBoxLayout, QWidget,
)

from .desktop_typography import text_font


class PythonHighlighter(QSyntaxHighlighter):
    """Highlight Python without changing the text or its copy behavior."""

    def __init__(self, document):
        super().__init__(document)
        self.string = QTextCharFormat()
        self.string.setForeground(QColor("#c41d18"))
        self.comment = QTextCharFormat()
        self.comment.setForeground(QColor("#68758a"))
        self.word = QTextCharFormat()
        self.word.setForeground(QColor("#8246af"))
        self.number = QTextCharFormat()
        self.number.setForeground(QColor("#aa3a0a"))

    def highlightBlock(self, text: str) -> None:
        import re

        # Carry triple-quoted strings across blocks. The reference file starts
        # with a docstring, so most of the first viewport is string colored.
        index = 0
        protected: list[tuple[int, int]] = []
        quote = ('"""', "'''")[self.previousBlockState() - 1] if self.previousBlockState() in (1, 2) else None
        while index < len(text):
            if quote is not None:
                end = text.find(quote, index)
                if end < 0:
                    self.setFormat(index, len(text) - index, self.string)
                    self.setCurrentBlockState(1 if quote == '"""' else 2)
                    return
                self.setFormat(index, end + 3 - index, self.string)
                protected.append((index, end + 3))
                index = end + 3
                quote = None
                continue
            match = re.search(r'("""|\'\'\'|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|#.*$)', text[index:])
            if match is None:
                break
            start = index + match.start()
            token = match.group()
            if token in ('"""', "'''"):
                self.setFormat(start, 3, self.string)
                quote = token
                index = start + 3
                continue
            self.setFormat(start, len(token), self.comment if token.startswith("#") else self.string)
            protected.append((start, start + len(token)))
            index = start + len(token)
        if quote is not None:
            self.setFormat(index, len(text) - index, self.string)
            self.setCurrentBlockState(1 if quote == '"""' else 2)
            return
        for match in re.finditer(r"\b[A-Za-z_][A-Za-z_0-9]*\b|\b\d+(?:\.\d+)?\b", text):
            if any(start < match.end() and match.start() < end for start, end in protected):
                continue
            token = match.group()
            if keyword.iskeyword(token):
                self.setFormat(match.start(), len(token), self.word)
            elif token[0].isdigit():
                self.setFormat(match.start(), len(token), self.number)


class LineNumberArea(QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor

    def sizeHint(self):
        return QSize(self.editor.line_number_width(), 0)

    def paintEvent(self, event):
        self.editor.paint_line_numbers(event)


class SourceEditor(QPlainTextEdit):
    def __init__(self, content: str, parent=None):
        super().__init__(parent)
        self.setObjectName("sourceEditor")
        self.setReadOnly(True)
        self.setFont(text_font(19, mono=True))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(
            "QPlainTextEdit#sourceEditor { background: #fff; color: #202124;"
            " border: 0; selection-background-color: #cde3ff; }"
        )
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setPlainText(content)
        self.number_area = LineNumberArea(self)
        self.blockCountChanged.connect(self.update_line_number_width)
        self.updateRequest.connect(self.update_line_number_area)
        self.update_line_number_width()

    def line_number_width(self):
        return 83

    def update_line_number_width(self, *_):
        self.setViewportMargins(self.line_number_width(), 0, 0, 0)

    def update_line_number_area(self, rect, dy):
        if dy:
            self.number_area.scroll(0, dy)
        else:
            self.number_area.update(0, rect.y(), self.number_area.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self.update_line_number_width()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.number_area.setGeometry(QRect(0, 0, self.line_number_width(), self.contentsRect().height()))

    def paint_line_numbers(self, event):
        painter = QPainter(self.number_area)
        painter.fillRect(event.rect(), QColor("#ffffff"))
        block = self.firstVisibleBlock()
        number = block.blockNumber()
        top = self.blockBoundingGeometry(block).translated(self.contentOffset()).top()
        while block.isValid() and top <= event.rect().bottom():
            height = self.blockBoundingRect(block).height()
            if block.isVisible() and top + height >= event.rect().top():
                painter.setPen(QColor("#596b81"))
                painter.setFont(text_font(17, mono=True))
                painter.drawText(0, int(top), 54,
                                 self.fontMetrics().height(), Qt.AlignmentFlag.AlignRight,
                                 str(number + 1))
            block = block.next()
            number += 1
            top += height


class SourceMinimap(QWidget):
    def __init__(self, editor: SourceEditor, parent=None):
        super().__init__(parent)
        self.editor = editor
        self.lines: list[str] = []
        self.setFixedWidth(43)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        editor.verticalScrollBar().valueChanged.connect(self.update)

    def set_source(self, content: str):
        self.lines = content.splitlines()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        lines = self.lines
        if not lines:
            return
        step = min(3.4, self.height() / max(len(lines), 1))
        stride = max(1, len(lines) // max(1, self.height()))
        for index in range(0, len(lines), stride):
            line = lines[index]
            if not line.strip():
                continue
            painter.setPen(QColor("#ca554e" if line.lstrip().startswith(("#", '"', "'")) else "#a0a4b5"))
            width = min(35, max(4, len(line.strip()) // 2))
            painter.drawLine(2, int(index * step), width, int(index * step))
        bar = self.editor.verticalScrollBar()
        fraction = bar.value() / max(1, bar.maximum() + bar.pageStep())
        view_fraction = bar.pageStep() / max(1, bar.maximum() + bar.pageStep())
        painter.fillRect(QRect(0, int(self.height() * fraction), self.width(),
                               max(15, int(self.height() * view_fraction))), QColor(100, 128, 164, 38))

    def mousePressEvent(self, event):
        self._jump(event.position().y())

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._jump(event.position().y())

    def _jump(self, y):
        bar = self.editor.verticalScrollBar()
        bar.setValue(round(max(0, min(1, y / max(1, self.height()))) * bar.maximum()))


class FilePreviewDialog(QDialog):
    """Native light window with tabs, actions, source gutter and minimap."""

    def __init__(self, path: Path, content: str, parent=None):
        super().__init__(parent)
        self.setObjectName("filePreviewDialog")
        # Keep this as a transient dialog of the desktop window. A plain
        # child Window can open behind the frameless main window on Windows.
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.WindowMinMaxButtonsHint | Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle(path.name)
        self.setMinimumSize(360, 320)
        screen = QApplication.primaryScreen()
        height = min(1100, screen.availableGeometry().height() - 80) if screen else 800
        self.resize(542, max(520, height))
        self.setStyleSheet(
            "QDialog#filePreviewDialog, QWidget#previewBody { background: white; }"
            "QFrame#previewTabs, QFrame#previewToolbar { background: white; border-bottom: 1px solid #ececec; }"
            "QTabBar::tab { background: #f2f2f2; color: #111; border: 0; border-radius: 12px;"
            " min-width: 180px; max-width: 300px; height: 43px; padding: 0 14px; margin: 0 3px; font-size: 17px; }"
            "QTabBar::tab:selected { background: #f2f2f2; font-weight: 600; }"
            "QPushButton { border: 0; border-radius: 7px; background: transparent; color: #4d4f52; font-size: 23px; }"
            "QPushButton:hover { background: #f2f2f2; }"
            "QPushButton:pressed { background: #e5e7e9; }"
        )
        self.paths: list[Path] = []
        self.highlighter: PythonHighlighter | None = None
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        tabs_frame = QFrame()
        tabs_frame.setObjectName("previewTabs")
        tabs_frame.setFixedHeight(82)
        tabs_row = QHBoxLayout(tabs_frame)
        tabs_row.setContentsMargins(23, 8, 18, 8)
        tabs_row.setSpacing(9)
        self.tabs = QTabBar()
        self.tabs.setTabsClosable(False)
        self.tabs.setExpanding(False)
        self.tabs.currentChanged.connect(self._show_tab)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        tabs_row.addWidget(self.tabs, 1)
        tabs_row.addWidget(self._action("add", "打开另一个文件", self._pick_file), 0)
        tabs_row.addWidget(self._action("expand", "最大化或还原", self._toggle_maximized), 0)
        self.split_button = self._action("split", "显示或隐藏右侧缩略导航", self._toggle_minimap)
        tabs_row.addWidget(self.split_button, 0)
        root.addWidget(tabs_frame)

        toolbar = QFrame()
        toolbar.setObjectName("previewToolbar")
        toolbar.setFixedHeight(76)
        tools = QHBoxLayout(toolbar)
        tools.setContentsMargins(40, 0, 23, 0)
        tools.setSpacing(14)
        self.title = QLabel()
        self.title.setStyleSheet("color: #111; font-size: 19px; font-weight: 600; border: 0;")
        tools.addWidget(self.title, 1)
        tools.addWidget(self._action("share", "复制文件路径", self._copy_path))
        tools.addWidget(self._action("copy", "复制文件内容", self._copy_content))
        tools.addWidget(self._action("folder", "在文件管理器中显示", self._show_in_folder))
        root.addWidget(toolbar)

        body = QWidget()
        body.setObjectName("previewBody")
        body_row = QHBoxLayout(body)
        body_row.setContentsMargins(8, 24, 8, 10)
        body_row.setSpacing(0)
        self.editor = SourceEditor(content)
        body_row.addWidget(self.editor, 1)
        self.minimap = SourceMinimap(self.editor)
        body_row.addWidget(self.minimap)
        root.addWidget(body, 1)
        self._add_tab(path, content)

    def _action(self, icon: str, tooltip: str, callback):
        button = QPushButton()
        button.setIcon(self._icon(icon))
        button.setIconSize(QSize(23, 23))
        button.setToolTip(tooltip)
        button.setAccessibleName(tooltip)
        button.setFixedSize(39, 39)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(callback)
        return button

    @staticmethod
    def _icon(kind: str) -> QIcon:
        pixmap = QPixmap(28, 28)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#50545a"), 2, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        if kind == "add":
            painter.drawLine(14, 5, 14, 23)
            painter.drawLine(5, 14, 23, 14)
        elif kind == "expand":
            painter.drawLine(6, 21, 20, 7)
            painter.drawLine(14, 7, 20, 7)
            painter.drawLine(20, 7, 20, 13)
            painter.drawLine(6, 15, 6, 21)
            painter.drawLine(6, 21, 12, 21)
        elif kind == "split":
            painter.drawRoundedRect(3, 5, 22, 18, 5, 5)
            painter.drawLine(19, 6, 19, 22)
        elif kind == "share":
            painter.drawLine(5, 21, 5, 15)
            curve = QPainterPath(QPointF(5, 15))
            curve.cubicTo(QPointF(8, 8), QPointF(17, 9), QPointF(21, 9))
            painter.drawPath(curve)
            painter.drawLine(16, 4, 22, 9)
            painter.drawLine(22, 9, 17, 15)
        elif kind == "copy":
            painter.drawArc(4, 7, 20, 15, 0, 180 * 16)
            painter.drawLine(4, 14, 4, 20)
            painter.drawLine(24, 14, 24, 20)
            painter.drawLine(14, 12, 14, 24)
            painter.drawLine(10, 16, 14, 12)
            painter.drawLine(14, 12, 18, 16)
        elif kind == "folder":
            painter.drawLine(3, 9, 3, 22)
            painter.drawLine(3, 22, 24, 22)
            painter.drawLine(24, 22, 24, 10)
            painter.drawLine(24, 10, 12, 10)
            painter.drawLine(12, 10, 9, 7)
            painter.drawLine(9, 7, 3, 7)
            painter.drawLine(3, 7, 3, 9)
        painter.end()
        return QIcon(pixmap)

    def _add_tab(self, path: Path, content: str):
        self.paths.append(path)
        with QSignalBlocker(self.tabs):
            index = self.tabs.addTab(path.name)
            self.tabs.setTabIcon(index, self._file_icon())
            close = QPushButton("×")
            close.setFixedSize(22, 22)
            close.setToolTip("关闭标签")
            close.setStyleSheet("QPushButton { color: #777; font-size: 22px; } QPushButton:hover { color: #222; background: #e4e4e4; }")
            close.clicked.connect(lambda _checked=False, widget=close: self._close_tab(self.tabs.tabAt(widget.mapTo(self.tabs, widget.rect().center()))))
            self.tabs.setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
            self.tabs.setTabData(index, content)
            self.tabs.setCurrentIndex(index)
        self._show_tab(index)

    @staticmethod
    def _file_icon() -> QIcon:
        pixmap = QPixmap(22, 22)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#7294ff"))
        painter.drawRoundedRect(2, 2, 18, 18, 4, 4)
        painter.setPen(QPen(QColor("#ffffff"), 1.5))
        painter.drawLine(8, 7, 6, 11)
        painter.drawLine(6, 11, 9, 15)
        painter.drawLine(12, 15, 16, 15)
        painter.end()
        return QIcon(pixmap)

    def _show_tab(self, index: int):
        if index < 0 or index >= len(self.paths):
            return
        path = self.paths[index]
        self.title.setText(path.name)
        self.setWindowTitle(path.name)
        if self.highlighter is not None:
            self.highlighter.setDocument(None)
            self.highlighter.deleteLater()
            self.highlighter = None
        content = self.tabs.tabData(index) or ""
        self.editor.setPlainText(content)
        if path.suffix.lower() == ".py":
            self.highlighter = PythonHighlighter(self.editor.document())
        else:
            self.highlighter = None
        self.minimap.set_source(content)

    def _close_tab(self, index: int):
        if index < 0 or index >= len(self.paths):
            return
        self.paths.pop(index)
        self.tabs.removeTab(index)
        if not self.paths:
            self.close()

    def _pick_file(self):
        filename, _ = QFileDialog.getOpenFileName(self, "打开文件", str(self.paths[self.tabs.currentIndex()].parent))
        if not filename:
            return
        path = Path(filename)
        try:
            if path.stat().st_size > 1_000_000:
                raise ValueError("文件超过 1 MB，暂不预览")
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError) as exc:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "无法预览文件", str(exc))
            return
        if path in self.paths:
            self.tabs.setCurrentIndex(self.paths.index(path))
        else:
            self._add_tab(path, content)

    def _toggle_maximized(self):
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def _toggle_minimap(self):
        self.minimap.setVisible(not self.minimap.isVisible())

    def _copy_path(self):
        QApplication.clipboard().setText(str(self.paths[self.tabs.currentIndex()]))

    def _copy_content(self):
        QApplication.clipboard().setText(self.editor.toPlainText())

    def _show_in_folder(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.paths[self.tabs.currentIndex()].parent)))
