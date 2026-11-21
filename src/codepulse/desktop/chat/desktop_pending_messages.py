"""Composer-owned staged drafts that are not part of the conversation yet.

Accepted supplements do not live here: a submitted message is a real row in the
conversation from the moment it is accepted. This module only holds drafts that
have not reached an agent turn (等待本轮结束的排队消息、被策略拦下的草稿) and the
row widget that renders them above the composer.
"""
from dataclasses import dataclass, field
from pathlib import Path
from time import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy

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


class PendingMessageRow(QFrame):
    def __init__(self, message, guide, remove, edit, parent):
        super().__init__(parent)
        self.message = message
        self.setObjectName('pendingMessageRow')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(ui_px(12), ui_px(6), ui_px(8), ui_px(6))
        layout.setSpacing(ui_px(8))
        marker = QLabel('↳')
        marker.setFont(control_font(15))
        theme.style_widget(marker, 'background:transparent; border:none; color:@muted;')
        layout.addWidget(marker)
        self.preview = QLabel()
        self.preview.setTextFormat(Qt.TextFormat.PlainText)
        self.preview.setFont(control_font(13))
        self.preview.setMinimumWidth(0)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(self.preview, 'background:transparent; border:none; color:@ink;')
        layout.addWidget(self.preview, 1)
        self.guide_button = self._action('↪ 引导', lambda: guide(message))
        self.guide_button.setToolTip('作为当前任务的补充发送')
        self.remove_button = self._action('删除', lambda: remove(message))
        self.edit_button = self._action('编辑消息', lambda: edit(message))
        self.refresh()

    def _action(self, text, callback):
        control = QPushButton(text)
        control.setFont(control_font(12))
        control.setCursor(Qt.CursorShape.PointingHandCursor)
        control.setAccessibleName(text.replace('↪ ', ''))
        theme.style_widget(control, '''QPushButton {background:transparent; border:none;
            color:@muted; padding:4px 6px; border-radius:6px;}
            QPushButton:hover {background:@hover; color:@ink;}
            QPushButton:disabled {color:@muted;}''')
        control.clicked.connect(callback)
        self.layout().addWidget(control)
        return control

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
            if not theme.paint_animation_surface(self, painter, self.rect(), ui_px(14)):
                theme.paint_surface(painter, self.rect(), ui_px(14), fill='sheet', border='border')
