"""Composer-anchored approvals, with a single reversible reveal animation.

The body keeps its final size throughout the animation. Only its clipping
container moves; no transcript/composer layout or text document is resized on
each frame. The worker receives the decision after the closing animation.
"""
from __future__ import annotations

import json
from collections import deque

from PySide6.QtCore import QAbstractAnimation, QEasingCurve, QObject, QPoint, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.desktop_tools import tool_label
from codepulse.desktop.theme.desktop_typography import set_ui_height, control_font, ui_px
from codepulse.glass.controls import GlassSessionPopup


REVEAL_MS = 300


def _resolve(future, loop, decision):
    def finish():
        if not future.done():
            future.set_result(decision)
    try:
        if not loop.is_closed():
            loop.call_soon_threadsafe(finish)
    except RuntimeError:  # The worker may have closed between checking and posting.
        pass


class ApprovalCard(QWidget):
    def __init__(self, owner, request, future, loop, finished):
        super().__init__(owner.stage)
        self.owner, self.future, self.loop = owner, future, loop
        self.request = request
        controller = getattr(owner, 'session_controller', None)
        self.identity = controller.identity if controller is not None else None
        self._finished = finished
        self.decision = None
        self.progress = 0.0
        self.popup = None
        self._disposed = False
        self.cancelled = False
        self.setObjectName('inlineApproval')
        self.setAccessibleName('工具授权')
        self.body = QFrame(self)
        self.body.setObjectName('approvalBody')
        theme.style_widget(self.body,
            'QFrame#approvalBody { background:@sheet; border:1px solid @border_strong; border-radius:20px; }')
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        connecting = getattr(request, 'category', '') == 'mcp_server'
        title = f"允许{'连接工具服务' if connecting else '执行'} {tool_label(request.tool_name)}？"
        self._title = title
        self.title = QLabel(title)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        title_font = control_font(16)
        title_font.setBold(True)
        self.title.setFont(title_font)
        theme.style_widget(self.title, 'color:@ink; background:transparent; border:none; font-size:16px; font-weight:700;')
        layout.addWidget(self.title)
        content = request.content or json.dumps(request.arguments, ensure_ascii=False, indent=2)
        if content.startswith('sha256:'):
            content = json.dumps(request.arguments, ensure_ascii=False, indent=2)
        text = '\n\n'.join(part for part in (request.reason, content) if part)
        self.details = QPlainTextEdit()
        self.details.setPlainText(text)
        self.details.setReadOnly(True)
        self.details.setFont(control_font(13))
        self.details.setMinimumHeight(32)
        self.details.setAccessibleName('请求内容与授权原因')
        theme.style_widget(self.details,
            'QPlainTextEdit { color:@muted; background:transparent; border:none; padding:0; font-size:13px; }'
            'QScrollBar:vertical { width:6px; background:transparent; }'
            'QScrollBar::handle:vertical { background:@border_strong; min-height:20px; border-radius:3px; }'
            'QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }')
        layout.addWidget(self.details, 1)
        row = QHBoxLayout()
        row.setSpacing(0)
        row.addStretch()
        self.deny_button = QPushButton('拒绝')
        self.deny_button.clicked.connect(self.reject)
        self.allow_button = QPushButton('允许本次')
        self.allow_button.clicked.connect(self.accept)
        self.scope_button = QPushButton('⌄')
        self.scope_button.setAccessibleName('选择授权范围')
        self.scope_button.setToolTip('选择允许本次或允许本会话')
        self.scope_button.setFixedWidth(34)
        self.scope_button.clicked.connect(self.toggle_scope)
        PopupToggle.attach(self.scope_button, lambda: popup_open(self.popup), self.close_popup)
        for widget in (self.deny_button, self.allow_button, self.scope_button):
            widget.setFont(control_font(14))
            set_ui_height(widget, 36)
            widget.setCursor(Qt.CursorShape.PointingHandCursor)
            widget.setAutoDefault(False)
        theme.style_widget(self.deny_button,
            'QPushButton { color:@ink_soft; background:@field; border:none; border-radius:10px; padding:0 18px; }'
            'QPushButton:hover, QPushButton:focus { background:@hover; }')
        theme.style_widget(self.allow_button,
            'QPushButton { color:@accent_ink; background:@accent; border:none; border-radius:0;'
            'border-top-left-radius:10px; border-bottom-left-radius:10px; padding:0 16px; }'
            'QPushButton:hover, QPushButton:focus { background:@accent_strong; }')
        theme.style_widget(self.scope_button,
            'QPushButton { color:@accent_ink; background:@accent; border:none; border-radius:0; border-left:1px solid @accent_strong;'
            'border-top-right-radius:10px; border-bottom-right-radius:10px; }'
            'QPushButton:hover, QPushButton:focus { background:@accent_strong; }')
        row.addWidget(self.deny_button)
        row.addSpacing(10)
        row.addWidget(self.allow_button)
        row.addWidget(self.scope_button)
        layout.addLayout(row)
        self.escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self.escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.escape.activated.connect(self.reject)
        self.animation = QVariantAnimation(self)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.setDuration(REVEAL_MS)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.animation.valueChanged.connect(self._frame)
        self.animation.finished.connect(self._animation_finished)
        self._text = text
        self._measure_key = None
        self.relayout()
        self.show()
        self.raise_()
        self.animation.start()

    def relayout(self):
        if self._disposed:
            return
        composer, stage = self.owner.composer, self.owner.stage
        anchor = composer.mapTo(stage, QPoint(0, 0))
        width = composer.width()
        # Bound long requests; details scroll without moving the input box.
        metrics = self.details.fontMetrics()
        measure_key = (width, anchor.y(), metrics.lineSpacing(), metrics.averageCharWidth())
        if self._measure_key != measure_key:
            self._measure_key = measure_key
            text_width = max(40, width - 56)
            lines = sum(max(1, (metrics.horizontalAdvance(line) + text_width - 1) // text_width)
                        for line in self._text.splitlines())
            self._full_height = min(ui_px(280), max(ui_px(192), ui_px(132) + (min(7, lines) + 1) * metrics.lineSpacing()),
                                    max(120, anchor.y() - 12))
        full_height = self._full_height
        if self.body.size().width() != width or self.body.height() != full_height:
            self.body.setGeometry(0, 0, width, full_height)
            self.body.layout().activate()
        title = self.title.fontMetrics().elidedText(
            self._title,
            Qt.TextElideMode.ElideRight, max(20, width - 40))
        if title != self.title.text():
            self.title.setText(title)
        height = round(full_height * self.progress)
        bottom = anchor.y() - round(8 * self.progress)
        self.setGeometry(anchor.x(), bottom - height, width, height)
        self.raise_()

    def refresh_typography(self):
        self._measure_key = None
        self.relayout()

    def _frame(self, value):
        self.progress = float(value)
        self.relayout()

    def toggle_scope(self):
        if self.decision is not None or popup_open(self.popup):
            self.close_popup()
            return
        menu = GlassSessionPopup(self.scope_button, [
            ('允许本次', self.accept),
            ('允许本会话', lambda: self.answer('allow_session')),
        ], width=190)
        menu.rows[1].setToolTip('仅当前会话有效，保持当前操作的授权范围；切换会话后失效。')
        self.popup = menu
        def cleared():
            if self.popup is menu:
                self.popup = None
        menu.destroyed.connect(cleared)
        corner = self.scope_button.mapToGlobal(QPoint(self.scope_button.width(), 0))
        screen = QApplication.screenAt(corner) or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        # 卡面右缘对齐按钮右缘、卡面下缘离按钮顶 5px：坐标按窗口矩形算，先
        # 补偿弹窗自带的 POPUP_MARGIN 透明投影环（2026-11-21 环加宽后不补偿
        # 卡面会被推离触发器一圈）。
        menu.move(max(bounds.left(), min(corner.x()-menu.width()+POPUP_MARGIN, bounds.right()-menu.width())),
                  max(bounds.top(), corner.y()-menu.height()-5+POPUP_MARGIN))
        menu.show()

    def close_popup(self):
        if popup_open(self.popup):
            self.popup.close()
        self.popup = None

    def accept(self):
        self.answer('allow_once')

    def reject(self):
        self.answer('deny')

    def answer(self, value):
        if self.decision is not None or self._disposed:
            return
        self.decision = value
        self.close_popup()
        for widget in (self.deny_button, self.allow_button, self.scope_button):
            widget.setEnabled(False)
        # Reverse the existing clock; clicking during opening causes no jump.
        self.animation.setDirection(QAbstractAnimation.Direction.Backward)
        if self.animation.state() != QAbstractAnimation.State.Running:
            if self.progress <= 0:
                self.dispose()
            else:
                self.animation.start()

    def _animation_finished(self):
        if self.decision is not None:
            self.dispose()

    def dispose(self, *, cancel=False, suspend=False):
        if self._disposed:
            return
        controller = getattr(self.owner, 'session_controller', None)
        identity = controller.identity if controller is not None else None
        # Recheck at the commit boundary, including between watchdog ticks.
        cancel = cancel or self.identity != identity
        self._disposed = True
        self.cancelled = cancel or suspend
        self.animation.stop()
        self.close_popup()
        self.hide()
        if not suspend or self.decision is not None:
            _resolve(self.future, self.loop, 'deny' if cancel else self.decision or 'deny')
        self._finished(self)
        self.deleteLater()


class ApprovalQueue(QObject):
    """Serialize requests and reject abandoned/cancelled session work."""
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.pending = deque()
        self.current = None
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self._check)

    def _identity(self):
        controller = getattr(self.owner, 'session_controller', None)
        return controller.identity if controller is not None else None

    def add(self, request, future, loop):
        if future.done() or loop.is_closed():
            return
        self.pending.append((request, future, loop, self._identity()))
        self.timer.start()
        self._next()

    def _next(self):
        if self.current is not None:
            return
        while self.pending:
            request, future, loop, identity = self.pending.popleft()
            if future.done() or loop.is_closed():
                continue
            if identity != self._identity():
                _resolve(future, loop, 'deny')
                continue
            self.identity = identity
            self.current = ApprovalCard(self.owner, request, future, loop, self._finished)
            self.owner._permission_dialogs.add(self.current)
            return
        self.timer.stop()

    def _finished(self, card):
        self.owner._permission_dialogs.discard(card)
        self.current = None
        if not card.cancelled:
            self.owner._stage_status('正在继续处理')
        QTimer.singleShot(0, self, self._next)

    def relayout(self):
        if self.current is not None:
            self.current.relayout()

    def _check(self):
        card = self.current
        if card is not None and (card.future.done() or card.loop.is_closed()
                                 or self.identity != self._identity()):
            card.dispose(cancel=True)

    def cancel_all(self):
        self.timer.stop()
        for _request, future, loop, _identity in self.pending:
            _resolve(future, loop, 'deny')
        self.pending.clear()
        if self.current is not None:
            self.current.dispose(cancel=True)

    def suspend(self):
        """Hide this session's requests without making an authorization decision."""
        self.timer.stop()
        requests = []
        card = self.current
        if card is not None:
            if card.decision is None:
                requests.append((card.request, card.future, card.loop))
            card.dispose(suspend=True)
        requests.extend((request, future, loop) for request, future, loop, _identity in self.pending)
        self.pending.clear()
        return requests
