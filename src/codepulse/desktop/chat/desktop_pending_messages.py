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

from codepulse.desktop.chat.desktop_chat_widgets import _EDIT_PENCIL_SVG
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import control_font, ui_px
from codepulse.desktop.theme.svg_icon import render_svg, wrap_body
from codepulse.glass.controls import composer_outline_brush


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
        self.setFixedSize(ui_px(20), ui_px(20))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            theme.paint_surface(painter, self.rect(), ui_px(5), fill='sheet_alt', border='border_strong')
            ratio = painter.device().devicePixelRatioF() or 1.0
            x = round((self.width() - ui_px(6.0)) * ratio) / ratio
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            painter.fillRect(QRectF(x, ui_px(3.0), 1.0 / ratio, max(0.0, self.height() - ui_px(6.0))),
                             theme.token_color('border_strong'))
            painter.restore()


class _PendingActionButton(QPushButton):
    """Compact circular icon button for staged message actions (send, edit, delete)."""

    def __init__(self, kind: str, tooltip: str, accessible_name: str, callback, parent=None):
        super().__init__('', parent)
        self._kind = kind
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(ui_px(28), ui_px(28))
        self.setToolTip(tooltip)
        self.setAccessibleName(accessible_name)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.clicked.connect(callback)

    def enterEvent(self, event):
        if not self._hovered:
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hovered:
            self._hovered = False
            self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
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
            pen = QPen(color, 1.45)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            cx = self.width() / 2.0
            cy = self.height() / 2.0
            if self._kind == 'send':
                arm = ui_px(4.8)
                head = ui_px(3.3)
                painter.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
                painter.drawLine(QPointF(cx + arm - head, cy - head), QPointF(cx + arm, cy))
                painter.drawLine(QPointF(cx + arm - head, cy + head), QPointF(cx + arm, cy))
            elif self._kind == 'edit':
                ratio = painter.device().devicePixelRatioF() or 1.0
                pixmap = render_svg(
                    wrap_body(_EDIT_PENCIL_SVG, theme.token('ink' if hovered else 'muted'), stroke=1.45),
                    dpr=ratio, width=16, height=16,
                )
                width, height = pixmap.width() / ratio, pixmap.height() / ratio
                origin = QPointF(
                    round(((self.width() - width) / 2.0) * ratio) / ratio,
                    round(((self.height() - height) / 2.0) * ratio) / ratio,
                )
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
                painter.drawPixmap(origin, pixmap)
            else:
                # Minimal trash bin icon.
                w = ui_px(4.6)
                top = cy - ui_px(3.8)
                bot = cy + ui_px(5.4)
                painter.drawLine(QPointF(cx - w - ui_px(1.1), top), QPointF(cx + w + ui_px(1.1), top))
                painter.drawLine(QPointF(cx - ui_px(1.8), top), QPointF(cx - ui_px(1.8), top - ui_px(1.8)))
                painter.drawLine(QPointF(cx - ui_px(1.8), top - ui_px(1.8)), QPointF(cx + ui_px(1.8), top - ui_px(1.8)))
                painter.drawLine(QPointF(cx + ui_px(1.8), top - ui_px(1.8)), QPointF(cx + ui_px(1.8), top))
                body = QPainterPath()
                body.moveTo(cx - w, top)
                body.lineTo(cx - w + ui_px(0.9), bot)
                body.lineTo(cx + w - ui_px(0.9), bot)
                body.lineTo(cx + w, top)
                painter.drawPath(body)
                painter.drawLine(QPointF(cx - ui_px(1.6), top + ui_px(2.4)), QPointF(cx - ui_px(1.4), bot - ui_px(1.8)))
                painter.drawLine(QPointF(cx + ui_px(1.6), top + ui_px(2.4)), QPointF(cx + ui_px(1.4), bot - ui_px(1.8)))


class PendingMessageRow(QFrame):
    def __init__(self, message, guide, remove, edit, parent):
        super().__init__(parent)
        self.message = message
        self._sized = False
        self.setObjectName('pendingMessageRow')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(ui_px(44))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(ui_px(14), ui_px(8), ui_px(10), ui_px(8))
        layout.setSpacing(ui_px(10))
        marker = _QueueBadge(self)
        layout.addWidget(marker)
        self.preview = QLabel()
        self.preview.setTextFormat(Qt.TextFormat.PlainText)
        self.preview.setFont(control_font(13.5))
        self.preview.setMinimumWidth(0)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(self.preview, 'background:transparent; border:none; color:@ink;')
        self.preview.installEventFilter(self)
        layout.addWidget(self.preview, 1)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(ui_px(4))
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
        file_names = [Path(path).name for path in message.files]
        image_names = [image.name or '图片' for image in message.images.values()]
        self._attachments = [*file_names, *image_names]
        body = ' '.join(message.text.splitlines()).strip()
        if body:
            self._text = body
        else:
            fallback = [*file_names]
            if image_names:
                fallback.append(f'{len(image_names)} 张图片')
            self._text = '、'.join(fallback)
        self.guide_button.setEnabled(True)
        self._elide()
        self.updateGeometry()

    def _elide(self):
        attachment_summary = '、'.join(self._attachments)
        if not self._sized or self.preview.width() <= 0:
            self.preview.setText(self._text)
            parts = []
            if self.message.text.strip():
                if attachment_summary:
                    parts.append(f'附件：{attachment_summary}')
            elif attachment_summary and self._text != attachment_summary:
                parts.append(f'附件：{attachment_summary}')
            self.preview.setToolTip('\n'.join(parts))
            return
        elided = self.preview.fontMetrics().elidedText(
            self._text, Qt.TextElideMode.ElideRight, max(0, self.preview.width()))
        self.preview.setText(elided)
        truncated = elided != self._text
        parts = []
        if self.message.text.strip():
            if truncated:
                parts.append(self.message.text)
            if attachment_summary:
                parts.append(f'附件：{attachment_summary}')
        elif attachment_summary and (truncated or elided != attachment_summary):
            parts.append(f'附件：{attachment_summary}')
        self.preview.setToolTip('\n'.join(parts))

    def eventFilter(self, watched, event):
        if watched is self.preview and event.type() == QEvent.Type.Resize:
            if self.preview.width() > 0:
                self._sized = True
            self._elide()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._sized:
            self._elide()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if not theme.paint_animation_surface(self, painter, self.rect(), ui_px(14)):
                fill = 'sidebar' if theme.is_dark() else 'sheet'
                theme.paint_surface(
                    painter,
                    self.rect(),
                    ui_px(14),
                    fill=fill,
                    border=composer_outline_brush(QRectF(self.rect())),
                )
