"""Native presentation components for the WorkBuddy display contract."""
import math
import re
import time

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFontMetricsF, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_spinner import PERIOD as SPIN_PERIOD, paint_spinner
from codepulse.desktop.theme.svg_icon import render_svg, wrap_body
from codepulse.desktop.chat.desktop_thinking import ThinkingLabel
from codepulse.llm.errors import looks_like_prompt_too_long


def failure_text(error):
    """Summarize provider diagnostics for display without changing saved errors."""
    message = str(error.get('message') or '').strip()
    code = str(error.get('code') or '').lower()
    normalized = f'{code} {message.lower()}'
    status = str(error.get('status_code') or error.get('status') or '')
    match = re.search(
        r'(?:error code|status(?:[ _]code)?|http|返回|状态码)[\s\"\x27:：=]*(\d{3})\b', normalized)
    if not status:
        status = code if code.isdigit() else match.group(1) if match else ''

    def contains(*terms):
        return any(term in normalized for term in terms)

    # Quota failures can also arrive as 403/429; prefer the specific cause.
    if code == 'quota' or contains('quota exhausted', 'insufficient_quota', 'insufficient balance',
                                  'insufficient funds', 'allocationquota', 'credit balance',
                                  '余额不足', '额度不足', '额度耗尽', '余额耗尽'):
        return '模型额度不足，请充值或切换模型。'
    if status == '401' or contains('authentication', 'invalid_api_key', 'invalid api key',
                                   'incorrect api key', '密钥无效', '认证失败'):
        return '模型认证失败，请检查 API 密钥。'
    if looks_like_prompt_too_long(normalized) or contains('对话内容过长', '上下文超限'):
        return '对话内容过长，请压缩对话或新建任务。'
    if contains('model_not_found', 'model not found', '模型不存在'):
        return '模型不可用，请检查模型设置或切换模型。'
    if status == '429' or contains('ratelimit', 'rate_limit', 'rate limit', '限流', '请求过于频繁'):
        return '请求过于频繁，请稍后重试。'
    if contains('content_filter', 'content policy', 'content_policy', '内容审核'):
        return '请求未通过服务审核，请调整内容后重试。'
    if status == '403' or contains('permissiondenied', 'permission_denied'):
        return '暂无模型访问权限，请检查账号或切换模型。'
    if status.startswith('5') or contains('upstreamerror', 'service unavailable', 'overloaded'):
        return '模型服务暂时不可用，请稍后重试。'
    if contains('timeout', 'timed out', '超时'):
        return '请求超时，请稍后重试。'
    if code in {'network', 'transport'} or contains('networkerror', 'connectionerror',
                                                  'connection error', 'connection reset',
                                                  '连接失败', '连接中断', '网络异常'):
        return '网络连接失败，请检查网络后重试。'
    if contains('responseincomplete', '响应不完整', '输出被截断'):
        if contains('思考过程耗尽了单轮输出上限', 'thinking_exhausted'):
            return '思考耗尽单轮输出上限，未生成可续接内容。'
        if contains('工具调用参数') and contains('单轮输出上限', '被截断'):
            return '工具输出超出单轮上限被截断，未完成内容未落盘。'
        if contains('已经是可用上限', '单轮输出上限'):
            return '输出超出单轮上限，已无法继续扩容；请分步完成。'
        return '回复未完整生成，请重试或继续。'
    if status == '400' or contains('invalid_parameter_error', 'invalid_request_error', 'bad_request'):
        return '请求参数或消息格式被模型拒绝，请检查输入内容或切换模型。'
    # Keep useful local notices (e.g. a session save failure), but never echo
    # provider payloads, traceback lines or identifiers into the conversation.
    if (len(message) <= 60 and re.search(r'[\u4e00-\u9fff]', message)
            and not re.search(r'[{}\[\]<>\r\n]|request[_ -]?id|traceback|error code', message, re.I)):
        return message
    return '请求失败，请稍后重试。'


def _sanitize_diagnostic_text(text: str, *, limit: int = 420) -> str:
    """Redact credentials and trim verbose payloads for collapsible error diagnostics."""
    cleaned = re.sub(r'(?i)(bearer\s+)[a-z0-9._\-]{8,}', r'\1***', text)
    cleaned = re.sub(r'\bsk-[a-zA-Z0-9_\-]{10,}\b', 'sk-***', cleaned)
    cleaned = re.sub(r'\s*\n\s*', '\n', cleaned).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit - 1].rstrip() + '…'
    return cleaned


