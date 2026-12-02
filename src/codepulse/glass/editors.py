"""Selectable text editors and localized context menus for glass controls."""
from __future__ import annotations

import weakref

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QFontMetricsF, QKeySequence, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, WhitePopup


class TextContextRow(QPushButton):
    def __init__(self, title, shortcut, parent):
        super().__init__(parent)
        self.title, self.shortcut = title, shortcut
        self.setAccessibleName(title)
        typography.set_ui_height(self, 25)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.isEnabled() and (self.underMouse() or self.hasFocus()):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 0.0), 6, 6)
            painter.setFont(typography.text_font(13))
            painter.setPen(theme.token_color("ink" if self.isEnabled() else "faint"))
            typography.draw_text_centred(painter, QRectF(9, 0, self.width() - 18, self.height()), self.title)
            if self.shortcut:
                painter.setFont(ui.mono_font(10.5, 500))
                painter.setPen(theme.token_color("muted" if self.isEnabled() else "faint"))
                typography.draw_text_centred(
                    painter,
                    QRectF(9, 0, self.width() - 18, self.height()),
                    self.shortcut,
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                )


class TextContextPopup(WhitePopup):
    """A compact, readable context menu on the translucent desktop surface."""

    corner_radius = 11

    def __init__(self, owner, actions):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        title_fm = QFontMetricsF(typography.text_font(13))
        short_fm = QFontMetricsF(ui.mono_font(10.5, 500))
        row_widths = [
            title_fm.horizontalAdvance(title)
            + ((typography.ui_px(18) + short_fm.horizontalAdvance(shortcut)) if shortcut else 0.0)
            + typography.ui_px(18)
            for title, shortcut, _cb, _en in actions
        ]
        pad = POPUP_MARGIN + typography.ui_px(5)
        content_w = max(row_widths, default=0.0) + pad * 2
        self.setFixedWidth(min(typography.ui_px(210), max(typography.ui_px(164), round(content_w))))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(2)
        self.rows = []
        for title, shortcut, callback, enabled in actions:
            if self.rows and title in {"剪切", "全选"}:
                layout.addSpacing(2)
                rule = QFrame(self)
                rule.setFixedHeight(1)
                theme.style_widget(rule, "background:@divider; border:none;")
                layout.addWidget(rule)
                layout.addSpacing(2)
            row = TextContextRow(title, shortcut, self)
            row.setEnabled(enabled)
            row.setCursor(Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor)
            row.clicked.connect(lambda _checked=False, action=callback: self._choose(action))
            layout.addWidget(row)
            self.rows.append(row)
        self.adjustSize()

    def _choose(self, action):
        self.close()
        action()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        for shortcut, title in (
            (QKeySequence.StandardKey.Copy, "复制"),
            (QKeySequence.StandardKey.Cut, "剪切"),
            (QKeySequence.StandardKey.Paste, "粘贴"),
            (QKeySequence.StandardKey.SelectAll, "全选"),
            (QKeySequence.StandardKey.Undo, "撤销"),
            (QKeySequence.StandardKey.Redo, "重做"),
        ):
            if event.matches(shortcut):
                row = next((row for row in self.rows if row.title == title and row.isEnabled()), None)
                if row is not None:
                    row.click()
                return
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            enabled = [row for row in self.rows if row.isEnabled()]
            if enabled:
                current = next((i for i, row in enumerate(enabled) if row.hasFocus()), 0)
                enabled[(current + (1 if event.key() == Qt.Key.Key_Down else -1)) % len(enabled)].setFocus()
            return
        super().keyPressEvent(event)


def show_text_context_popup(editor, event, *, link=""):
    """Offer localized text actions without Qt's unreadable native popup."""
    line_edit = isinstance(editor, QLineEdit)
    text = editor.text() if line_edit else editor.toPlainText()
    selected = editor.hasSelectedText() if line_edit else editor.textCursor().hasSelection()
    writable = not editor.isReadOnly()
    actions = []
    if writable:
        actions.extend([
            ("撤销", "Ctrl+Z", editor.undo, editor.isUndoAvailable() if line_edit else editor.document().isUndoAvailable()),
            ("重做", "Ctrl+Y", editor.redo, editor.isRedoAvailable() if line_edit else editor.document().isRedoAvailable()),
            ("剪切", "Ctrl+X", editor.cut, selected),
        ])
    actions.append(("复制", "Ctrl+C", lambda: editor.copy() if selected else QApplication.clipboard().setText(text), bool(text)))
    extra = getattr(editor, "context_actions", None)
    if callable(extra):
        actions.extend(extra(event))
    if link:
        actions.append(("复制链接地址", "", lambda: QApplication.clipboard().setText(link), True))
    if writable:
        can_paste = bool(QApplication.clipboard().text()) if line_edit else editor.canPaste()
        actions.append(("粘贴", "Ctrl+V", editor.paste, can_paste))
    actions.append(("全选", "Ctrl+A", editor.selectAll, bool(text)))
    for title, callback, enabled in getattr(editor, "message_actions", lambda: [])():
        actions.append((title, "", callback, enabled))
    open_text_context_popup(editor, event, actions)


def open_text_context_popup(owner, event, actions):
    """Open a ``TextContextPopup`` anchored at the cursor."""
    popup = TextContextPopup(owner, actions)
    owner._text_context_popup = popup
    position = event.globalPos()
    screen = QApplication.screenAt(position) or owner.screen()
    bounds = screen.availableGeometry()
    popup.move(
        max(bounds.left(), min(position.x() - POPUP_MARGIN, bounds.right() - popup.width())),
        max(bounds.top(), min(position.y() - POPUP_MARGIN, bounds.bottom() - popup.height())),
    )
    popup.show()
    for row in popup.rows:
        if row.isEnabled():
            row.setFocus()
            break
    event.accept()


_EDITORS_WITH_SELECTION: weakref.WeakSet = weakref.WeakSet()


def editors_with_selection():
    """Return the weak set of currently non-empty text selections."""
    return _EDITORS_WITH_SELECTION


class _SelectableEditor:
    """Register non-empty text selections so window click filters skip full-tree scans."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _EDITORS_WITH_SELECTION.discard(self)
        self.selectionChanged.connect(self._track_selection)

    def _track_selection(self):
        if self._has_selection():
            _EDITORS_WITH_SELECTION.add(self)
        else:
            _EDITORS_WITH_SELECTION.discard(self)

    def _has_selection(self):  # pragma: no cover - implemented by subclasses
        raise NotImplementedError

    def clear_selection(self):  # pragma: no cover - implemented by subclasses
        raise NotImplementedError


class ChatPlainTextEdit(_SelectableEditor, QPlainTextEdit):
    def contextMenuEvent(self, event):
        show_text_context_popup(self, event)

    def _has_selection(self):
        return self.textCursor().hasSelection()

    def clear_selection(self):
        cursor = self.textCursor()
        if cursor.hasSelection():
            cursor.clearSelection()
            self.setTextCursor(cursor)


class ChatLineEdit(_SelectableEditor, QLineEdit):
    def contextMenuEvent(self, event):
        show_text_context_popup(self, event)

    def _has_selection(self):
        return self.hasSelectedText()

    def clear_selection(self):
        if self.hasSelectedText():
            self.deselect()


__all__ = [
    "ChatLineEdit",
    "ChatPlainTextEdit",
    "TextContextPopup",
    "TextContextRow",
    "_EDITORS_WITH_SELECTION",
    "_SelectableEditor",
    "editors_with_selection",
    "open_text_context_popup",
    "show_text_context_popup",
]
