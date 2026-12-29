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
from codepulse.desktop.theme.svg_icon import render_svg, wrap_body
from codepulse.desktop.chat.desktop_thinking import ThinkingLabel
from codepulse.llm.errors import looks_like_prompt_too_long


_QUOTA_MESSAGE = '模型额度不足，请充值或切换模型。'
_AUTH_MESSAGE = '模型认证失败，请检查 API 密钥。'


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
    if status == '402' or code == 'quota' or contains('quota exhausted', 'insufficient_quota', 'insufficient balance',
                                  'insufficient funds', 'allocationquota', 'credit balance',
                                  '余额不足', '额度不足', '额度耗尽', '余额耗尽'):
        return _QUOTA_MESSAGE
    if status == '401' or contains('authentication', 'invalid_api_key', 'invalid api key',
                                   'incorrect api key', '密钥无效', '认证失败'):
        return _AUTH_MESSAGE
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
            return '工具调用参数被截断，本次操作未执行。请分步重试。'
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
    """Format technical diagnostics for retry context and copying."""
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
    # 兼容接口可能把 JSON 或 Python 字典拼在异常文本里。只提取展示字段。
    if has_distinct_message and '{' in message:
        clean = _sanitize_diagnostic_text(message, limit=4096)
        detail = re.search(r"""["']message["']\s*:\s*(["'])(.*?)\1(?=\s*[,}])""", clean, re.S)
        if detail:
            endpoint = re.search(r'端点[：:]\s*([\w.-]+(?::\d+)?)', clean)
            http = re.search(r'Error code:\s*(\d{3})\b', clean, re.I)
            request = re.search(r"""request[_ -]?id["']?\s*[:=]\s*["']?([\w.-]+)""", clean, re.I)
            status = status or (http[1] if http else '')
            if endpoint:
                lines.append('服务地址：' + endpoint[1])
            if status:
                lines.append('状态码：HTTP ' + status)
            reason = re.sub(r'\s*\(request[_ -]?id\s*[:=][^()]*\)', '', detail[2], flags=re.I).strip()
            if reason:
                lines.append('服务提示：' + _sanitize_diagnostic_text(reason))
            if request:
                lines.append('请求编号：' + request[1])
            if lines:
                return '\n'.join(lines)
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