def failure_diagnostics(error, summary: str = '') -> str:
    """Format optional technical diagnostics for the collapsible error drawer."""
    if not isinstance(error, dict):
        return ''
    code = str(error.get('code') or '').strip()
    status = str(error.get('status_code') or error.get('status') or '').strip()
    message = str(error.get('message') or '').strip()
    generic_codes = {'', 'request_error', 'stream_error', 'error'}
    has_distinct_message = bool(message and message != summary)
    has_code = code.lower() not in generic_codes
    if not has_distinct_message and not has_code and not status:
        return ''
    lines = []
    if has_code or status:
        meta = []
        if has_code:
            meta.append(code)
        if status:
            meta.append(f'HTTP {status}')
        lines.append('错误类型：' + ' · '.join(meta))
    if has_distinct_message:
        lines.append('原始信息：' + _sanitize_diagnostic_text(message))
    return '\n'.join(lines)


_ERROR_ICON_BODY = (
    '<circle cx="12" cy="12" r="9.2"/>'
    '<path d="M12 7.8v4.7"/>'
    '<circle cx="12" cy="16" r="0.95" fill="currentColor" stroke="none"/>'
)
_WARNING_ICON_BODY = (
    '<path d="M10.45 4.4 2.7 17.8a1.8 1.8 0 0 0 1.56 2.7h15.48a1.8 1.8 0 0 0 1.56-2.7L13.55 4.4a1.8 1.8 0 0 0-3.1 0Z"/>'
    '<path d="M12 9.4v4"/>'
    '<circle cx="12" cy="16.6" r="0.95" fill="currentColor" stroke="none"/>'
)


class _FailureBadge(QLabel):
    """Minimal inline vector status icon without heavy box framing."""

    ICON_SIZE = 16

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('turnFailureDot')
        self.setFixedSize(self.ICON_SIZE, self.ICON_SIZE)
        self.setProperty('severity', 'error')

    def set_severity(self, severity: str):
        self.setProperty('severity', severity)
        self.update()

    def paintEvent(self, event):
        severity = 'warning' if self.property('severity') == 'warning' else 'error'
        tone_token = 'warning' if severity == 'warning' else 'danger'
        tone = theme.token_color(tone_token)
        icon_body = _WARNING_ICON_BODY if severity == 'warning' else _ERROR_ICON_BODY
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            dpr = ui.paint_device_ratio(painter)
            pixmap = render_svg(
                wrap_body(icon_body, tone.name(), stroke=1.85),
                dpr=dpr,
                width=self.ICON_SIZE,
                height=self.ICON_SIZE,
            )
            painter.drawPixmap(QPointF(0.0, 0.0), pixmap)


class _RetryBadge(QLabel):
    """Crisp bare vector warning icon matching the frameless transcript style."""

    SIZE = 16

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('retryNoticeBadge')
        self.setFixedSize(self.SIZE, self.SIZE)

    def paintEvent(self, event):
        tone = theme.token_color('warning')
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            dpr = ui.paint_device_ratio(painter)
            pixmap = render_svg(
                wrap_body(_WARNING_ICON_BODY, tone.name(), stroke=1.85),
                dpr=dpr,
                width=self.SIZE,
                height=self.SIZE,
            )
            painter.drawPixmap(QPointF(0.0, 0.0), pixmap)


