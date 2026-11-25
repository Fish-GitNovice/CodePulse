"""Composer-owned staged drafts that are not part of the conversation yet.

Accepted supplements do not live here: a submitted message is a real row in the
conversation from the moment it is accepted. This module only holds drafts that
have not reached an agent turn (等待本轮结束的排队消息、被策略拦下的草稿) and the
row widget that renders them above the composer.
"""
from dataclasses import dataclass, field
from pathlib import Path
from time import time

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import control_font, ui_px


@dataclass(eq=False)
class PendingMessage:
    text: str
    files: dict = field(default_factory=dict)
    images: dict = field(default_factory=dict)
    kind: str = 'queued'
    steering_id: str = ''
    created_at: float = field(default_factory=time)
    # 已提交的补充在对话里那一行；由窗口建立、模型读到后交回历史。
    row: object = field(default=None, repr=False, compare=False)


class _QueueBadge(QWidget):
    """Minimal rounded-square glyph indicating a staged queued message."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(ui_px(18), ui_px(18))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            theme.paint_surface(painter, self.rect(), ui_px(4), fill='sheet_alt', border='line_strong')
            ratio = painter.device().devicePixelRatioF() or 1.0
            x = round((self.width() - ui_px(5.5)) * ratio) / ratio
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            painter.fillRect(QRectF(x, ui_px(2.5), 1.0 / ratio, max(0.0, self.height() - ui_px(5.0))),
                             theme.token_color('line_strong'))
            painter.restore()


class _PendingActionButton(QPushButton):
    """Compact circular icon button for staged message actions (send, edit, delete)."""

    def __init__(self, kind: str, tooltip: str, accessible_name: str, callback, parent=None):
        super().__init__('', parent)
        self._kind = kind
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(ui_px(22), ui_px(22))
        self.setToolTip(tooltip)
        self.setAccessibleName(accessible_name)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.clicked.connect(callback)

    def enterEvent(self, event):
        if not self._hovered:
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self._hovered:
            self._hovered = False
            self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        if event.type() in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.update()
        return super().event(event)

    def paintEvent(self, event):
        hovered = self._hovered and self.isEnabled()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if hovered:
                theme.paint_surface(painter, self.rect(), self.width() / 2.0, fill='hover', border=None)
            color = theme.token_color('ink' if hovered else 'muted')
            pen = QPen(color, 1.35)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            cx = self.width() / 2.0
            cy = self.height() / 2.0
            if self._kind == 'send':
                arm = ui_px(4.2)
                head = ui_px(3.0)
                painter.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
                painter.drawLine(QPointF(cx + arm - head, cy - head), QPointF(cx + arm, cy))
                painter.drawLine(QPointF(cx + arm - head, cy + head), QPointF(cx + arm, cy))
            elif self._kind == 'edit':
                # Diagonal pencil matching standard 12px toolbar icon geometry.
                path = QPainterPath()
                s = ui_px(4.6)
                path.moveTo(cx - s + ui_px(0.5), cy + s - ui_px(0.5))
                path.lineTo(cx - s + ui_px(3.0), cy + s - ui_px(1.2))
                path.lineTo(cx + s - ui_px(0.6), cy - s + ui_px(2.4))
                path.lineTo(cx + s - ui_px(2.4), cy - s + ui_px(0.6))
                path.lineTo(cx - s + ui_px(1.2), cy + s - ui_px(3.0))
                path.closeSubpath()
                painter.drawPath(path)
                painter.drawLine(
                    QPointF(cx + s - ui_px(3.5), cy - s + ui_px(1.7)),
                    QPointF(cx + s - ui_px(1.7), cy - s + ui_px(3.5)),
                )
            else:
                # Minimal trash bin icon.
                w = ui_px(4.2)
                top = cy - ui_px(3.4)
                bot = cy + ui_px(4.8)
                painter.drawLine(QPointF(cx - w - ui_px(1.0), top), QPointF(cx + w + ui_px(1.0), top))
                painter.drawLine(QPointF(cx - ui_px(1.6), top), QPointF(cx - ui_px(1.6), top - ui_px(1.6)))
                painter.drawLine(QPointF(cx - ui_px(1.6), top - ui_px(1.6)), QPointF(cx + ui_px(1.6), top - ui_px(1.6)))
                painter.drawLine(QPointF(cx + ui_px(1.6), top - ui_px(1.6)), QPointF(cx + ui_px(1.6), top))
                body = QPainterPath()
                body.moveTo(cx - w, top)
                body.lineTo(cx - w + ui_px(0.8), bot)
                body.lineTo(cx + w - ui_px(0.8), bot)
                body.lineTo(cx + w, top)
                painter.drawPath(body)
                painter.drawLine(QPointF(cx - ui_px(1.4), top + ui_px(2.2)), QPointF(cx - ui_px(1.2), bot - ui_px(1.6)))
                painter.drawLine(QPointF(cx + ui_px(1.4), top + ui_px(2.2)), QPointF(cx + ui_px(1.2), bot - ui_px(1.6)))


class PendingMessageRow(QFrame):
    def __init__(self, message, guide, remove, edit, parent):
        super().__init__(parent)
        self.message = message
        self.setObjectName('pendingMessageRow')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(ui_px(32))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(ui_px(8), ui_px(4), ui_px(7), ui_px(4))
        layout.setSpacing(ui_px(8))
        marker = _QueueBadge(self)
        layout.addWidget(marker)
        self.preview = QLabel()
        self.preview.setTextFormat(Qt.TextFormat.PlainText)
        self.preview.setFont(control_font(12.5))
        self.preview.setMinimumWidth(0)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(self.preview, 'background:transparent; border:none; color:@ink;')
        layout.addWidget(self.preview, 1)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(ui_px(2))
        self.guide_button = _PendingActionButton(
            'send', '立即发送', '引导', lambda: guide(message), self,
        )
        self.edit_button = _PendingActionButton(
            'edit', '编辑', '编辑消息', lambda: edit(message), self,
        )
        self.remove_button = _PendingActionButton(
            'delete', '删除', '删除', lambda: remove(message), self,
        )
        for btn in (self.guide_button, self.edit_button, self.remove_button):
            actions.addWidget(btn)
        layout.addLayout(actions)
        self.refresh()

    def refresh(self):
        message = self.message
        attachments = [Path(path).name for path in message.files]
        attachments.extend(image.name for image in message.images.values())
        self._text = ' '.join(message.text.splitlines())
        if attachments:
            self._text += ('  ·  ' if self._text else '') + '、'.join(attachments)
        self.guide_button.setEnabled(True)
        self._elide()
        self.updateGeometry()

    def _elide(self):
        elided = self.preview.fontMetrics().elidedText(
            self._text, Qt.TextElideMode.ElideRight, max(0, self.preview.width()))
        self.preview.setText(elided)
        self.preview.setToolTip(self.message.text if elided != self._text else "")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if not theme.paint_animation_surface(self, painter, self.rect(), ui_px(9)):
                theme.paint_surface(painter, self.rect(), ui_px(9), fill='sheet', border='border')