_WARNING_ICON_BODY = (
    '<path d="M10.45 4.4 2.7 17.8a1.8 1.8 0 0 0 1.56 2.7h15.48a1.8 1.8 0 0 0 1.56-2.7L13.55 4.4a1.8 1.8 0 0 0-3.1 0Z"/>'
    '<path d="M12 9.4v4"/>'
    '<circle cx="12" cy="16.6" r="0.95" fill="currentColor" stroke="none"/>'
)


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

    FONT_SIZE = 11.5
    FONT_WEIGHT = 500
    PAD_X = 11
    MIN_WIDTH = 64
    HEIGHT = 24

    def __init__(self, text: str = '继续尝试', parent=None):
        super().__init__(text, parent)
        self.setObjectName('retryNoticeAction')
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFont(self._label_font())
        typography.set_ui_height(self, self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def _label_font(self):
        return ui.ui_font(self.FONT_SIZE, self.FONT_WEIGHT, tracking=0)

    def setText(self, text: str):
        super().setText(text)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        fm = QFontMetricsF(self._label_font())
        pad_x = typography.ui_px(self.PAD_X)
        width = round(fm.horizontalAdvance(self.text()) + pad_x * 2)
        return QSize(max(typography.ui_px(self.MIN_WIDTH), width), typography.ui_px(self.HEIGHT))

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.updateGeometry()
            self.update()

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
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            theme.paint_surface(painter, self.rect(), 7, fill=fill, border=border)
            font = self._label_font()
            painter.setFont(font)
            painter.setPen(fg)
            fm = QFontMetricsF(font)
            text = self.text()
            text_w = fm.horizontalAdvance(text)
            text_x = max(0.0, (self.width() - text_w) / 2.0)
            typography.draw_text_centred(painter, QRectF(text_x, 0.0, text_w + 2.0, self.height()), text)


class _RetryDismissButton(ui.KeyboardFocusMixin, ui.HoverSuppressionMixin, QPushButton):
    """Quiet ghost text button paired cleanly beside the retry action."""

    FONT_SIZE = 11.5
    FONT_WEIGHT = 400
    PAD_X = 8
    MIN_WIDTH = 36
    HEIGHT = 24

    def __init__(self, parent=None):
        super().__init__('忽略', parent)
        self.setObjectName('retryNoticeDismiss')
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFont(self._label_font())
        typography.set_ui_height(self, self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setToolTip('关闭')
        self.setAccessibleName('关闭重试提示')

    def _label_font(self):
        return ui.ui_font(self.FONT_SIZE, self.FONT_WEIGHT, tracking=0)

    def sizeHint(self) -> QSize:
        fm = QFontMetricsF(self._label_font())
        pad_x = typography.ui_px(self.PAD_X)
        width = round(fm.horizontalAdvance(self.text()) + pad_x * 2)
        return QSize(max(typography.ui_px(self.MIN_WIDTH), width), typography.ui_px(self.HEIGHT))

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.updateGeometry()
            self.update()

    def paintEvent(self, event):
        active = self.hover_is_visible() or self.paints_keyboard_focus()
        pressed = self.isDown()
        dark = theme.is_dark()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            if active or pressed:
                bg = QColor(255, 255, 255, 20 if pressed else 12) if dark else QColor(0, 0, 0, 16 if pressed else 9)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bg)
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 7.0, 7.0)
            fg = theme.token_color('ink' if active else 'muted')
            font = self._label_font()
            painter.setFont(font)
            painter.setPen(fg)
            fm = QFontMetricsF(font)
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
            'QLabel#retryNoticeBadge { background:transparent; border:0; }',
        )
        theme.style_widget(
            self.title_label,
            'QLabel#retryNoticeTitle { color:@ink; background:transparent; border:0; font-size:13px; font-weight:500; }',
        )
        theme.style_widget(
            self.subtitle_label,
            'QLabel#retryNoticeSubtitle { color:@muted; background:transparent; border:0; font-size:12px; font-weight:400; }',
        )
        theme.style_widget(
            self.dismiss_button,
            f'QPushButton#retryNoticeDismiss {{ background:transparent; border:0; padding:0;'
            f' font-size:{_RetryDismissButton.FONT_SIZE}px; font-weight:{_RetryDismissButton.FONT_WEIGHT}; }}',
        )
        theme.style_widget(
            self.retry_button,
            f'QPushButton#retryNoticeAction {{ background:transparent; border:0; padding:0;'
            f' font-size:{_RetryPrimaryButton.FONT_SIZE}px; font-weight:{_RetryPrimaryButton.FONT_WEIGHT}; }}',
        )
        self.dismiss_button.updateGeometry()
        self.retry_button.updateGeometry()
        self.badge.update()
        self.retry_button.update()
        self.dismiss_button.update()
        self._sync_responsive_layout()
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