class _RetryPrimaryButton(ui.KeyboardFocusMixin, ui.HoverSuppressionMixin, QPushButton):
    """Understated elevated neutral pill matching TurnSummaryCard and EditNoticeBar."""

    PAD_X = 12
    HEIGHT = 26

    def __init__(self, text: str = '继续尝试', parent=None):
        super().__init__(text, parent)
        self.setObjectName('retryNoticeAction')
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFont(ui.ui_font(12, 500, tracking=0))
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def setText(self, text: str):
        super().setText(text)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        fm = QFontMetricsF(self.font())
        width = round(fm.horizontalAdvance(self.text()) + self.PAD_X * 2)
        return QSize(max(68, width), self.HEIGHT)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, event):
        enabled = self.isEnabled()
        hovered = enabled and self.hover_is_visible()
        pressed = enabled and self.isDown()
        focused = enabled and self.paints_keyboard_focus()
        dark = theme.is_dark()
        if not enabled:
            fill = QColor(0, 0, 0, 0)
            border = theme.token_color('border')
            fg = theme.token_color('faint')
        elif dark:
            fill = theme.token_color('artifact_pressed' if pressed else ('artifact_pill_hover' if hovered or focused else 'artifact_pill_bg'))
            border = theme.token_color('artifact_border_hover' if hovered or focused else 'artifact_border')
            fg = theme.token_color('ink')
        else:
            fill = theme.token_color('artifact_pressed' if pressed else ('artifact_pill_hover' if hovered or focused else 'artifact_pill_bg'))
            border = theme.token_color('artifact_border_hover' if hovered or focused else 'artifact_border')
            fg = theme.token_color('ink')
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            theme.paint_surface(painter, self.rect(), 7, fill=fill, border=border)
            painter.setFont(self.font())
            painter.setPen(fg)
            fm = QFontMetricsF(self.font())
            text = self.text()
            text_w = fm.horizontalAdvance(text)
            text_x = max(0.0, (self.width() - text_w) / 2.0)
            typography.draw_text_centred(painter, QRectF(text_x, 0.0, text_w + 2.0, self.height()), text)


class _RetryDismissButton(ui.KeyboardFocusMixin, ui.HoverSuppressionMixin, QPushButton):
    """Quiet ghost text button paired cleanly beside the retry action."""

    PAD_X = 8
    HEIGHT = 26

    def __init__(self, parent=None):
        super().__init__('忽略', parent)
        self.setObjectName('retryNoticeDismiss')
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFont(ui.ui_font(12, 400, tracking=0))
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setToolTip('关闭提示')
        self.setAccessibleName('关闭重试提示')

    def sizeHint(self) -> QSize:
        fm = QFontMetricsF(self.font())
        width = round(fm.horizontalAdvance(self.text()) + self.PAD_X * 2)
        return QSize(max(40, width), self.HEIGHT)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, event):
        active = self.hover_is_visible() or self.paints_keyboard_focus()
        pressed = self.isDown()
        dark = theme.is_dark()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if active or pressed:
                bg = QColor(255, 255, 255, 20 if pressed else 12) if dark else QColor(0, 0, 0, 16 if pressed else 9)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bg)
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 7.0, 7.0)
            fg = theme.token_color('ink' if active else 'muted')
            painter.setFont(self.font())
            painter.setPen(fg)
            fm = QFontMetricsF(self.font())
            text = self.text()
            text_w = fm.horizontalAdvance(text)
            text_x = max(0.0, (self.width() - text_w) / 2.0)
            typography.draw_text_centred(painter, QRectF(text_x, 0.0, text_w + 2.0, self.height()), text)


