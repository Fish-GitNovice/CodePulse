"""Native presentation components for the WorkBuddy display contract."""
import math
import re
import time

from PySide6.QtCore import Qt, QRectF, Signal
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_thinking import ThinkingLabel
from .llm.errors import looks_like_prompt_too_long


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


class TurnFailureCard(QFrame):
    """Structured failure card with progress context, diagnostics drawer, and continuation."""
    changed = Signal()
    retryRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('turnFailure')
        self._retryable = False
        self._has_progress = False
        self._progress_prefix = ''
        rows = QVBoxLayout(self)
        rows.setContentsMargins(14, 11, 14, 11)
        rows.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        self.status_dot = QLabel(self)
        self.status_dot.setObjectName('turnFailureDot')
        self.status_dot.setFixedSize(8, 8)
        self.status_dot.setProperty('severity', 'error')
        header.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignVCenter)

        self.details = QLabel(self)
        self.details.setObjectName('turnFailureTitle')
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        header.addWidget(self.details, 1)
        rows.addLayout(header)

        self.progress_label = QLabel(self)
        self.progress_label.setObjectName('turnFailureProgress')
        self.progress_label.setTextFormat(Qt.TextFormat.PlainText)
        self.progress_label.setWordWrap(True)
        self.progress_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.progress_label.hide()
        rows.addWidget(self.progress_label)

        self.actions_bar = QWidget(self)
        self.actions_bar.setObjectName('turnFailureActions')
        actions = QHBoxLayout(self.actions_bar)
        actions.setContentsMargins(0, 2, 0, 0)
        actions.setSpacing(10)

        self.retry_button = QPushButton('继续尝试', self.actions_bar)
        self.retry_button.setObjectName('turnFailureRetry')
        self.retry_button.clicked.connect(self.retryRequested)
        self.retry_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_button.setFixedHeight(28)
        self.retry_button.hide()
        actions.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.diagnostic_toggle = QPushButton('查看错误详情 ›', self.actions_bar)
        self.diagnostic_toggle.setObjectName('turnFailureDiagToggle')
        self.diagnostic_toggle.setCheckable(True)
        self.diagnostic_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.diagnostic_toggle.toggled.connect(self._toggle_diagnostics)
        self.diagnostic_toggle.hide()
        actions.addWidget(self.diagnostic_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        actions.addStretch()
        self.actions_bar.hide()
        rows.addWidget(self.actions_bar)

        self.diagnostic_view = QLabel(self)
        self.diagnostic_view.setObjectName('turnFailureDiagView')
        self.diagnostic_view.setTextFormat(Qt.TextFormat.PlainText)
        self.diagnostic_view.setWordWrap(True)
        self.diagnostic_view.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.diagnostic_view.hide()
        rows.addWidget(self.diagnostic_view)

        theme.style_widget(
            self,
            'QFrame#turnFailure { background:@artifact_bg; border:1px solid @artifact_border; border-radius:10px; }'
            'QWidget#turnFailureActions { background:transparent; border:0; }'
            'QLabel#turnFailureDot { background:@danger; border-radius:4px; border:0; }'
            'QLabel#turnFailureDot[severity="warning"] { background:@warning; }'
            'QLabel#turnFailureTitle { color:@ink; background:transparent; border:0; font-size:14px; font-weight:500; }'
            'QLabel#turnFailureProgress { color:@muted; background:transparent; border:0; font-size:13px; padding-left:16px; }'
            'QPushButton#turnFailureRetry { border:1px solid @artifact_border; border-radius:8px;'
            ' padding:0 12px 1px 12px; font-size:13px; color:@ink; background:@artifact_pill_bg; }'
            'QPushButton#turnFailureRetry:hover { background:@artifact_pill_hover; border-color:@artifact_border_hover; }'
            'QPushButton#turnFailureRetry:disabled { color:@faint; background:transparent; }'
            'QPushButton#turnFailureDiagToggle { color:@muted; background:transparent; border:0; padding:2px 0; font-size:12px; }'
            'QPushButton#turnFailureDiagToggle:hover { color:@ink; }'
            'QLabel#turnFailureDiagView { color:@muted; background:transparent; border:0;'
            ' border-top:1px solid @artifact_border; padding-top:8px; margin-top:2px; font-size:12px; }',
        )

    def _toggle_diagnostics(self, checked):
        self.diagnostic_toggle.setText('收起错误详情 ⌄' if checked else '查看错误详情 ›')
        self.diagnostic_view.setVisible(checked and bool(self.diagnostic_view.text()))
        self.changed.emit()

    def _refresh_progress_ui(self):
        if self._progress_prefix:
            suffix = '已完成进度已保留，可从中断处继续。' if self._retryable else '已完成进度已保留。'
            sep = '；' if not self._progress_prefix.endswith(('。', '；')) else ''
            self.progress_label.setText(f'{self._progress_prefix}{sep}{suffix}')
            self.progress_label.show()
        elif self._has_progress:
            self.progress_label.setText(
                '当前执行记录已保留，可从中断处继续。' if self._retryable else '当前执行记录已保留。'
            )
            self.progress_label.show()
        else:
            self.progress_label.clear()
            self.progress_label.hide()
        self.retry_button.setText('从中断处继续' if self._has_progress else '继续尝试')
        self.actions_bar.setVisible(self._retryable or bool(self.diagnostic_view.text()))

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
        retryable = summary.startswith(('网络连接失败', '模型服务暂时不可用',
            '请求超时', '请求过于频繁', '回复未完整生成'))
        raw_message = str(error.get('message') or '')
        cum_exhausted = re.search(r'本轮累计已自动重试\s+(\d+)\s*次', raw_message)
        exhausted = re.search(r'已自动重试\s+(\d+)\s*次', raw_message)
        if cum_exhausted and retryable:
            summary = f'{summary.split("，", 1)[0]}，本轮累计已自动重试 {cum_exhausted[1]} 次。'
        elif exhausted and retryable:
            summary = f'{summary.split("，", 1)[0]}，已自动重试 {exhausted[1]} 次。'
        self._retryable = retryable
        self.details.setText(summary)
        self.status_dot.setProperty('severity', 'warning' if retryable else 'error')
        self.status_dot.style().unpolish(self.status_dot)
        self.status_dot.style().polish(self.status_dot)
        self.retry_button.setVisible(retryable)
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


class PlanCard(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = QVBoxLayout(self)
        self.rows.setContentsMargins(12, 10, 12, 10)
        self.rows.setSpacing(6)
        self.steps = ()
        self.setObjectName('streamPlanCard')
        theme.style_widget(self, 'QFrame#streamPlanCard { border:1px solid rgba(110,140,170,65); border-radius:10px; background:rgba(110,140,170,12); }')
        self.hide()

    def set_steps(self, steps):
        if steps == self.steps:
            return
        self.steps = steps
        while self.rows.count():
            self.rows.takeAt(0).widget().deleteLater()
        for title, status in steps:
            prefix = {'pending': '○', 'in_progress': '◉', 'completed': '✓'}[status]
            label = QLabel(prefix+'  '+title, self)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            color = '#2f9c68' if status == 'completed' else '#438de0' if status == 'in_progress' else typography.MUTED
            label.setStyleSheet(f'color:{color}; font-size:15px; background:transparent; border:none;')
            self.rows.addWidget(label)
        self.setVisible(bool(steps))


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
            # 14px / 2px / 0.8s, painted independently of streamed glyphs.
            ring = QRectF(1, (self.height()-14)/2, 14, 14)
            track = QColor(muted_color)
            track.setAlpha(55)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(track, 2))
            painter.drawEllipse(ring)
            painter.setPen(QPen(muted_color, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            # Qt takes a signed 32-bit angle. Bound the phase before converting,
            # including clock resets and windows kept open for many days.
            phase = ((now - self._started) / .8) % 1.0
            painter.drawArc(ring, -int(phase * 360 * 16), 100*16)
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
