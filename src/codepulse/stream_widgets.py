"""Native presentation components for the WorkBuddy display contract."""
import time

from PySide6.QtCore import Qt, QRectF, Signal
from PySide6.QtGui import QBrush, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QFrame, QLabel, QToolButton, QVBoxLayout

from . import desktop_typography as typography
from . import desktop_theme as theme
from .desktop_thinking import ThinkingLabel


class ThoughtBlock(QToolButton):
    """Native <details> summary; content remains selectable when reopened."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.completed = False
        self.setChecked(False)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setText('思考过程')
        self.toggled.connect(self._arrow)
        self._arrow(False)

    def _arrow(self, opened):
        self.setArrowType(Qt.ArrowType.NoArrow if self.completed else
                          Qt.ArrowType.DownArrow if opened else Qt.ArrowType.RightArrow)

    def set_completed(self):
        self.completed = True
        self.setText('深度思考')
        self.setEnabled(False)
        self._arrow(self.isChecked())

    def set_count(self, count, *, live):
        self.setText('深度思考' if self.completed else '思考过程')
        self.setToolTip(f'{count} 字'+(' · 生成中' if live else ''))
        self.setAccessibleDescription(self.toolTip())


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
    LABELS = {'preparing': '正在准备', 'model_requesting': '等待模型响应',
              'model_streaming': '生成回复中', 'model_done': '生成完成', 'idle': ''}
    LIVE = frozenset({'preparing', 'model_requesting', 'model_streaming'})

    def __init__(self, text='', parent=None):
        super().__init__(text, parent)
        self._phase_started = time.monotonic()
        self.elapsed_origin = None
        self.show_elapsed = True
        self.phase = 'idle'

    def elapsed_text(self):
        origin = self.elapsed_origin if self.elapsed_origin is not None else self._phase_started
        seconds = max(0, int(time.monotonic()-origin))
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        return f'{hours}h{minutes:02d}m{seconds:02d}s' if hours else f'{minutes}m{seconds:02d}s' if minutes else f'{seconds}s'

    def set_phase(self, phase):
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
        if not self._shimmer and self.elapsed_origin is None:
            return super().paintEvent(event)
        now = time.monotonic()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self._fade_started is not None:
                painter.setOpacity(max(0., 1-(now-self._fade_started)/self.FADE_SECONDS))
            muted = theme.color(typography.MUTED)
            if self._shimmer:
                # 14px / 2px / 0.8s, painted independently of streamed glyphs.
                ring = QRectF(1, (self.height()-14)/2, 14, 14)
                track = theme.color(typography.MUTED)
                track.setAlpha(55)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(track, 2))
                painter.drawEllipse(ring)
                painter.setPen(QPen(muted, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawArc(ring, -int((now-self._started)/.8*360*16), 100*16)
            painter.setFont(self.font())
            text = self.text()+(' · '+self.elapsed_text() if self.show_elapsed else '')
            inset = 24 if self._shimmer else 0
            if self._shimmer:
                width = self.fontMetrics().horizontalAdvance(text)
                band = max(24., width*.65)
                progress = ((now-self._started)/self.SWEEP_SECONDS) % 1.
                left = inset-band+(width+band)*progress
                sweep = QLinearGradient(left, 0, left+band, 0)
                sweep.setColorAt(0, muted)
                sweep.setColorAt(.5, theme.color(typography.INK))
                sweep.setColorAt(1, muted)
                painter.setPen(QPen(QBrush(sweep), 1))
            else:
                painter.setPen(muted)
            painter.drawText(QRectF(inset, 0, max(0, self.width()-inset), self.height()),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