class RetryNoticeBar(QFrame):
    """Compact composer-anchored recovery bar harmonized with the composer surface."""

    retryRequested = Signal()
    dismissed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('retryNotice')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._compact_layout = None
        self._summary = ''
        self._subtitle = ''

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 9, 10, 9)
        outer.setSpacing(0)
        self._outer = outer

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(9)
        self._top_row = top_row

        self.badge = _RetryBadge(self)
        top_row.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        self._text_col = text_col

        self.title_label = QLabel('', self)
        self.title_label.setObjectName('retryNoticeTitle')
        self.title_label.setFont(ui.ui_font(13, 500, tracking=0))
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        text_col.addWidget(self.title_label)

        self.subtitle_label = QLabel('', self)
        self.subtitle_label.setObjectName('retryNoticeSubtitle')
        self.subtitle_label.setFont(ui.ui_font(12, 400, tracking=0))
        self.subtitle_label.setTextFormat(Qt.TextFormat.PlainText)
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.hide()
        text_col.addWidget(self.subtitle_label)

        top_row.addLayout(text_col, 1)

        self.actions_bar = QWidget(self)
        self.actions_bar.setObjectName('retryNoticeControls')
        self.actions_bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        actions_row = QHBoxLayout(self.actions_bar)
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(6)

        self.dismiss_button = _RetryDismissButton(self.actions_bar)
        self.dismiss_button.clicked.connect(self.dismissed)
        actions_row.addWidget(self.dismiss_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.retry_button = _RetryPrimaryButton('继续尝试', self.actions_bar)
        self.retry_button.clicked.connect(self.retryRequested)
        actions_row.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignVCenter)

        top_row.addWidget(self.actions_bar, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(top_row)

        self.sync_theme()

    def set_failure(self, *, summary: str, progress: str = '', has_progress: bool = False,
                    retry_label: str = '', enabled: bool = True):
        summary = (summary or '').strip()
        subtitle = (progress or '').strip().rstrip('。；;')
        self._summary = summary
        self._subtitle = subtitle
        self.title_label.setText(summary)
        self.subtitle_label.setText(subtitle)
        self.subtitle_label.setVisible(bool(subtitle))
        label = (retry_label or '').strip() or ('从中断处继续' if has_progress else '继续尝试')
        self.retry_button.setText(label)
        self.retry_button.setEnabled(enabled)
        self.setAccessibleName(summary)
        self._sync_responsive_layout()
        self.updateGeometry()
        self.update()

    def sync_theme(self):
        theme.style_widget(
            self,
            'QFrame#retryNotice { background:transparent; border:0; }'
            'QWidget#retryNoticeControls { background:transparent; border:0; }'
            'QLabel#retryNoticeBadge { background:transparent; border:0; }'
            'QLabel#retryNoticeTitle { color:@ink; background:transparent; border:0; font-size:13px; font-weight:500; }'
            'QLabel#retryNoticeSubtitle { color:@muted; background:transparent; border:0; font-size:12px; }',
        )
        self.badge.update()
        self.retry_button.update()
        self.dismiss_button.update()
        self.update()

    def _single_row_needed(self) -> int:
        margins = self._outer.contentsMargins()
        title_w = QFontMetricsF(self.title_label.font()).horizontalAdvance(self._summary)
        sub_w = (QFontMetricsF(self.subtitle_label.font()).horizontalAdvance(self._subtitle)
                 if self._subtitle else 0.0)
        text_w = round(max(title_w, sub_w))
        return (
            margins.left() + margins.right()
            + self.badge.width() + 9
            + text_w + 14
            + self.actions_bar.sizeHint().width()
        )

    def _sync_responsive_layout(self, width: int | None = None):
        available = self.width() if width is None else width
        compact = bool(available > 0 and available < min(440, self._single_row_needed()))
        if compact == self._compact_layout:
            return
        self._compact_layout = compact
        self._top_row.removeWidget(self.actions_bar)
        self._outer.removeWidget(self.actions_bar)
        if compact:
            self._outer.setSpacing(8)
            self._outer.addWidget(self.actions_bar, 0, Qt.AlignmentFlag.AlignRight)
        else:
            self._outer.setSpacing(0)
            self._top_row.addWidget(self.actions_bar, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._outer.activate()
        self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_responsive_layout(event.size().width())

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange, QEvent.Type.PaletteChange):
            self.badge.update()
            self.retry_button.update()
            self.dismiss_button.update()
            self.update()

    def paintEvent(self, event):
        radius = typography.ui_px(13)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if not theme.paint_animation_surface(self, painter, self.rect(), radius):
                border = 'border_strong' if theme.is_dark() else 'border'
                theme.paint_surface(painter, self.rect(), radius, fill='sheet', border=border)


class _FailureDiagView(QLabel):
    """Quiet frameless monospace diagnostics block aligned to the primary text spine."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('turnFailureDiagView')
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        diag_font = ui.mono_font(12, 400, tracking=0)
        diag_font.setFamilies([*ui.MONO_STACK, *ui.UI_STACK])
        self.setFont(diag_font)


class _FailureDiagToggle(ui.KeyboardFocusMixin, ui.HoverSuppressionMixin, QPushButton):
    """Quiet inline disclosure link with crisp vector chevron."""

    PAD_LEFT = 6
    PAD_RIGHT = 6
    CHEVRON_GAP = 4
    CHEVRON_ROOM = 7
    HEIGHT = 24

    def __init__(self, parent=None):
        super().__init__('查看详情', parent)
        self.setObjectName('turnFailureDiagToggle')
        self.setCheckable(True)
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFont(ui.ui_font(13, 400, tracking=0))
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAccessibleName('查看错误详情')

    def sizeHint(self) -> QSize:
        fm = QFontMetricsF(self.font())
        label_w = max(
            fm.horizontalAdvance(self.text()),
            fm.horizontalAdvance('查看详情'),
            fm.horizontalAdvance('收起详情'),
        )
        width = round(self.PAD_LEFT + label_w + self.CHEVRON_GAP + self.CHEVRON_ROOM + self.PAD_RIGHT)
        return QSize(width, self.HEIGHT)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, event):
        hovered = self.hover_is_visible()
        focused = self.paints_keyboard_focus()
        checked = self.isChecked()
        active = hovered or focused
        dark = theme.is_dark()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if active:
                pill = QColor(255, 255, 255, 14) if dark else QColor(0, 0, 0, 10)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(pill)
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 6.0, 6.0)
            color = theme.token_color('ink' if active else 'muted')
            painter.setFont(self.font())
            painter.setPen(color)
            fm = QFontMetricsF(self.font())
            text = self.text()
            text_w = fm.horizontalAdvance(text)
            text_rect = QRectF(self.PAD_LEFT, 0.0, text_w + 2.0, self.height())
            typography.draw_text_centred(painter, text_rect, text)
            chevron_x = self.PAD_LEFT + text_w + self.CHEVRON_GAP + self.CHEVRON_ROOM / 2.0
            center_y = self.height() / 2.0 + (0.5 if checked else 0.0)
            ui.draw_chevron(
                painter,
                QPointF(chevron_x, center_y),
                size=3.0,
                color=color,
                direction='down' if checked else 'right',
            )


class TurnFailureCard(QFrame):
    """Frameless inline failure record in the chat stream; retry actions live in RetryNoticeBar."""
    changed = Signal()
    retryRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('turnFailure')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._retryable = False
        self._is_truncation = False
        self._has_progress = False
        self._progress_prefix = ''
        self._inline_actions = None

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 4, 0, 4)
        outer.setSpacing(10)
        self._outer = outer

        icon_slot = QVBoxLayout()
        icon_slot.setContentsMargins(0, 4, 0, 0)
        icon_slot.setSpacing(0)
        self.status_dot = _FailureBadge(self)
        icon_slot.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        icon_slot.addStretch()
        outer.addLayout(icon_slot, 0)

        content = QVBoxLayout()
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(0)
        content.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._content = content
        outer.addLayout(content, 1)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(2)
        self._header = header

        self.details = QLabel(self)
        self.details.setObjectName('turnFailureTitle')
        self.details.setFont(ui.ui_font(14, 500, tracking=0))
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.details.setMinimumHeight(24)
        self.details.setWordWrap(False)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        header.addWidget(self.details, 0, Qt.AlignmentFlag.AlignVCenter)
        content.addLayout(header)

        self.actions_bar = QWidget(self)
        self.actions_bar.setObjectName('turnFailureActions')
        self.actions_bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        actions = QHBoxLayout(self.actions_bar)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)

        self.diagnostic_toggle = _FailureDiagToggle(self.actions_bar)
        self.diagnostic_toggle.toggled.connect(self._toggle_diagnostics)
        self.diagnostic_toggle.hide()
        actions.addWidget(self.diagnostic_toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        self.actions_bar.hide()

        self.progress_label = QLabel(self)
        self.progress_label.setObjectName('turnFailureProgress')
        self.progress_label.setTextFormat(Qt.TextFormat.PlainText)
        self.progress_label.setWordWrap(True)
        self.progress_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.progress_label.hide()
        content.addWidget(self.progress_label)

        self.diagnostic_view = _FailureDiagView(self)
        self.diagnostic_view.hide()
        content.addWidget(self.diagnostic_view)

        theme.style_widget(
            self,
            'QFrame#turnFailure { background:transparent; border:0; border-radius:10px; }'
            'QWidget#turnFailureActions { background:transparent; border:0; }'
            'QLabel#turnFailureDot { background:transparent; border:0; }'
            'QLabel#turnFailureTitle { color:@ink; background:transparent; border:0; font-size:14px; font-weight:500; }'
            'QLabel#turnFailureProgress { color:@muted; background:transparent; border:0; font-size:13px; padding-top:4px; }'
            'QPushButton#turnFailureDiagToggle { color:@muted; background:transparent; border:0; font-size:13px; }'
            'QLabel#turnFailureDiagView { color:@muted; background:transparent; border:0;'
            ' padding:8px 0 2px 0; font-size:12px; }',
        )

    @property
    def retryable(self) -> bool:
        return self._retryable

    @property
    def has_progress(self) -> bool:
        return self._has_progress

    @property
    def progress_prefix(self) -> str:
        return self._progress_prefix

    @property
    def retry_label(self) -> str:
        if self._has_progress:
            return '从中断处继续'
        if self._is_truncation:
            return '换策略重试'
        return '继续尝试'

    def paintEvent(self, event):
        super().paintEvent(event)
        has_sub_rows = (
            not self.progress_label.isHidden()
            or not self.diagnostic_view.isHidden()
            or (not self.actions_bar.isHidden() and not (self._inline_actions and self._inline_actions[0]))
        )
        if not has_sub_rows:
            return
        icon_rect = self.status_dot.geometry()
        top = icon_rect.bottom() + 7.0
        bottom = self.height() - self._outer.contentsMargins().bottom() - 3.0
        if bottom - top < 8.0:
            return
        tone = theme.token_color('warning' if self._retryable else 'danger')
        base = theme.token_color('border_strong')
        dark = theme.is_dark()
        rail = QColor(
            round(base.red() * 0.72 + tone.red() * 0.28),
            round(base.green() * 0.72 + tone.green() * 0.28),
            round(base.blue() * 0.72 + tone.blue() * 0.28),
            145 if dark else 135,
        )
        cx = icon_rect.left() + icon_rect.width() / 2.0
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rail)
            painter.drawRoundedRect(QRectF(cx - 0.75, top, 1.5, bottom - top), 0.75, 0.75)

    def _title_width(self) -> int:
        return round(max(
            QFontMetricsF(self.details.font()).horizontalAdvance(self.details.text()),
            QFontMetricsF(ui.ui_font(14, 500, tracking=0)).horizontalAdvance(self.details.text()),
        ))

    def _single_row_width(self) -> int:
        margins = self._outer.contentsMargins()
        spacing = max(0, self._outer.spacing())
        title_w = self._title_width()
        actions_w = self.actions_bar.sizeHint().width() if not self.actions_bar.isHidden() else 0
        width = margins.left() + margins.right() + self.status_dot.width() + spacing + title_w + 8
        if actions_w:
            width += max(0, self._header.spacing()) + actions_w
        return width

    def _clear_header_trailing(self) -> None:
        while self._header.count() > 1:
            item = self._header.takeAt(self._header.count() - 1)
            if item.widget() is None:
                del item

    def _sync_responsive_layout(self, width: int | None = None) -> None:
        available = self.width() if width is None else width
        has_actions = not self.actions_bar.isHidden()
        margins = self._outer.contentsMargins()
        spacing = max(0, self._outer.spacing())
        content_avail = available - margins.left() - margins.right() - self.status_dot.width() - spacing
        needs_wrap = bool(available > 0 and content_avail > 0 and self._title_width() > content_avail)
        inline = bool(
            has_actions
            and not needs_wrap
            and (available <= 0 or available >= self._single_row_width())
        )
        state = (inline, needs_wrap)
        if state == self._inline_actions:
            return
        self._inline_actions = state
        self._clear_header_trailing()
        self._content.removeWidget(self.actions_bar)
        if inline:
            self.details.setWordWrap(False)
            self.details.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.details.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
            self._header.setStretch(0, 0)
            self.actions_bar.layout().setContentsMargins(0, 0, 0, 0)
            self._header.addWidget(self.actions_bar, 0, Qt.AlignmentFlag.AlignVCenter)
            self._header.addStretch(1)
        else:
            self.details.setWordWrap(needs_wrap)
            self.details.setAlignment(
                Qt.AlignmentFlag.AlignLeft | (Qt.AlignmentFlag.AlignTop if needs_wrap else Qt.AlignmentFlag.AlignVCenter)
            )
            self.details.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            self._header.setStretch(0, 1)
            self.actions_bar.layout().setContentsMargins(0, 4, 0, 0)
            diag_idx = self._content.indexOf(self.diagnostic_view)
            self._content.insertWidget(diag_idx, self.actions_bar, 0, Qt.AlignmentFlag.AlignLeft)
        self._outer.activate()
        self.updateGeometry()
        self.update()
        self.changed.emit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_responsive_layout(event.size().width())

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange, QEvent.Type.PaletteChange):
            self.update()
            self.status_dot.update()
            self.diagnostic_toggle.update()
            self.diagnostic_view.update()

    def _toggle_diagnostics(self, checked):
        with ui.disclosure_batch(self, anchor=self.diagnostic_toggle):
            self.diagnostic_toggle.setText('收起详情' if checked else '查看详情')
            self.diagnostic_toggle.setAccessibleName('收起错误详情' if checked else '查看错误详情')
            self.diagnostic_view.setVisible(checked and bool(self.diagnostic_view.text()))
            self.diagnostic_toggle.update()
            self.updateGeometry()
            self.update()
            self.changed.emit()

    def _refresh_progress_ui(self):
        if self._progress_prefix:
            self.progress_label.setText(self._progress_prefix)
            self.progress_label.show()
        else:
            self.progress_label.clear()
            self.progress_label.hide()
        self.actions_bar.setVisible(bool(self.diagnostic_view.text()))
        self._sync_responsive_layout()

    def set_progress(self, summary: str = '', *, has_progress: bool | None = None):
        prefix = (summary or '').strip()
        flag = bool(prefix) if has_progress is None else bool(has_progress)
        if prefix == self._progress_prefix and flag == self._has_progress:
            return
        self._progress_prefix = prefix
        self._has_progress = flag
        self._refresh_progress_ui()
        self.changed.emit()

    def set_error(self, error):
        summary = failure_text(error)
        truncation_prefixes = ('思考耗尽单轮输出上限', '工具输出超出单轮上限', '输出超出单轮上限', '回复未完整生成')
        is_truncation = summary.startswith(truncation_prefixes)
        retryable = summary.startswith(('网络连接失败', '模型服务暂时不可用',
            '请求超时', '请求过于频繁', *truncation_prefixes))
        raw_message = str(error.get('message') or '')
        retries = error.get('retries')
        if is_truncation and summary != '回复未完整生成，请重试或继续。':
            if isinstance(retries, int) and not isinstance(retries, bool) and retries > 0:
                summary = f'{summary.rstrip("。")}（已自动重试 {retries} 次）。'
            else:
                exhausted = re.search(r'已自动重试\s+(\d+)\s*次', raw_message)
                if exhausted and '本轮累计' not in raw_message:
                    summary = f'{summary.rstrip("。")}（已自动重试 {exhausted[1]} 次）。'
        elif isinstance(retries, int) and not isinstance(retries, bool) and retries > 0 and retryable:
            summary = f'{summary.split("，", 1)[0]}，已自动重试 {retries} 次。'
        else:
            exhausted = re.search(r'已自动重试\s+(\d+)\s*次', raw_message)
            if exhausted and retryable and '本轮累计' not in raw_message:
                summary = f'{summary.split("，", 1)[0]}，已自动重试 {exhausted[1]} 次。'
        self._retryable = retryable
        self._is_truncation = is_truncation
        self.details.setText(summary)
        severity = 'warning' if retryable else 'error'
        self.status_dot.set_severity(severity)
        diag = failure_diagnostics(error, summary)
        self.diagnostic_view.setText(diag)
        has_diag = bool(diag)
        self.diagnostic_toggle.setVisible(has_diag)
        if not has_diag:
            self.diagnostic_toggle.setChecked(False)
            self.diagnostic_view.hide()
        else:
            self.diagnostic_view.setVisible(self.diagnostic_toggle.isChecked())
        self._refresh_progress_ui()
        self.setAccessibleName(self.details.text())
        self.show()
        self.update()
        self.changed.emit()


def span_text(seconds, *, precise=False):
    """耗时统一使用英文单位：``12s`` / ``1m 5s`` / ``1h 2m 5s``。

    ``precise`` 用于单段耗时（思考块、工具调用）：10 秒内保留一位小数，
    否则「刚想了 0 秒」和「想了 1 秒」读起来没差别。整轮总耗时不用它。
    """
    seconds = max(0.0, float(seconds))
    if precise and seconds < 10:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


class PhaseBar(ThinkingLabel):
    """A footer spinner and text sweep, without touching the text document."""
    SWEEP_SECONDS = 2.2
    LABELS = {'preparing': '正在准备', 'model_requesting': '思考中…',
              'model_streaming': '生成回复中', 'model_done': '生成完成', 'idle': ''}
    LIVE = frozenset({'preparing', 'model_requesting', 'model_streaming'})

    def __init__(self, text='', parent=None):
        super().__init__(text, parent)
        self._phase_started = time.monotonic()
        self.elapsed_origin = None
        self.show_elapsed = True
        self.phase = 'idle'
        self.retry = None

    def set_retry(self, retry):
        self.retry = retry
        ThinkingLabel.start(self, self._retry_text())

    def _retry_text(self):
        retry = self.retry
        if retry.retry_at is None:
            return f'正在重新连接 · {retry.attempt}/{retry.limit}'
        remaining = max(0, math.ceil(retry.retry_at - time.monotonic()))
        wait = f'{remaining}s 后重试' if remaining else '等待重新连接'
        return f'{retry.reason} · {wait} · {retry.attempt}/{retry.limit}'

    def _tick(self):
        if self.retry is not None:
            text = self._retry_text()
            if text != self.text():
                self.setText(text)
        super()._tick()

    def start(self, text):
        self.retry = None
        super().start(text)

    def show_status(self, text):
        self.retry = None
        super().show_status(text)

    def elapsed_text(self):
        origin = self.elapsed_origin if self.elapsed_origin is not None else self._phase_started
        # 这里量的是**当前这一段**（等待响应 / 思考 / 执行工具）走了多久，
        # 不是整轮总耗时；整轮的总数在上面那行「已处理 X分Y秒」里。
        return span_text(time.monotonic()-origin)

    def set_phase(self, phase):
        if self.retry is not None and phase != 'idle':
            return
        # 计时只在「进入一轮」时归零。原来只认 idle→preparing 这一条路径，
        # 一轮直接从 model_requesting 起步（或上一个相位还没回 idle）时，
        # 秒数会从控件构造那一刻一直累加，于是出现「等待模型响应 · 1460s」
        # 这种比整轮耗时还大的读数。判定改成：从非活跃相位进入活跃相位就重置。
        if phase in self.LIVE and self.phase not in self.LIVE:
            self._phase_started = time.monotonic()
        self.phase = phase
        text = self.LABELS[phase]
        if phase in self.LIVE:
            self.start(text)
        else:
            self.show_status(text)

    def sizeHint(self):
        size = super().sizeHint()
        self._reserved_width = max(getattr(self, '_reserved_width', 230), size.width()+95)
        size.setWidth(self._reserved_width)
        return size

    def paintEvent(self, event):
        with QPainter(self) as painter:
            self._paint_contents(painter)

    def _paint_contents(self, painter, *, muted=None, ink=None):
        if not self._shimmer and self.elapsed_origin is None:
            return super()._paint_contents(painter, muted=muted, ink=ink)
        now = time.monotonic()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._fade_started is not None:
            painter.setOpacity(max(0., 1-(now-self._fade_started)/self.FADE_SECONDS))
        muted_color = muted if muted is not None else theme.color(typography.MUTED)
        ink_color = ink if ink is not None else theme.color(typography.INK)
        if self._shimmer:
            # 14px / 0.8s conic 渐变尾迹加载环，与侧栏会话列表同款。
            ring = QRectF(1, (self.height() - 14) / 2, 14, 14)
            # 计算单圈归一相位，避免时钟长期运行或时钟跳变后旋转角溢出。
            phase = ((now - self._started) / SPIN_PERIOD) % 1.0
            paint_spinner(painter, ring, ink_color, phase, thickness=1.5, head=True)
        painter.setFont(self.font())
        raw_text = self.text()+(' · '+self.elapsed_text() if self.show_elapsed and self.retry is None else '')
        inset = 24 if self._shimmer else 0
        text, width = self._shaped_text(raw_text, max(0, self.width()-inset))
        if self._shimmer:
            band = max(24., width*.65)
            progress = ((now-self._started)/self.SWEEP_SECONDS) % 1.
            left = inset-band+(width+band)*progress
            sweep = QLinearGradient(left, 0, left+band, 0)
            sweep.setColorAt(0, muted_color)
            sweep.setColorAt(.5, ink_color)
            sweep.setColorAt(1, muted_color)
            painter.setPen(QPen(QBrush(sweep), 1))
        else:
            painter.setPen(muted_color)
        typography.draw_text_centred(painter, QRectF(inset, 0, max(0, self.width()-inset), self.height()),
                                     text)
