"""Composer-anchored approvals, with a single reversible reveal animation.

The body keeps its final size throughout the animation. Only its clipping
container moves; no transcript/composer layout or text document is resized on
each frame. The worker receives the decision after the closing animation.
"""
from __future__ import annotations

import json
import math
import time
import weakref
from collections import deque

from PySide6.QtCore import QAbstractAnimation, QEasingCurve, QObject, QPoint, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QKeySequence, QShortcut, QTextDocument
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QSpacerItem, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.desktop_tools import tool_label
from codepulse.desktop.theme.desktop_typography import set_ui_height, control_font, ui_px, ui_scale
from codepulse.glass.controls import GlassSessionPopup
from codepulse.permission.models import APPROVAL_DECISIONS


REVEAL_MS = 300
CARD_GAP = 8
MARGIN_X = 16
MARGIN_TOP = 12
MARGIN_BOTTOM = 12
TITLE_TO_DETAILS = 6
DETAILS_TO_ACTIONS = 10
TITLE_SIZE = 14
DETAILS_SIZE = 13
ACTION_SIZE = 13
ACTION_HEIGHT = 30
ACTION_RADIUS = 8
SCOPE_WIDTH = 28
MAX_DETAIL_LINES = 6
MAX_CARD_HEIGHT = 240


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
            'QFrame#approvalBody { background:@sheet; border:1px solid @line; border-radius:14px; }')
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(ui_px(MARGIN_X), ui_px(MARGIN_TOP), ui_px(MARGIN_X), ui_px(MARGIN_BOTTOM))
        layout.setSpacing(ui_px(TITLE_TO_DETAILS))
        self._layout = layout
        connecting = getattr(request, 'category', '') == 'mcp_server'
        title = f"允许{'连接工具服务' if connecting else '执行'} {tool_label(request.tool_name)}？"
        self._title = title
        self.title = QLabel(title)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        title_font = control_font(TITLE_SIZE)
        title_font.setBold(True)
        self.title.setFont(title_font)
        theme.style_widget(self.title, f'color:@ink; background:transparent; border:none; font-size:{TITLE_SIZE}px; font-weight:700;')
        layout.addWidget(self.title)
        body_text = getattr(request, 'detail', '') or request.content or json.dumps(request.arguments, ensure_ascii=False, indent=2)
        text = '\n'.join(part for part in (request.reason, body_text) if part)
        self.details = QPlainTextEdit()
        self.details.setPlainText(text)
        self.details.setReadOnly(True)
        self.details.setFrameShape(QFrame.Shape.NoFrame)
        self.details.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.details.document().setDocumentMargin(0)
        self.details.setFont(control_font(DETAILS_SIZE))
        self.details.setMinimumHeight(ui_px(20))
        self.details.setAccessibleName('请求内容与授权原因')
        theme.style_widget(self.details,
            f'QPlainTextEdit {{ color:@muted; background:transparent; border:none; padding:0; font-size:{DETAILS_SIZE}px; }}'
            'QScrollBar:vertical { width:6px; background:transparent; margin:0; padding:0; border:none; }'
            'QScrollBar::handle:vertical { background:@shell_scrollbar; min-height:20px; border-radius:3px; margin:0; border:none; }'
            'QScrollBar::handle:vertical:hover { background:@muted; }'
            'QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; border:none; }'
            'QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }')
        layout.addWidget(self.details, 1)
        row = QHBoxLayout()
        row.setContentsMargins(0, ui_px(DETAILS_TO_ACTIONS - TITLE_TO_DETAILS), 0, 0)
        row.setSpacing(0)
        row.addStretch()
        self._actions_row = row
        self.deny_button = QPushButton('拒绝')
        self.deny_button.clicked.connect(self.reject)
        self.allow_button = QPushButton('允许本次')
        self.allow_button.clicked.connect(self.accept)
        self.scope_button = QPushButton('⌄')
        self.scope_button.setAccessibleName('选择授权范围')
        self.scope_button.setToolTip('授权范围')
        self.scope_button.setProperty('_typographyControlWidth', SCOPE_WIDTH)
        self.scope_button.setFixedWidth(ui_px(SCOPE_WIDTH))
        self.scope_button.clicked.connect(self.toggle_scope)
        PopupToggle.attach(self.scope_button, lambda: popup_open(self.popup), self.close_popup)
        for widget in (self.deny_button, self.allow_button, self.scope_button):
            widget.setFont(control_font(ACTION_SIZE))
            set_ui_height(widget, ACTION_HEIGHT)
            widget.setCursor(Qt.CursorShape.PointingHandCursor)
            widget.setAutoDefault(False)
        theme.style_widget(self.deny_button,
            f'QPushButton {{ color:@ink_soft; background:@field; border:none; border-radius:{ACTION_RADIUS}px;'
            f' font-size:{ACTION_SIZE}px; padding:0 14px 1px 14px; }}'
            'QPushButton:hover, QPushButton:focus { background:@hover; }')
        theme.style_widget(self.allow_button,
            f'QPushButton {{ color:@accent_ink; background:@accent; border:none; border-radius:0;'
            f' border-top-left-radius:{ACTION_RADIUS}px; border-bottom-left-radius:{ACTION_RADIUS}px;'
            f' font-size:{ACTION_SIZE}px; padding:0 13px 1px 13px; }}'
            'QPushButton:hover, QPushButton:focus { background:@accent_strong; }')
        theme.style_widget(self.scope_button,
            f'QPushButton {{ color:@accent_ink; background:@accent; border:none; border-radius:0;'
            f' border-left:1px solid @accent_strong;'
            f' border-top-right-radius:{ACTION_RADIUS}px; border-bottom-right-radius:{ACTION_RADIUS}px;'
            f' font-size:{ACTION_SIZE}px; }}'
            'QPushButton:hover, QPushButton:focus { background:@accent_strong; }')
        row.addWidget(self.deny_button)
        self._actions_gap = QSpacerItem(ui_px(8), 0)
        row.addSpacerItem(self._actions_gap)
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
        title_metrics = self.title.fontMetrics()
        scale = ui_scale()
        measure_key = (
            width,
            anchor.y(),
            scale,
            metrics.lineSpacing(),
            metrics.averageCharWidth(),
            title_metrics.height(),
            self.allow_button.height(),
        )
        if self._measure_key != measure_key:
            self._measure_key = measure_key
            margin_x = ui_px(MARGIN_X)
            margin_top = ui_px(MARGIN_TOP)
            margin_bottom = ui_px(MARGIN_BOTTOM)
            self._layout.setContentsMargins(margin_x, margin_top, margin_x, margin_bottom)
            self._layout.setSpacing(ui_px(TITLE_TO_DETAILS))
            self._actions_row.setContentsMargins(0, ui_px(DETAILS_TO_ACTIONS - TITLE_TO_DETAILS), 0, 0)
            self._actions_gap.changeSize(ui_px(8), 0)
            self._actions_row.invalidate()
            self.scope_button.setFixedWidth(ui_px(SCOPE_WIDTH))

            line_h = max(1, metrics.lineSpacing())
            self.details.setMinimumHeight(line_h + 4)
            border_px = 2
            text_width = max(40, width - 2 * margin_x - border_px)
            available = max(ui_px(96), anchor.y() - ui_px(12))
            title_h = max(title_metrics.height(), self.title.sizeHint().height())
            button_h = max(ui_px(ACTION_HEIGHT), self.allow_button.height())
            overhead = (
                border_px
                + margin_top
                + title_h
                + ui_px(TITLE_TO_DETAILS)
                + ui_px(DETAILS_TO_ACTIONS)
                + button_h
                + margin_bottom
            )
            max_details_h = max(line_h + 4, min(ui_px(MAX_CARD_HEIGHT), available) - overhead)
            raw_lines = self._text.splitlines() or ['']
            if len(raw_lines) > MAX_DETAIL_LINES:
                scrolls = True
                details_h = min(max_details_h, MAX_DETAIL_LINES * (line_h + 1) + 4)
            else:
                scratch = QTextDocument()
                scratch.setDefaultFont(self.details.font())
                scratch.setDocumentMargin(0)
                option = scratch.defaultTextOption()
                option.setWrapMode(self.details.wordWrapMode())
                scratch.setDefaultTextOption(option)
                scratch.setPlainText(self._text)
                scratch.setTextWidth(text_width)
                natural_h = max(line_h + 4, math.ceil(scratch.size().height()) + 4)
                if natural_h > max_details_h:
                    scrolls = True
                    details_h = max_details_h
                else:
                    scrolls = False
                    details_h = natural_h
            policy = (Qt.ScrollBarPolicy.ScrollBarAsNeeded if scrolls
                      else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            if self.details.verticalScrollBarPolicy() != policy:
                self.details.setVerticalScrollBarPolicy(policy)
            self._layout.invalidate()
            self._layout.activate()
            min_h = self._layout.minimumSize().height()
            self._full_height = max(min_h, min(available, overhead + details_h))
        full_height = self._full_height
        if self.body.size().width() != width or self.body.height() != full_height:
            self.body.setGeometry(0, 0, width, full_height)
            self.body.layout().activate()
        title = self.title.fontMetrics().elidedText(
            self._title,
            Qt.TextElideMode.ElideRight, max(20, width - 2 * ui_px(MARGIN_X) - 2))
        if title != self.title.text():
            self.title.setText(title)
        height = round(full_height * self.progress)
        bottom = anchor.y() - round(ui_px(CARD_GAP) * self.progress)
        self.setGeometry(anchor.x(), bottom - height, width, height)
        self.body.setVisible(height > ui_px(18))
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
        labels = {
            'allow_once': '允许本次',
            'allow_session': '允许本会话',
            'allow_always': '始终允许',
        }
        callbacks = {
            'allow_once': self.accept,
            'allow_session': lambda: self.answer('allow_session'),
            'allow_always': lambda: self.answer('allow_always'),
        }
        connecting = getattr(self.request, 'category', '') == 'mcp_server'
        tooltips = {
            'allow_once': '仅本次执行',
            'allow_session': '仅当前会话有效',
            'allow_always': '永久信任该服务的当前配置' if connecting else '永久，仅限此次参数',
        }
        raw_options = tuple(getattr(self.request, 'options', APPROVAL_DECISIONS))
        allow_options = [opt for opt in raw_options if opt in labels]
        if not allow_options:
            allow_options = ['allow_once']
        entries = [(labels[opt], callbacks[opt]) for opt in allow_options]
        menu = GlassSessionPopup(self.scope_button, entries, width=136, compact=True)
        for index, opt in enumerate(allow_options):
            menu.rows[index].setToolTip(tooltips[opt])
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
        self.suspended_at = weakref.WeakKeyDictionary()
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
            self.suspended_at.pop(future, None)
            if future.done() or loop.is_closed():
                continue
            if identity != self._identity():
                _resolve(future, loop, 'deny')
                continue
            from codepulse.desktop.chat.desktop_clarification import close_question
            close_question(self.owner)
            self.identity = identity
            self.current = ApprovalCard(self.owner, request, future, loop, self._finished)
            self.owner._permission_dialogs.add(self.current)
            return
        self.timer.stop()

    def _finished(self, card):
        self.suspended_at.pop(card.future, None)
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
            self.suspended_at.pop(card.future, None)
            card.dispose(cancel=True)

    def cancel_all(self):
        self.timer.stop()
        for _request, future, loop, _identity in self.pending:
            _resolve(future, loop, 'deny')
        self.pending.clear()
        self.suspended_at.clear()
        if self.current is not None:
            self.current.dispose(cancel=True)

    def drop(self, identity):
        """Reject and remove all queued or active requests belonging to ``identity``."""
        kept = deque()
        for request, future, loop, item_identity in self.pending:
            if item_identity == identity:
                _resolve(future, loop, 'deny')
                self.suspended_at.pop(future, None)
            else:
                kept.append((request, future, loop, item_identity))
        self.pending = kept
        if self.current is not None and self.current.identity == identity:
            self.suspended_at.pop(self.current.future, None)
            self.current.dispose(cancel=True)
        if self.current is None and not self.pending:
            self.timer.stop()

    def suspend(self):
        """Hide this session's requests without making an authorization decision."""
        self.timer.stop()
        now = time.monotonic()
        requests = []
        card = self.current
        if card is not None:
            if card.decision is None:
                self.suspended_at[card.future] = now
                requests.append((card.request, card.future, card.loop))
            card.dispose(suspend=True)
        for request, future, loop, _identity in self.pending:
            self.suspended_at[future] = now
            requests.append((request, future, loop))
        self.pending.clear()
        return requests