class TurnFailureCard(QFrame):
    """Plain failure message; copying uses the message footer action."""
    changed = Signal()
    retryRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('turnFailure')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._retryable = self._is_truncation = self._has_progress = False
        self.provider_action = None
        self._progress_prefix = ''
        self.diagnostics = ''
        self._copy_text = ''
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(0)
        line = QHBoxLayout()
        self._message_line = line
        line.setSpacing(4)
        layout.addLayout(line)
        self.details = QLabel(self)
        self.details.setObjectName('turnFailureTitle')
        self.details.setFont(ui.ui_font(14, 400, tracking=0))
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        line.addWidget(self.details)
        line.addStretch(1)
        self.sync_theme()

    def sync_theme(self):
        theme.style_widget(
            self,
            'QFrame#turnFailure, QFrame#turnFailure QLabel { background:transparent; border:0; }'
            'QLabel#turnFailureTitle { color:@danger; font-size:14px; font-weight:400; }',
        )

    def _fit_message(self):
        available = self.width()
        wrap = self.details.fontMetrics().horizontalAdvance(self.details.text()) + 2 > available
        if self.details.wordWrap() != wrap:
            self.details.setWordWrap(wrap)
            self._message_line.setStretch(0, int(wrap))
            self._message_line.setStretch(1, int(not wrap))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_message()

    @property
    def copy_text(self) -> str:
        return self._copy_text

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
        if self.provider_action == 'switch_model':
            return '切换模型'
        if self.provider_action == 'settings':
            return '前往设置'
        if self._has_progress:
            return '从中断处继续'
        if self._is_truncation:
            return '换策略重试'
        return '继续尝试'

    def set_progress(self, summary: str = '', *, has_progress: bool | None = None):
        prefix = (summary or '').strip()
        flag = bool(prefix) if has_progress is None else bool(has_progress)
        if prefix == self._progress_prefix and flag == self._has_progress:
            return
        self._progress_prefix = prefix
        self._has_progress = flag
        self.update()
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
        self.provider_action = {_QUOTA_MESSAGE: 'switch_model', _AUTH_MESSAGE: 'settings'}.get(summary)
        self._is_truncation = is_truncation
        from codepulse.secret_guard import redact

        self.details.setText(summary)
        self._fit_message()
        self.diagnostics = failure_diagnostics(error, summary)
        # Preserve the complete provider message for support, including long request IDs.
        parts = [summary]
        metadata = failure_diagnostics({**error, 'message': ''})
        if metadata:
            parts.append(metadata)
        if raw_message and raw_message != summary:
            parts.append(_sanitize_diagnostic_text(raw_message, limit=len(raw_message) + 1))
        self._copy_text = redact('\n'.join(filter(None, parts)))[0]
        self.setAccessibleName(summary)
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
    """A footer text sweep, without touching the text document."""
    SWEEP_SECONDS = 2.2
    LABELS = {'preparing': '正在准备', 'model_requesting': '思考中…',
              'model_streaming': '生成回复中', 'model_done': '生成完成', 'idle': ''}
    LIVE = frozenset({'preparing', 'model_requesting', 'model_streaming'})

    def __init__(self, text='', parent=None):
        super().__init__(text, parent)
        self._phase_started = time.monotonic()
        self._wait_started = None
        self.elapsed_origin = None
        self.show_elapsed = True
        self.phase = 'idle'
        self.retry = None

    def set_retry(self, retry):
        self.retry = retry
        self._wait_started = time.monotonic()
        ThinkingLabel.start(self, self._retry_text())

    def _retry_text(self):
        retry = self.retry
        if retry.retry_at is None:
            text = f'正在重新连接 · {retry.attempt}/{retry.limit}'
            if self.show_elapsed and self._wait_started is not None:
                seconds = int(time.monotonic() - self._wait_started)
                if seconds >= 10:
                    text += f' · {seconds}s'
            return text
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
        self._wait_started = None
        super().start(text)

    def start_wait(self, text, since):
        self.start(text)
        self._wait_started = since

    def show_status(self, text):
        self.retry = None
        self._wait_started = None
        super().show_status(text)

    def elapsed_text(self):
        if self._wait_started is not None:
            return span_text(time.monotonic() - self._wait_started)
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
        painter.setFont(self.font())
        raw_text = self.text()+(' · '+self.elapsed_text() if self.show_elapsed and self.retry is None else '')
        text, width = self._shaped_text(raw_text, max(0, self.width()))
        if self._shimmer:
            band = max(24., width*.65)
            progress = ((now-self._started)/self.SWEEP_SECONDS) % 1.
            left = -band+(width+band)*progress
            sweep = QLinearGradient(left, 0, left+band, 0)
            sweep.setColorAt(0, muted_color)
            sweep.setColorAt(.5, ink_color)
            sweep.setColorAt(1, muted_color)
            painter.setPen(QPen(QBrush(sweep), 1))
        else:
            painter.setPen(muted_color)
        typography.draw_text_centred(painter, QRectF(0, 0, max(0, self.width()), self.height()),
                                     text)
