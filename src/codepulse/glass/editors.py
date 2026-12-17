"""Selectable text editors and localized context menus for glass controls."""
from __future__ import annotations

import time
import weakref

from PySide6.QtCore import QEvent, QEventLoop, QMimeData, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QKeySequence, QPainter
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
from codepulse.desktop.theme.desktop_scrollbars import ContainWheelMixin


class TextContextRow(QPushButton):
    def __init__(self, title, shortcut, parent):
        super().__init__(parent)
        self.title, self.shortcut = title, shortcut
        self._hovered = False
        self.setAccessibleName(title)
        typography.set_ui_height(self, 25)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_hovered(self, hovered: bool):
        want = bool(hovered) and self.isEnabled()
        if self._hovered != want:
            self._hovered = want
            self.update()

    def _notify_parent_hover(self, entering: bool):
        parent = self.parentWidget()
        if parent is None:
            return
        if entering:
            setter = getattr(parent, "_set_hovered_row", None)
            if callable(setter):
                setter(self if self.isEnabled() else None)
                return
            self.set_hovered(True)
        else:
            setter = getattr(parent, "_on_row_left", None)
            if callable(setter):
                setter(self)
                return
            self.set_hovered(False)

    def enterEvent(self, event):
        self._notify_parent_hover(True)
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self._notify_parent_hover(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._notify_parent_hover(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._notify_parent_hover(True)
        elif kind == QEvent.Type.HoverLeave:
            self._notify_parent_hover(False)
        elif kind == QEvent.Type.WindowDeactivate or (kind == QEvent.Type.EnabledChange and not self.isEnabled()):
            self.set_hovered(False)
        return super().event(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            active = self.isEnabled() and (self._hovered or self.hasFocus() or self.isDown())
            if active:
                dark = theme.is_dark()
                if self.isDown():
                    fill = QColor(255, 255, 255, 30) if dark else QColor(theme.token_color("selected"))
                else:
                    fill = QColor(255, 255, 255, 20) if dark else QColor(theme.token_color("hover"))
                border = QColor(255, 255, 255, 14) if dark else QColor(0, 0, 0, 6)
                theme.paint_surface(painter, QRectF(self.rect()), float(typography.ui_px(7)), fill=fill, border=border)
            inset = typography.ui_px(8)
            painter.setFont(typography.text_font(13))
            painter.setPen(theme.token_color("ink" if self.isEnabled() else "faint"))
            typography.draw_text_centred(painter, QRectF(inset, 0, self.width() - inset * 2, self.height()), self.title)
            if self.shortcut:
                painter.setFont(ui.mono_font(10.5, 500))
                painter.setPen(theme.token_color("muted" if self.isEnabled() else "faint"))
                typography.draw_text_centred(
                    painter,
                    QRectF(inset, 0, self.width() - inset * 2, self.height()),
                    self.shortcut,
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                )


class TextContextPopup(WhitePopup):
    """A compact, readable context menu on the translucent desktop surface."""

    corner_radius = 12

    def __init__(self, owner, actions):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        # 右键菜单不是下拉按钮：避免被 WhitePopup 当作 trigger 而在点击正文收起时吞掉按下并清焦点。
        self.trigger = None
        self._hovered_row: TextContextRow | None = None
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        title_fm = QFontMetricsF(typography.text_font(13, scaled=False))
        short_fm = QFontMetricsF(ui.mono_font(10.5, 500))
        scale = typography.ui_scale() or 1.0
        row_widths = [
            title_fm.horizontalAdvance(title)
            + ((16.0 + short_fm.horizontalAdvance(shortcut) / scale) if shortcut else 0.0)
            + 16.0
            for title, shortcut, _cb, _en in actions
        ]
        pad = POPUP_MARGIN + typography.ui_px(4)
        card_w = max(row_widths, default=0.0) + 8.0
        self.setFixedWidth(POPUP_MARGIN * 2 + min(typography.ui_px(176), max(typography.ui_px(116), typography.ui_px(round(card_w)))))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(1)
        self.rows = []
        for title, shortcut, callback, enabled in actions:
            if self.rows and title in {"剪切", "全选"}:
                layout.addSpacing(1)
                rule = QFrame(self)
                rule.setFixedHeight(1)
                rule.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                theme.style_widget(rule, "background:@divider; border:none;")
                layout.addWidget(rule)
                layout.addSpacing(1)
            row = TextContextRow(title, shortcut, self)
            row.setEnabled(enabled)
            row.setCursor(Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor)
            row.clicked.connect(lambda _checked=False, action=callback: self._choose(action))
            layout.addWidget(row)
            self.rows.append(row)
        self.adjustSize()

    def _row_at_local(self, pos):
        for row in self.rows:
            if not row.isVisible() or not row.isEnabled():
                continue
            if row.geometry().contains(pos):
                return row
        for row in self.rows:
            if not row.isVisible() or not row.isEnabled():
                continue
            g = row.geometry()
            if g.left() <= pos.x() <= g.right() and (g.top() - 1) <= pos.y() <= (g.bottom() + 1):
                return row
        return None

    def _set_hovered_row(self, row):
        if row is not None and (not row.isVisible() or not row.isEnabled()):
            row = None
        if self._hovered_row is not row:
            prev = self._hovered_row
            self._hovered_row = row
            if prev is not None:
                prev.set_hovered(False)
            if row is not None:
                row.set_hovered(True)
        want_cursor = Qt.CursorShape.PointingHandCursor if row is not None else Qt.CursorShape.ArrowCursor
        if self.cursor().shape() != want_cursor:
            self.setCursor(want_cursor)

    def _on_row_left(self, row):
        from PySide6.QtGui import QCursor
        local = self.mapFromGlobal(QCursor.pos())
        if self.rect().contains(local):
            target = self._row_at_local(local)
            if target is not None:
                self._set_hovered_row(target)
                return
        if self._hovered_row is row:
            self._set_hovered_row(None)

    def mouseMoveEvent(self, event):
        self._set_hovered_row(self._row_at_local(event.position().toPoint()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            row = self._row_at_local(event.position().toPoint())
            if row is not None and row.isEnabled():
                row.click()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        self._set_hovered_row(None)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered_row(None)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._set_hovered_row(self._row_at_local(event.position().toPoint()))
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hovered_row(None)
        return super().event(event)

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
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            focused = self.focusWidget()
            if isinstance(focused, TextContextRow) and focused.isEnabled():
                focused.click()
            else:
                for row in self.rows:
                    if row.isEnabled():
                        row.click()
                        break
            return
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            enabled = [row for row in self.rows if row.isEnabled()]
            if enabled:
                current = next((i for i, row in enumerate(enabled) if row.hasFocus()), 0)
                enabled[(current + (1 if event.key() == Qt.Key.Key_Down else -1)) % len(enabled)].setFocus()
            return
        super().keyPressEvent(event)


def set_clipboard_text(text: str, *, retries: int = 8) -> bool:
    """Write text to the OS clipboard cleanly, retrying briefly on Windows OpenClipboard contention."""
    clipboard = QApplication.clipboard()
    if clipboard is None:
        return False
    read_back = getattr(clipboard, "text", None)
    for attempt in range(max(1, retries)):
        clipboard.setText(text)
        if not callable(read_back) or read_back() == text:
            return True
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        if read_back() == text:
            return True
        time.sleep(0.005 * (attempt + 1))
    return read_back() == text


def _snapshot_mime_factory(source: QMimeData):
    """Capture QMimeData payloads before setMimeData transfers C++ ownership to Qt."""
    raw_urls = list(source.urls()) if source.hasUrls() else None
    raw_image = source.imageData() if source.hasImage() else None
    raw_text = source.text() if source.hasText() else None
    raw_html = source.html() if source.hasHtml() else None
    standard = {"text/plain", "text/html", "text/uri-list", "application/x-qt-image"}
    raw_pairs = [
        (fmt, bytes(source.data(fmt)))
        for fmt in source.formats()
        if fmt not in standard
    ]

    def _rebuild() -> QMimeData:
        cloned = QMimeData()
        for fmt, payload in raw_pairs:
            cloned.setData(fmt, payload)
        if raw_text is not None:
            cloned.setText(raw_text)
        if raw_html is not None:
            cloned.setHtml(raw_html)
        if raw_urls is not None:
            cloned.setUrls(raw_urls)
        if raw_image is not None:
            cloned.setImageData(raw_image)
        return cloned

    return _rebuild


def set_clipboard_mime(source_or_factory, *, retries: int = 8) -> bool:
    """Write QMimeData to the OS clipboard with fresh instances per retry under Windows lock contention."""
    clipboard = QApplication.clipboard()
    if clipboard is None:
        return False
    factory = source_or_factory if callable(source_or_factory) else _snapshot_mime_factory(source_or_factory)

    def _committed(expected_formats: list[str], expected_text: str | None,
                   expect_urls: bool, expect_image: bool) -> bool:
        if not expected_formats:
            return True
        current = clipboard.mimeData()
        if current is None or not any(fmt in current.formats() for fmt in expected_formats):
            return False
        text_ok = expected_text is None or clipboard.text() == expected_text
        urls_ok = (not expect_urls) or current.hasUrls()
        image_ok = (not expect_image) or current.hasImage()
        return text_ok and urls_ok and image_ok

    for attempt in range(max(1, retries)):
        mime = factory()
        expected_formats = list(mime.formats())
        expected_text = mime.text() if mime.hasText() else None
        expect_urls = mime.hasUrls()
        expect_image = mime.hasImage()
        clipboard.setMimeData(mime)
        if _committed(expected_formats, expected_text, expect_urls, expect_image):
            return True
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        if _committed(expected_formats, expected_text, expect_urls, expect_image):
            return True
        time.sleep(0.005 * (attempt + 1))
    return False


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
    actions.append(("复制", "Ctrl+C", lambda: editor.copy() if selected else set_clipboard_text(text), bool(text)))
    extra = getattr(editor, "context_actions", None)
    if callable(extra):
        actions.extend(extra(event))
    if link:
        actions.append(("复制链接地址", "", lambda: set_clipboard_text(link), True))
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


class ChatPlainTextEdit(ContainWheelMixin, _SelectableEditor, QPlainTextEdit):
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
