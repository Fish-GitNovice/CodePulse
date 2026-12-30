"""Clean, monochrome CodePulse automation hub and task editor."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from PySide6.QtCore import QDateTime, QEvent, QPoint, QPointF, QRectF, QTime, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QDateTimeEdit, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy,
    QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, ui_font
from codepulse.glass import label
from codepulse.glass.controls import GlassSessionPopup
from codepulse.provider_catalog import model_display_name, model_selector_labels


WEEKDAYS = ('一', '二', '三', '四', '五', '六', '日')

AUTOMATION_ICONS = {
    'task_pulse': '<path d="M2.5 12h4.2l2.3-5.8 3.6 11.6 2.6-5.8h6.3"/>',
    'task_shield': (
        '<path d="M12 3 4.5 6v5.5c0 4.6 3.2 8.6 7.5 9.8 4.3-1.2 7.5-5.2 7.5-9.8V6L12 3Z"/>'
        '<path d="m9 12 2.2 2.2 4-4.2"/>'
    ),
    'task_doc': (
        '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/>'
        '<path d="M14 3v5h5M9 13h6M9 17h4"/>'
    ),
    'task_break': (
        '<path d="M4 10h12v5a5 5 0 0 1-5 5H9a5 5 0 0 1-5-5v-5Z"/>'
        '<path d="M16 11h2.2a2.3 2.3 0 0 1 0 4.6H16M7 4.5c0 1.2 1 1.5 1 2.7M11 4.5c0 1.2 1 1.5 1 2.7"/>'
    ),
}


def _ensure_icons():
    from codepulse.desktop.workspace.desktop_workspace import ICONS
    for key, path in AUTOMATION_ICONS.items():
        if key not in ICONS:
            ICONS[key] = path


def button(text, callback, name=''):
    control = QPushButton(text)
    if name:
        control.setObjectName(name)
    control.setCursor(Qt.CursorShape.PointingHandCursor)
    control.clicked.connect(callback)
    return control


def paint_chevron(widget, x, *, expanded=False):
    with QPainter(widget) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(theme.token('muted')), 1.5))
        y, direction = widget.height() / 2, -1 if expanded else 1
        painter.drawLine(QPointF(x - 4, y - 2 * direction), QPointF(x, y + 2 * direction))
        painter.drawLine(QPointF(x, y + 2 * direction), QPointF(x + 4, y - 2 * direction))


class TaskDateTimeEdit(QDateTimeEdit):
    def paintEvent(self, event):
        super().paintEvent(event)
        if 'y' in self.displayFormat():
            paint_chevron(self, self.width() - 12)


class AdvancedButton(QPushButton):
    def __init__(self, callback):
        super().__init__('高级 · 模型与推理')
        self.setObjectName('taskFlat')
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(callback)

    def paintEvent(self, event):
        super().paintEvent(event)
        paint_chevron(self, self.width() - 14, expanded=self.isChecked())


class TaskIcon(QWidget):
    def __init__(self, symbol, size=20, color_token='ink_soft'):
        super().__init__()
        self.symbol = symbol
        self.color_token = color_token
        self.setFixedSize(ui_px(size), ui_px(size))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        _ensure_icons()
        with QPainter(self) as painter:
            paint_icon(painter, self.symbol, theme.token(self.color_token), QRectF(self.rect()))


class PulseSwitch(QCheckBox):
    """Native-accessible switch using the workbench's shared switch painting."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(ui_px(36), ui_px(20))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self._hovered = False

    def _set_hovered(self, hovered):
        if self._hovered != hovered:
            self._hovered = hovered
            self.update()

    def enterEvent(self, event):
        self._set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_hovered(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._set_hovered(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hovered(False)
        return super().event(event)

    def hitButton(self, point):
        return self.rect().contains(point)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            theme.paint_switch(
                painter,
                QRectF(1, 1, self.width() - 2, self.height() - 2),
                self.isChecked(),
                hover=self._hovered,
                muted=not self.isEnabled(),
            )


# CodePulse workspace-aligned scenario presets:
# (symbol, category, name, summary, prompt, trigger, schedule_spec, schedule_label, kind)
TEMPLATES = (
    (
        'changes',
        '研发',
        '代码变更日报',
        '总结当日 Git 提交、改动文件与待办事项。',
        '每天梳理当前工作区的 Git 提交记录、未暂存改动和待处理 TODO，按模块整理一份简明变更日报，重点标注潜在风险或遗漏测试。',
        'cron',
        '30 18 * * *',
        '每天 18:30',
        'agent',
    ),
    (
        'terminal',
        '研发',
        '测试与构建巡检',
        '运行项目测试与检查，汇总失败堆栈。',
        '运行当前项目核心测试与 lint 检查；若全部通过只输出简报，若出现失败则定位具体用例、错误堆栈和最近相关改动。',
        'cron',
        '0 9 * * *',
        '每天 09:00',
        'agent',
    ),
    (
        'task_shield',
        '研发',
        '依赖与安全检查',
        '排查过期依赖与安全公告，提供升级建议。',
        '每周检查项目依赖清单（pyproject.toml / package.json 等），排查过期包、版本冲突与已知安全公告，按优先级输出升级建议清单。',
        'cron',
        '30 9 * * 0',
        '每周一 09:30',
        'agent',
    ),
    (
        'browser',
        '追踪',
        '技术动态早报',
        '检索关注领域的开源更新与技术文章摘要。',
        '检索最近 24 小时内 AI 工程、开发工具或你关注领域的高质量开源更新与技术文章，筛选 3-5 条并附上来源链接和核心要点。',
        'cron',
        '30 8 * * *',
        '每天 08:30',
        'agent',
    ),
    (
        'task_doc',
        '研发',
        '文档同步检查',
        '核对 README 与近期代码改动，提示过时内容。',
        '对比近期源码结构、CLI 参数或配置项变化，检查 README 和 docs 中是否存在过时描述，并列出工作区可清理的临时产物。',
        'cron',
        '0 17 * * 4',
        '每周五 17:00',
        'agent',
    ),
    (
        'task_break',
        '节律',
        '专注休息提醒',
        '提醒离开屏幕远眺放松、补充水分。',
        '已经连续专注编码一小时了：请起身活动肩颈、远眺放松眼睛 2 分钟，顺便喝一杯水。',
        'interval',
        60,
        '每 60 分钟',
        'reminder',
    ),
)


def format_next_time(task):
    """Display the scheduler's actual next time in the task's zone."""
    value = task.get('next_run_time')
    if not value:
        return {'paused': '已暂停', 'expired': '已到期', 'completed': '已完成',
                'missed': '已错过'}.get(task['state'], '暂无安排')
    try:
        stamp = datetime.fromisoformat(value)
        if zone := task['spec'].get('timezone'):
            stamp = stamp.astimezone(ZoneInfo(zone))
        return f'{stamp.month}月{stamp.day}日 · 星期{WEEKDAYS[stamp.weekday()]} {stamp:%H:%M}'
    except (ValueError, KeyError):
        return value


def format_recurrence(spec):
    if spec.get('trigger') == 'interval':
        mins, secs = divmod(spec['seconds'], 60)
        if secs:
            return f'每 {mins} 分 {secs} 秒'
        if mins % 60 == 0 and mins >= 60:
            return f'每 {mins // 60} 小时'
        return f'每 {mins} 分钟'
    if spec.get('trigger') == 'date':
        return '一次性'
    parts = spec.get('cron', '').split()
    if len(parts) == 5:
        minute, hour, day, month, week = parts
        if minute.isdigit() and hour.isdigit() and day == month == '*':
            prefix = '每天' if week == '*' else ('每周' + WEEKDAYS[int(week)]
                                                if week.isdigit() and int(week) < 7 else '按计划')
            return f'{prefix} {int(hour):02d}:{int(minute):02d}'
    return 'Cron'


def scroll_page():
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QScrollArea.Shape.NoFrame)
    scroll.viewport().setAutoFillBackground(False)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    body = QWidget()
    scroll.setWidget(body)
    return scroll, body


@contextmanager
def suspend_updates(widget: QWidget | None):
    """Pause repaints only when the widget is currently paintable so nested calls stay safe."""
    if widget is None or not widget.updatesEnabled():
        yield
        return
    widget.setUpdatesEnabled(False)
    try:
        yield
    finally:
        widget.setUpdatesEnabled(True)


def _paint_card_surface(widget: QFrame, painter: QPainter, *, hovered: bool, hover_fill: str) -> None:
    """Paint an automation card with Usage fill tones and the theme's crisp border_strong outline."""
    radius = ui_px(12)
    if theme.animation_enabled():
        if theme.paint_animation_surface(widget, painter, widget.rect(), radius, hover=hovered):
            return
    dark = theme.is_dark()
    fill = QColor('#181a21' if dark else '#fafbfc') if hovered else QColor('#131418' if dark else '#ffffff')
    border = theme.token_color('border_strong')
    with_rect = QRectF(widget.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(fill)
    painter.setPen(QPen(border, 1.0))
    painter.drawRoundedRect(with_rect, float(radius), float(radius))
    painter.restore()


def _template_tone(symbol: str, category: str) -> str:
    if symbol in {'terminal', 'task_shield'}:
        return 'green'
    if symbol == 'browser' or category == '追踪':
        return 'amber'
    return 'blue'


class TemplateCard(QFrame):
    """Usage-dashboard-styled scenario card with tinted rounded-square icon badge."""

    clicked = Signal()

    def __init__(self, index, spec, choose, parent=None):
        super().__init__(parent)
        from codepulse.desktop.shell.desktop_usage_kit import UsageAccentBadge, usage_ui_font

        symbol, category, name, summary, _prompt, _trigger, _val, schedule_label, _kind = spec
        self.index = index
        self.category = category
        self.search_text = f'{name} {summary} {category} {schedule_label}'.casefold()
        self._hovered = False
        self.setObjectName('taskTemplateCard')
        self.setAccessibleName(name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setMinimumHeight(ui_px(88))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(ui_px(14), ui_px(12), ui_px(14), ui_px(10))
        outer.setSpacing(ui_px(8))

        row = QHBoxLayout()
        row.setSpacing(ui_px(11))

        row.addWidget(
            UsageAccentBadge(symbol, tone=_template_tone(symbol, category), size=28, icon_size=14, radius=7.0, parent=self),
            0,
            Qt.AlignmentFlag.AlignTop,
        )

        text = QVBoxLayout()
        text.setSpacing(ui_px(3))
        top = QHBoxLayout()
        top.setSpacing(ui_px(8))
        title = QLabel(name, objectName='taskCardTitle')
        title.setFont(usage_ui_font(13, 500))
        top.addWidget(title, 1)

        sched = QLabel(schedule_label, objectName='taskFaint')
        sched.setProperty('scheduleTag', True)
        sched.setFont(usage_ui_font(11, 400, tnum=True))
        top.addWidget(sched)
        text.addLayout(top)

        desc = QLabel(summary, objectName='taskCardSummary')
        desc.setFont(usage_ui_font(12, 400))
        desc.setWordWrap(True)
        text.addWidget(desc)
        row.addLayout(text, 1)
        outer.addLayout(row, 1)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(ui_px(8))
        cat_lbl = QLabel(category, objectName='taskCategoryTag')
        cat_lbl.setFont(usage_ui_font(11, 400))
        foot.addWidget(cat_lbl, 0)
        foot.addStretch(1)
        self._cta_lbl = QLabel('使用模板 ›', objectName='taskCardCta')
        self._cta_lbl.setFont(usage_ui_font(11.5, 500))
        self._sync_cta_style()
        foot.addWidget(self._cta_lbl, 0)
        outer.addLayout(foot)

        for child in self.findChildren(QLabel):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.clicked.connect(lambda: choose(self.index))

    def _sync_cta_style(self):
        tok = '@link' if self._hovered else '@muted'
        theme.style_widget(self._cta_lbl, f'QLabel {{ color:{tok}; font-size:11.5px; font-weight:500; background:transparent; }}')

    def refresh_theme(self):
        self._sync_cta_style()
        self.update()

    def _set_hovered(self, hovered):
        if self._hovered != hovered:
            self._hovered = hovered
            self._sync_cta_style()
            self.update()

    def enterEvent(self, event):
        self._set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_hovered(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._set_hovered(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hovered(False)
        return super().event(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            _paint_card_surface(self, painter, hovered=self._hovered, hover_fill='hover')


class TaskCard(QFrame):
    """Minimal monochrome scheduled task card with inline switch and run status."""

    def __init__(self, task, runs, *, on_open, on_toggle, on_run_now, on_edit, on_continue, on_delete, parent=None):
        super().__init__(parent)
        self.task = task
        self.task_id = task['id']
        self.runs = runs
        self._hovered = False
        self._action_popup = None
        self.on_open = on_open
        self.on_toggle = on_toggle
        self.on_run_now = on_run_now
        self.on_edit = on_edit
        self.on_continue = on_continue
        self.on_delete = on_delete

        spec = task['spec']
        state = task['state']
        is_agent = spec.get('kind', 'agent') == 'agent'
        self.search_text = f"{spec.get('name', '')} {spec.get('prompt', '')}".casefold()

        self.setObjectName('pulseTaskCard')
        self.setAccessibleName(spec.get('name', ''))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        root = QVBoxLayout(self)
        root.setContentsMargins(ui_px(15), ui_px(13), ui_px(15), ui_px(11))
        root.setSpacing(ui_px(7))

        # Top row: Usage tinted icon badge + title + inline switch + more button
        from codepulse.desktop.shell.desktop_usage_kit import UsageAccentBadge, usage_ui_font
        header = QHBoxLayout()
        header.setSpacing(ui_px(10))
        badge_tone = 'green' if state == 'active' else ('amber' if state == 'paused' else 'muted')
        header.addWidget(
            UsageAccentBadge('task_pulse' if is_agent else 'clock', tone=badge_tone, size=26, icon_size=13, radius=7.0, parent=self),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )

        self.title_label = QLabel(spec.get('name', ''), objectName='taskCardTitle')
        self.title_label.setFont(usage_ui_font(13, 500))
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self.title_label, 1)

        self.switch = PulseSwitch()
        self.switch.setAccessibleName(f"启用 {spec.get('name', '')}")
        self.switch.setChecked(state == 'active')
        self.switch.setEnabled(state in {'active', 'paused'})
        self.switch.clicked.connect(lambda checked: self.on_toggle(self.task_id, checked))
        header.addWidget(self.switch, 0, Qt.AlignmentFlag.AlignVCenter)

        self.more_button = button('⋯', self._show_menu, 'taskCardIconBtn')
        self.more_button.setFixedSize(ui_px(26), ui_px(26))
        self.more_button.setAccessibleName('任务操作')
        self.more_button.popup_toggle = PopupToggle.attach(
            self.more_button, lambda: popup_open(self._action_popup), self._dismiss_menu)
        header.addWidget(self.more_button, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Schedule & next run line
        sched_row = QHBoxLayout()
        sched_row.setSpacing(ui_px(6))
        dot = self.status_dot = QLabel('●')
        dot.setFont(ui_font(8, 400))
        self._dot_token = {'active': 'live', 'paused': 'faint', 'missed': 'danger',
                           'expired': 'warning', 'completed': 'positive'}.get(state, 'muted')
        theme.style_widget(dot, f'color:@{self._dot_token}; background:transparent; border:0;')
        sched_row.addWidget(dot)

        timing_text = f"{format_recurrence(spec)}  ·  {format_next_time(task)}"
        self.timing_label = QLabel(timing_text, objectName='taskMuted')
        self.timing_label.setFont(usage_ui_font(11.5, 400, tnum=True))
        self.timing_label.setMinimumWidth(0)
        self.timing_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        sched_row.addWidget(self.timing_label, 1)
        root.addLayout(sched_row)

        # Prompt snippet
        prompt_text = ' '.join((spec.get('prompt') or '').split())
        if len(prompt_text) > 72:
            prompt_text = prompt_text[:69] + '…'
        self.prompt_label = QLabel(prompt_text, objectName='taskCardSummary')
        self.prompt_label.setFont(usage_ui_font(12, 400))
        self.prompt_label.setWordWrap(True)
        self.prompt_label.setMinimumHeight(ui_px(34))
        root.addWidget(self.prompt_label)

        # Subtle divider + footer
        divider = QFrame(objectName='taskCardDivider')
        divider.setFixedHeight(1)
        root.addWidget(divider)

        footer = QHBoxLayout()
        footer.setSpacing(ui_px(8))
        receipt, self._receipt_tone = self._build_receipt_label(runs)
        self.receipt_label = receipt
        receipt.setMinimumWidth(0)
        receipt.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        footer.addWidget(receipt, 1)

        self.run_btn = button('立即执行', lambda: self.on_run_now(self.task_id), 'taskCardAction')
        self.run_btn.setFont(usage_ui_font(12, 500))
        footer.addWidget(self.run_btn)

        self.detail_btn = button('详情 ›', lambda: self.on_open(self.task_id), 'taskCardLinkBtn')
        self.detail_btn.setFont(usage_ui_font(11.5, 500))
        footer.addWidget(self.detail_btn)
        root.addLayout(footer)

        self._hover_children = (self.switch, self.more_button, self.run_btn, self.detail_btn)
        for interactive in self._hover_children:
            interactive.installEventFilter(self)

        for child in (self.title_label, dot, self.timing_label, self.prompt_label, divider, receipt):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    @staticmethod
    def _build_receipt_label(runs):
        from codepulse.desktop.shell.desktop_usage_kit import usage_ui_font
        if not runs:
            lbl = QLabel('等待首次执行', objectName='taskFaint')
            lbl.setFont(usage_ui_font(11.5, 400))
            return lbl, None
        latest = runs[0]
        status = latest.get('status', '')
        status_map = {
            'completed': ('已完成', 'positive'),
            'queued': ('排队中', 'running'),
            'running': ('执行中', 'running'),
            'partial': ('部分完成', 'warning'),
            'needs_attention': ('需要处理', 'warning'),
            'failed': ('失败', 'danger'),
            'timeout': ('超时', 'danger'),
            'interrupted': ('已中断', 'warning'),
            'missed': ('已错过', 'danger'),
            'skipped': ('已跳过', 'muted'),
        }
        text, tone = status_map.get(status, (status, 'muted'))
        when = (latest.get('started') or '')[:16].replace('T', ' ')
        artifacts = latest.get('artifacts') or []
        parts = [text]
        if when:
            parts.append(when[5:].replace('-', '/') if len(when) >= 16 else when)
        if artifacts:
            parts.append(f'{len(artifacts)} 产物')
        lbl = QLabel(' · '.join(parts), objectName='taskReceipt')
        lbl.setFont(usage_ui_font(11.5, 400, tnum=True))
        theme.style_widget(lbl, f'color:@{tone}; font-size:11.5px; font-weight:400; background:transparent; border:0;')
        return lbl, tone

    def refresh_theme(self):
        theme.style_widget(self.status_dot, f'color:@{self._dot_token}; background:transparent; border:0;')
        if self._receipt_tone:
            theme.style_widget(self.receipt_label, f'color:@{self._receipt_tone}; font-size:11.5px; font-weight:400; background:transparent; border:0;')
        self.update()

    def _dismiss_menu(self):
        if popup_open(self._action_popup):
            self._action_popup.close()

    def _show_menu(self):
        if popup_open(self._action_popup):
            self._dismiss_menu()
            return
        state = self.task['state']
        can_continue = bool(self.runs) and self.runs[0].get('status') in {
            'interrupted', 'timeout', 'partial', 'needs_attention', 'failed'
        }
        entries = [
            {'title': '编辑设置', 'callback': lambda: self.on_edit(self.task_id), 'enabled': True},
            (None, None),
            {'title': '暂停' if state == 'active' else '恢复',
             'callback': lambda: self.on_toggle(self.task_id, state != 'active'),
             'enabled': state in {'active', 'paused'}},
            {'title': '续做上次任务', 'callback': lambda: self.on_continue(self.task_id), 'enabled': can_continue},
            {'title': '立即执行', 'callback': lambda: self.on_run_now(self.task_id), 'enabled': True},
            {'title': '删除', 'callback': lambda: self.on_delete(self.task_id), 'enabled': True, 'danger': True},
        ]
        menu = GlassSessionPopup(self, entries, width=None, compact=True)
        menu.trigger = self.more_button
        self._action_popup = menu
        corner = self.more_button.mapToGlobal(QPoint(self.more_button.width(), self.more_button.height()))
        screen = self.more_button.screen()
        if screen is not None:
            bounds = screen.availableGeometry()
            menu.move(
                max(bounds.left(), min(corner.x() - menu.width() + POPUP_MARGIN, bounds.right() - menu.width() + 1)),
                max(bounds.top(), min(corner.y() + 5 - POPUP_MARGIN, bounds.bottom() - menu.height() + 1)),
            )
        else:
            menu.move(corner.x() - menu.width() + POPUP_MARGIN, corner.y() + 5 - POPUP_MARGIN)
        menu.show()

    def set_busy(self, busy):
        state = self.task['state']
        self.switch.setEnabled(not busy and state in {'active', 'paused'})
        self.run_btn.setEnabled(not busy)
        self.detail_btn.setEnabled(not busy)
        self.more_button.setEnabled(not busy)

    def _set_hovered(self, hovered):
        if self._hovered != hovered:
            self._hovered = hovered
            self.update()

    def enterEvent(self, event):
        self._set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        under = QApplication.widgetAt(QCursor.pos())
        if under is None or under is self or not self.isAncestorOf(under):
            self._set_hovered(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._set_hovered(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            under = QApplication.widgetAt(QCursor.pos())
            if under is None or under is self or not self.isAncestorOf(under):
                self._set_hovered(False)
        return super().event(event)

    def eventFilter(self, watched, event):
        if watched in self._hover_children and event.type() == QEvent.Type.Leave:
            under = QApplication.widgetAt(QCursor.pos())
            if under is None or (under is not self and not self.isAncestorOf(under)):
                self._set_hovered(False)
        return super().eventFilter(watched, event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            child = self.childAt(event.position().toPoint())
            if child not in (self.switch, self.more_button, self.run_btn, self.detail_btn):
                self.on_open(self.task_id)
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            _paint_card_surface(self, painter, hovered=self._hovered, hover_fill='sheet_alt')


class TaskHub(QWidget):
    """Minimal single-canvas Automation Hub matching CodePulse's monochrome theme."""

    def __init__(self, *, on_new, on_choose_template, on_open, on_toggle,
                 on_run_now, on_edit, on_continue, on_delete, on_refresh=None, defer_empty=False):
        super().__init__()
        from codepulse.desktop.shell.desktop_usage_kit import (
            PillSegmentButton,
            RefreshIconButton,
            SegmentedTrack,
            USAGE_MARGIN_BOTTOM,
            USAGE_MARGIN_H,
            USAGE_MARGIN_TOP,
            UsagePillButton,
            usage_max_width,
            usage_ui_font,
        )

        self.setObjectName('taskHub')
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._on_open = on_open
        self._on_toggle = on_toggle
        self._on_run_now = on_run_now
        self._on_edit = on_edit
        self._on_continue = on_continue
        self._on_delete = on_delete
        self._tasks = []
        self._runs = []
        self._busy = False
        self._loaded = not defer_empty
        self._templates_expanded = False
        self._task_columns = 0
        self._template_columns = 0
        self._task_layout_key = None
        self._template_layout_key = None
        self._data_key = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(ui_px(USAGE_MARGIN_H), ui_px(USAGE_MARGIN_TOP), ui_px(USAGE_MARGIN_H), ui_px(USAGE_MARGIN_BOTTOM))
        outer.setSpacing(0)

        self.inner = QWidget()
        self.inner.setMaximumWidth(usage_max_width())
        self.inner.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        row_wrap = QHBoxLayout()
        row_wrap.setContentsMargins(0, 0, 0, 0)
        row_wrap.addStretch(1)
        row_wrap.addWidget(self.inner, 100)
        row_wrap.addStretch(1)
        outer.addLayout(row_wrap)
        outer.addStretch(1)

        col = QVBoxLayout(self.inner)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(ui_px(10))

        # Kept hidden: top window bar already displays "定时任务" (matches Usage dashboard)
        self.page_title = QLabel('定时任务', objectName='hubTitle')
        self.page_title.hide()

        # ── 1. Usage-style Pill Toolbar ───────────────────────────
        header = QHBoxLayout()
        header.setSpacing(ui_px(10))

        self.filter_seg = SegmentedTrack(self.inner)
        self.task_filter_group = QButtonGroup(self)
        self.filter_tabs = {}
        for key, title in (('all', '全部'), ('active', '运行中'), ('paused', '已暂停'), ('other', '已结束')):
            tab = PillSegmentButton(title, self.filter_seg)
            tab.clicked.connect(self._relayout)
            self.task_filter_group.addButton(tab)
            self.filter_seg._row.addWidget(tab)
            self.filter_tabs[key] = tab
        self.filter_tabs['all'].setChecked(True)
        self.filter_seg.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.filter_seg.hide()
        header.addWidget(self.filter_seg, 0, Qt.AlignmentFlag.AlignVCenter)

        self.tasks_heading = QLabel('正在加载定时任务…' if defer_empty else '暂无安排的任务', objectName='taskMuted')
        self.tasks_heading.setFont(usage_ui_font(11.5, 400, tnum=True))
        header.addWidget(self.tasks_heading, 0, Qt.AlignmentFlag.AlignVCenter)
        self._header_layout = header
        header.addStretch(1)

        self.search = QLineEdit(objectName='hubSearch')
        self.search.setPlaceholderText('搜索任务…')
        self.search.setAccessibleName('搜索定时任务')
        self.search.setClearButtonEnabled(True)
        self.search.setFont(usage_ui_font(12, 400))
        self.search.setFixedHeight(ui_px(34))
        self.search.setMinimumWidth(ui_px(88))
        self.search.setMaximumWidth(ui_px(150))
        self.search.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.search.textChanged.connect(self._relayout)
        self.search.hide()
        header.addWidget(self.search, 0, Qt.AlignmentFlag.AlignVCenter)

        self.templates_toggle = UsagePillButton('场景模板', height=34, parent=self.inner)
        self.templates_toggle.setCheckable(True)
        self.templates_toggle.clicked.connect(self._toggle_templates_drawer)
        self.templates_toggle.hide()
        header.addWidget(self.templates_toggle, 0, Qt.AlignmentFlag.AlignVCenter)

        self.new_button = UsagePillButton('＋ 新建任务', height=34, primary=True, parent=self.inner)
        self.new_button.setObjectName('taskPrimaryCTA')
        self.new_button.clicked.connect(on_new)
        header.addWidget(self.new_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.refresh_button = RefreshIconButton(self.inner)
        self.refresh_button.setToolTip('刷新')
        self.refresh_button.setAccessibleName('刷新任务')
        if callable(on_refresh):
            self.refresh_button.clicked.connect(on_refresh)
        header.addWidget(self.refresh_button, 0, Qt.AlignmentFlag.AlignVCenter)

        col.addLayout(header)

        # ── 1b. Usage-style 3-column KPI Summary Strip ────────────
        from codepulse.desktop.shell.desktop_usage_kit import UsageKpiCard
        self.kpi_row = QGridLayout()
        self.kpi_row.setContentsMargins(0, 0, 0, 0)
        self.kpi_row.setHorizontalSpacing(ui_px(10))
        self.kpi_row.setVerticalSpacing(ui_px(10))
        self.kpi_total = UsageKpiCard(
            '已安排任务', '0', '可从下方工作流一键创建', 'clock', 'ink',
            on_click=lambda: self.filter_tabs['all'].click() if self._tasks else None,
            parent=self.inner,
        )
        self.kpi_next = UsageKpiCard(
            '下次执行', '暂无计划', '启用任务后自动调度', 'kit_bolt', 'ink_soft',
            parent=self.inner,
        )
        self.kpi_recent = UsageKpiCard(
            '最近执行', '待运行', '暂无执行记录', 'task_pulse', 'ink_soft',
            parent=self.inner,
        )
        self.kpi_row.addWidget(self.kpi_total, 0, 0)
        self.kpi_row.addWidget(self.kpi_next, 0, 1)
        self.kpi_row.addWidget(self.kpi_recent, 0, 2)
        for c_idx in range(3):
            self.kpi_row.setColumnStretch(c_idx, 1)
        col.addLayout(self.kpi_row)

        # ── 2. Scheduled Tasks Section (when tasks exist) ─────────
        self.tasks_section = QWidget()
        tasks_box = QVBoxLayout(self.tasks_section)
        tasks_box.setContentsMargins(0, ui_px(2), 0, 0)
        tasks_box.setSpacing(ui_px(8))

        tasks_head = QHBoxLayout()
        tasks_sec_title = QLabel('任务列表', objectName='taskSectionTitle')
        tasks_sec_title.setFont(usage_ui_font(13, 500))
        tasks_head.addWidget(tasks_sec_title)
        tasks_head.addStretch(1)
        tasks_sec_hint = QLabel('点击卡片查看执行会话', objectName='taskMuted')
        tasks_sec_hint.setFont(usage_ui_font(11.5, 400))
        tasks_head.addWidget(tasks_sec_hint)
        self._tasks_head_layout = tasks_head
        tasks_box.addLayout(tasks_head)

        self.task_grid = QGridLayout()
        self.task_grid.setSpacing(ui_px(10))
        tasks_box.addLayout(self.task_grid)
        self.task_cards: list[TaskCard] = []

        self.task_empty = QLabel('没有匹配的任务。', objectName='taskEmptyHint')
        self.task_empty.setFont(usage_ui_font(12, 400))
        self.task_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.task_empty.setContentsMargins(0, ui_px(24), 0, ui_px(24))
        self.task_empty.hide()
        tasks_box.addWidget(self.task_empty)

        col.addWidget(self.tasks_section)
        self.tasks_section.hide()

        # ── 3. Quiet Scenario Templates Section ───────────────────
        self.templates_section = QWidget()
        tpl_box = QVBoxLayout(self.templates_section)
        tpl_box.setContentsMargins(0, ui_px(2), 0, 0)
        tpl_box.setSpacing(ui_px(8))

        tpl_head = QHBoxLayout()
        self.tpl_heading = QLabel('常用工作流', objectName='taskSectionTitle')
        self.tpl_heading.setFont(usage_ui_font(13, 500))
        tpl_head.addWidget(self.tpl_heading)
        tpl_head.addStretch(1)
        tpl_hint = QLabel(f'{len(TEMPLATES)} 个预设 · 点击一键创建', objectName='taskMuted')
        tpl_hint.setFont(usage_ui_font(11.5, 400, tnum=True))
        tpl_head.addWidget(tpl_hint)
        tpl_box.addLayout(tpl_head)

        self.template_grid = QGridLayout()
        self.template_grid.setSpacing(ui_px(10))
        self.cards: list[TemplateCard] = []
        for index, spec in enumerate(TEMPLATES):
            card = TemplateCard(index, spec, on_choose_template, parent=self.templates_section)
            self.cards.append(card)
        tpl_box.addLayout(self.template_grid)

        col.addWidget(self.templates_section)
        if not self._loaded:
            self.templates_section.hide()
        self.inner.installEventFilter(self)
        self._relayout_templates()

    @property
    def columns(self):
        return self._template_columns

    def _toggle_templates_drawer(self, checked):
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self):
            self._templates_expanded = bool(checked)
            self._sync_section_visibility()
            self._relayout_templates()

    def _sync_section_visibility(self):
        if not self._loaded:
            self.tasks_section.hide()
            self.filter_seg.hide()
            self.templates_toggle.hide()
            self.search.hide()
            self.templates_section.hide()
            return
        has_tasks = bool(self._tasks)
        self.tasks_section.setVisible(has_tasks)
        self.filter_seg.setVisible(has_tasks)
        self.templates_toggle.setVisible(has_tasks)
        self.search.setVisible(has_tasks)
        if has_tasks and self._header_layout.indexOf(self.tasks_heading) != -1:
            self._header_layout.removeWidget(self.tasks_heading)
            self._tasks_head_layout.insertWidget(1, self.tasks_heading, 0, Qt.AlignmentFlag.AlignVCenter)
        elif not has_tasks and self._tasks_head_layout.indexOf(self.tasks_heading) != -1:
            self._tasks_head_layout.removeWidget(self.tasks_heading)
            self._header_layout.insertWidget(1, self.tasks_heading, 0, Qt.AlignmentFlag.AlignVCenter)
        show_templates = (not has_tasks) or self._templates_expanded
        self.templates_section.setVisible(show_templates)
        self.tpl_heading.setText('从模板新建' if has_tasks else '常用工作流')

    def set_data(self, tasks, runs):
        tasks_list = list(tasks or [])
        runs_list = list(runs or [])
        was_loaded = self._loaded
        self._loaded = True
        data_key = repr((tasks_list, runs_list))
        if was_loaded and data_key == self._data_key:
            return
        self._data_key = data_key
        self._tasks = tasks_list
        self._runs = runs_list

        with suspend_updates(self):
            while self.task_grid.count():
                self.task_grid.takeAt(0)
            for old_card in self.task_cards:
                old_card.hide()
                old_card.deleteLater()
            self.task_cards.clear()
            self._task_layout_key = None

            runs_by_task = {}
            for run in self._runs:
                runs_by_task.setdefault(run.get('task_id'), []).append(run)

            for task in self._tasks:
                card = TaskCard(
                    task,
                    runs_by_task.get(task['id'], []),
                    on_open=self._on_open,
                    on_toggle=self._on_toggle,
                    on_run_now=self._on_run_now,
                    on_edit=self._on_edit,
                    on_continue=self._on_continue,
                    on_delete=self._on_delete,
                    parent=self.tasks_section,
                )
                card.set_busy(self._busy)
                self.task_cards.append(card)

            total = len(self._tasks)
            active = sum(1 for t in self._tasks if t['state'] == 'active')
            paused = sum(1 for t in self._tasks if t['state'] == 'paused')
            other = total - active - paused

            if total == 0:
                self.tasks_heading.setText('暂无安排的任务')
            else:
                parts = [f'共 {total} 项已安排']
                if active:
                    parts.append(f'{active} 运行中')
                if paused:
                    parts.append(f'{paused} 已暂停')
                if other:
                    parts.append(f'{other} 已结束')
                self.tasks_heading.setText(' · '.join(parts))

            self.filter_tabs['all'].setText(f'全部 {total}')
            self.filter_tabs['active'].setText(f'运行中 {active}')
            self.filter_tabs['paused'].setText(f'已暂停 {paused}')
            self.filter_tabs['other'].setText(f'已结束 {other}')
            for tab in self.filter_tabs.values():
                tab._sync_metrics()
            self.filter_seg.updateGeometry()
            self.filter_seg.adjustSize()

            # Sync Usage-style 3 KPI cards
            if total == 0:
                self.kpi_total.set_data('0', '可从下方工作流一键创建', tone='ink')
            else:
                self.kpi_total.set_data(
                    str(total), f'{active} 运行中 · {paused} 已暂停',
                    tone='blue' if active else 'ink',
                )
            upcoming = sorted(
                (t for t in self._tasks if t.get('state') == 'active' and t.get('next_run_time')),
                key=lambda t: str(t.get('next_run_time')),
            )
            if upcoming:
                nxt = upcoming[0]
                nxt_name = str(nxt.get('spec', {}).get('name') or '未命名任务')
                nxt_time = format_next_time(nxt)
                short_time = nxt_time.split()[-1] if ' ' in nxt_time else nxt_time
                self.kpi_next.set_data(short_time, f'{nxt_name} · {nxt_time}', tone='green')
            else:
                self.kpi_next.set_data('暂无计划', '启用任务后自动调度', tone='ink_soft')
            if self._runs:
                latest = self._runs[0]
                st = str(latest.get('status') or '')
                if st in {'failed', 'timeout', 'missed'}:
                    self.kpi_recent.set_data('有异常', f'最近 {len(self._runs)} 条记录', tone='red')
                elif st in {'running', 'queued'}:
                    self.kpi_recent.set_data('执行中', f'共 {len(self._runs)} 条记录', tone='blue')
                elif st in {'partial', 'needs_attention', 'interrupted'}:
                    self.kpi_recent.set_data('需关注', f'共 {len(self._runs)} 条记录', tone='amber')
                else:
                    self.kpi_recent.set_data('正常', f'共 {len(self._runs)} 条运行记录', tone='green')
            else:
                self.kpi_recent.set_data('待运行', '暂无执行记录', tone='ink_soft')

            self._sync_section_visibility()
            self._relayout()

    def set_busy(self, busy):
        self._busy = bool(busy)
        self.new_button.setEnabled(not self._busy)
        for card in self.task_cards:
            card.set_busy(self._busy)
        for card in self.cards:
            card.setEnabled(not self._busy)

    def refresh_theme(self):
        for kpi in (self.kpi_total, self.kpi_next, self.kpi_recent):
            kpi.refresh_theme()
        for card in self.task_cards:
            card.refresh_theme()
        for card in self.cards:
            card.refresh_theme()

    def _relayout(self, *_):
        self._relayout_tasks()
        self._relayout_templates()

    def _relayout_tasks(self):
        if not self._tasks:
            return
        query = self.search.text().strip().casefold()
        active_filter = next((k for k, tab in self.filter_tabs.items() if tab.isChecked()), 'all')

        def matches(card: TaskCard):
            state = card.task['state']
            if active_filter == 'active' and state != 'active':
                return False
            if active_filter == 'paused' and state != 'paused':
                return False
            if active_filter == 'other' and state in {'active', 'paused'}:
                return False
            if query and not all(word in card.search_text for word in query.split()):
                return False
            return True

        visible_cards = [card for card in self.task_cards if matches(card)]
        width = max(self.inner.width(), self.width() - ui_px(64))
        columns = 2 if width >= ui_px(700) else 1
        key = (tuple(c.task_id for c in visible_cards), columns)
        if self._task_layout_key != key:
            self._task_layout_key = key
            self._task_columns = columns
            with suspend_updates(self.tasks_section):
                while self.task_grid.count():
                    self.task_grid.takeAt(0)
                visible_ids = {c.task_id for c in visible_cards}
                for pos, card in enumerate(visible_cards):
                    self.task_grid.addWidget(card, pos // columns, pos % columns)
                for card in self.task_cards:
                    card.setVisible(card.task_id in visible_ids)
                self.task_grid.setColumnStretch(0, 1)
                self.task_grid.setColumnStretch(1, 1 if columns == 2 else 0)
        self.task_empty.setVisible(not visible_cards)

    def _relayout_templates(self, *_):
        query = self.search.text().strip().casefold() if self.search.isVisible() else ''
        visible = [
            card for card in self.cards
            if (not query or all(word in card.search_text for word in query.split()))
        ]
        width = max(self.inner.width(), self.width() - ui_px(64))
        columns = 2 if width >= ui_px(660) else 1
        key = (tuple(c.index for c in visible), columns)
        if self._template_layout_key != key:
            self._template_layout_key = key
            self._template_columns = columns
            with suspend_updates(self.templates_section):
                while self.template_grid.count():
                    self.template_grid.takeAt(0)
                visible_idx = {c.index for c in visible}
                for pos, card in enumerate(visible):
                    self.template_grid.addWidget(card, pos // columns, pos % columns)
                for card in self.cards:
                    card.setVisible(card.index in visible_idx)
                self.template_grid.setColumnStretch(0, 1)
                self.template_grid.setColumnStretch(1, 1 if columns == 2 else 0)

    def eventFilter(self, watched, event):
        if watched is self.inner and event.type() == QEvent.Type.Resize:
            self._relayout()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout()


class TaskForm(QWidget):
    """Focused, sectioned task creation and configuration form matching CodePulse settings."""

    def __init__(self, save, cancel):
        super().__init__()
        self.setMaximumWidth(760)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self.busy = False
        self.task_timezone = None
        self.providers = []
        self._row_layouts = []
        self._stacked = None

        column = QVBoxLayout(self)
        column.setContentsMargins(ui_px(32), ui_px(18), ui_px(32), ui_px(20))
        column.setSpacing(0)

        # Single clean header: ‹ 返回 + Title
        heading = QHBoxLayout()
        heading.setSpacing(ui_px(10))
        self.back_button = self.close_button = button('‹ 返回', cancel, 'taskBackLink')
        self.back_button.setAccessibleName('取消新建任务')
        self.back_button.setFont(ui_font(13, 500))
        set_ui_height(self.back_button, 30)
        heading.addWidget(self.back_button)
        self.heading = label('新建定时任务', font_size=16)
        heading.addWidget(self.heading)
        heading.addStretch()
        column.addLayout(heading)
        column.addSpacing(ui_px(12))

        # ── Section 1: 任务内容 ───────────────────────────────────
        column.addWidget(self._section_title('任务内容'))
        column.addSpacing(ui_px(6))
        content_card = QFrame(objectName='taskFormCard')
        content_box = QVBoxLayout(content_card)
        content_box.setContentsMargins(0, 0, 0, 0)
        content_box.setSpacing(0)

        self.name = QLineEdit()
        self.name.setObjectName('taskNameInline')
        self.name.setAccessibleName('任务名称')
        self.name.setMaxLength(120)
        self.name.setPlaceholderText('任务名称，例如：每日代码变更汇总')
        self.name.setFont(ui_font(14, 500))
        self.name.setMinimumHeight(ui_px(42))
        content_box.addWidget(self.name)

        content_box.addWidget(self._divider())

        self.prompt = QPlainTextEdit()
        self.prompt.setObjectName('taskPromptInline')
        self.prompt.setAccessibleName('任务提示词')
        self.prompt.setPlaceholderText('描述希望按节律执行的任务或提醒内容…')
        self.prompt.setMinimumHeight(ui_px(88))
        content_box.addWidget(self.prompt)
        column.addWidget(content_card)
        column.addSpacing(ui_px(12))

        # ── Section 2: 执行与节律 ─────────────────────────────────
        column.addWidget(self._section_title('执行与节律'))
        column.addSpacing(ui_px(6))
        schedule_card = QFrame(objectName='taskFormCard')
        schedule_box = QVBoxLayout(schedule_card)
        schedule_box.setContentsMargins(0, 0, 0, 0)
        schedule_box.setSpacing(0)

        self.kind = AnimatedComboBox()
        self.kind.addItem('自动执行任务', 'agent')
        self.kind.addItem('仅发送提醒', 'reminder')
        self.kind.setAccessibleName('任务类型')

        self.permission = AnimatedComboBox()
        for title, mode in [('默认权限', 'default'), ('允许编辑', 'acceptEdits'), ('完全访问', 'bypassPermissions')]:
            self.permission.addItem(title, mode)
        self.permission.setAccessibleName('执行权限')
        self.permission.setToolTip('执行权限')

        self.trigger = AnimatedComboBox()
        for title, key in [('一次性', 'date'), ('每天', 'daily'), ('每周', 'weekly'),
                           ('固定间隔', 'interval'), ('自定义 cron', 'cron')]:
            self.trigger.addItem(title, key)
        self.trigger.setAccessibleName('重复频率')

        self.when = TaskDateTimeEdit(QDateTime.currentDateTime().addSecs(3600))
        self.when.setDisplayFormat('yyyy-MM-dd HH:mm')
        self._date_range = self.when.minimumDateTime(), self.when.maximumDateTime()
        self._loaded_times = {}
        self.when.setCalendarPopup(True)
        self.when.setAccessibleName('执行时间')

        self.minutes = QSpinBox()
        self.minutes.setRange(1, 525600)
        self.minutes.setValue(60)
        self.minutes.setSuffix(' 分钟')
        self.minutes.setAccessibleName('执行间隔')
        self.seconds = QSpinBox()
        self.seconds.setRange(0, 59)
        self.seconds.setSuffix(' 秒')
        self.seconds.setAccessibleName('执行间隔的附加秒数')
        interval = QWidget()
        interval_layout = QHBoxLayout(interval)
        interval_layout.setContentsMargins(0, 0, 0, 0)
        interval_layout.addWidget(self.minutes, 3)
        interval_layout.addWidget(self.seconds, 2)
        self.minutes.valueChanged.connect(
            lambda value: self.seconds.setMaximum(0 if value == self.minutes.maximum() else 59)
        )

        self.cron = QLineEdit('0 9 * * *')
        self.cron.setObjectName('taskCronEdit')
        self.cron.setPlaceholderText('分 时 日 月 周，例如 0 9 * * 0-4')
        self.cron.setAccessibleName('Cron 表达式')
        self.cron.setToolTip('Cron 表达式')

        self.timing = QStackedWidget()
        for widget in (self.when, interval, self.cron):
            self.timing.addWidget(widget)

        self.expiry = AnimatedComboBox()
        self.expiry.addItem('长期有效', 'forever')
        self.expiry.addItem('设置结束时间', 'until')
        self.expiry.setAccessibleName('任务有效期')

        self.end_at = TaskDateTimeEdit()
        self.end_at.setDisplayFormat('yyyy-MM-dd HH:mm')
        self.end_at.setCalendarPopup(True)
        self.end_at.setAccessibleName('有效期结束时间')
        self.end_at.hide()

        expiry_body = QWidget()
        expiry_layout = QVBoxLayout(expiry_body)
        expiry_layout.setContentsMargins(0, 0, 0, 0)
        expiry_layout.setSpacing(6)
        expiry_layout.addWidget(self.expiry)
        expiry_layout.addWidget(self.end_at)

        kind_row = self.setting_row('任务模式', self.kind)
        perm_row = self.setting_row('执行权限', self.permission)
        trigger_row = self.setting_row('重复频率', self.trigger)
        timing_row = self.setting_row('触发时间', self.timing)
        expiry_row = self.setting_row('有效期', expiry_body)

        self.schedule_cards = [trigger_row, timing_row, expiry_row]
        self.schedule_columns = 0

        rows = [kind_row, perm_row, trigger_row, timing_row, expiry_row]
        for idx, row in enumerate(rows):
            if idx:
                schedule_box.addWidget(self._divider())
            schedule_box.addWidget(row)
        column.addWidget(schedule_card)
        column.addSpacing(ui_px(14))

        # ── Section 3: 高级模型与推理 ─────────────────────────────
        self.advanced_button = AdvancedButton(self.toggle_advanced)
        self.limits_button = AdvancedButton(self.toggle_limits)
        self.limits_button.setText('运行限制')
        options = QHBoxLayout()
        options.addWidget(self.advanced_button)
        options.addWidget(self.limits_button)
        options.addStretch()
        column.addLayout(options)
        column.addSpacing(ui_px(8))

        self.advanced = QFrame(objectName='taskFormCard')
        advanced_layout = QVBoxLayout(self.advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(0)
        self.model = AnimatedComboBox()
        self.model.setAccessibleName('执行模型')
        self.effort = AnimatedComboBox()
        self.effort.setAccessibleName('推理强度')
        advanced_layout.addWidget(self.setting_row('执行模型', self.model))
        advanced_layout.addWidget(self._divider())
        advanced_layout.addWidget(self.setting_row('推理强度', self.effort))
        column.addWidget(self.advanced)
        self.advanced.hide()
        self.limits_panel = QFrame(objectName='taskFormCard')
        limits_layout = QVBoxLayout(self.limits_panel)
        limits_layout.setContentsMargins(0, 0, 0, 0)
        limits_layout.setSpacing(0)
        self.run_limits = {}
        self._saved_limits = None
        for key, title, low, high, initial, step in (
            ('timeout_seconds', '运行时限（秒）', 30, 3600, 900, 60),
            ('max_iterations', '工具循环轮数', 1, 200, 60, 5),
            ('max_tokens', '累计 Token 上限', 10000, 5000000, 500000, 50000),
        ):
            spin = QSpinBox()
            spin.setRange(low, high)
            spin.setSingleStep(step)
            spin.setValue(initial)
            spin.setAccessibleName(title)
            self.run_limits[key] = (spin, initial)
            if limits_layout.count():
                limits_layout.addWidget(self._divider())
            limits_layout.addWidget(self.setting_row(title, spin))
        column.addWidget(self.limits_panel)
        self.limits_panel.hide()

        self.error = label('', 'taskError', font_size=13)
        self.error.setWordWrap(True)
        self.error.setContentsMargins(0, ui_px(12), 0, 0)
        column.addWidget(self.error)
        column.addSpacing(ui_px(18))

        actions = QHBoxLayout()
        actions.setSpacing(ui_px(10))
        actions.addStretch()
        self.cancel_button = button('取消', cancel, 'taskCancel')
        self.cancel_button.setFont(ui_font(13, 500))
        set_ui_height(self.cancel_button, 34)
        self.cancel_button.setMinimumWidth(ui_px(80))
        actions.addWidget(self.cancel_button)
        self.save_button = button('创建', save, 'taskPrimary')
        self.save_button.setFont(ui_font(13, 500))
        set_ui_height(self.save_button, 34)
        self.save_button.setMinimumWidth(ui_px(80))
        actions.addWidget(self.save_button)
        column.addLayout(actions)
        column.addStretch(1)

        self.trigger.currentIndexChanged.connect(self.sync_trigger)
        self.expiry.currentIndexChanged.connect(self.sync_expiry)
        self.kind.currentIndexChanged.connect(self.sync_kind)
        self.model.currentIndexChanged.connect(self.sync_model)
        self.name.textChanged.connect(self.sync_ready)
        self.prompt.textChanged.connect(self.sync_ready)
        for control in (self.trigger, self.when, self.minutes, self.seconds, self.cron, self.expiry, self.end_at,
                        self.kind, self.permission, self.model, self.effort):
            control.setMinimumWidth(0)
            control.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for spin in (self.when, self.end_at, self.minutes, self.seconds):
            if spin.lineEdit() is not None:
                spin.lineEdit().setTextMargins(0, 0, 0, 0)
        self.reflow()
        self.sync_trigger()
        self.sync_ready()

    @staticmethod
    def _section_title(text):
        lbl = QLabel(text, objectName='taskMuted')
        lbl.setFont(ui_font(12, 500))
        lbl.setContentsMargins(ui_px(4), 0, 0, 0)
        return lbl

    @staticmethod
    def _divider():
        line = QFrame(objectName='taskCardDivider')
        line.setFixedHeight(1)
        return line

    def setting_row(self, title, control, description=''):
        row = QFrame(objectName='taskFormRow')
        layout = QGridLayout(row)
        layout.setContentsMargins(ui_px(18), ui_px(8), ui_px(16), ui_px(8))
        layout.setHorizontalSpacing(ui_px(16))
        layout.setVerticalSpacing(ui_px(8))
        copy = QVBoxLayout()
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(ui_px(2))
        title_lbl = QLabel(title)
        title_lbl.setFont(ui_font(13, 500))
        copy.addWidget(title_lbl)
        if description:
            desc_lbl = QLabel(description, objectName='taskMuted')
            desc_lbl.setFont(ui_font(12, 400))
            desc_lbl.setWordWrap(True)
            copy.addWidget(desc_lbl)
        control_wrap = QWidget()
        control_wrap.setMinimumWidth(ui_px(210))
        control_wrap.setMaximumWidth(ui_px(260))
        cw_layout = QVBoxLayout(control_wrap)
        cw_layout.setContentsMargins(0, 0, 0, 0)
        cw_layout.addWidget(control)
        layout.addLayout(copy, 0, 0)
        layout.addWidget(control_wrap, 0, 1, Qt.AlignmentFlag.AlignVCenter)
        layout.setColumnStretch(0, 1)
        self._row_layouts.append((layout, copy, control_wrap))
        return row

    def reflow(self):
        stacked = self.width() < ui_px(560)
        columns = 1 if stacked else 3
        self.schedule_columns = columns
        if stacked == self._stacked:
            return
        self._stacked = stacked
        for layout, copy, control_wrap in self._row_layouts:
            layout.removeItem(copy)
            layout.removeWidget(control_wrap)
            if stacked:
                control_wrap.setMaximumWidth(16777215)
                layout.addLayout(copy, 0, 0)
                layout.addWidget(control_wrap, 1, 0)
                layout.setColumnStretch(0, 1)
                layout.setColumnStretch(1, 0)
            else:
                control_wrap.setMaximumWidth(ui_px(260))
                layout.addLayout(copy, 0, 0)
                layout.addWidget(control_wrap, 0, 1, Qt.AlignmentFlag.AlignVCenter)
                layout.setColumnStretch(0, 1)
                layout.setColumnStretch(1, 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()

    def toggle_limits(self, checked):
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self):
            self.limits_panel.setVisible(checked)
            self.limits_button.update()

    def toggle_advanced(self, checked):
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self):
            self.advanced.setVisible(checked)
            self.advanced_button.update()

    def configure(self, host):
        from codepulse.model_scope import execution_source
        self.model_source = execution_source(host)
        self.permission.setCurrentIndex(max(0, self.permission.findData(getattr(host, 'permission_mode', 'default'))))
        self.providers = list(getattr(host, 'providers', []))
        self.model.clear()
        for index, provider in enumerate(self.providers):
            self.model.addItem(f'{model_display_name(provider)} · {provider.name}', index)
            self.model.setItemData(index, provider.model, Qt.ItemDataRole.ToolTipRole)
        if not self.providers:
            self.model.addItem('使用当前配置', None)
        self.model.setCurrentIndex(min(getattr(host, 'provider_index', 0), self.model.count() - 1))
        self.sync_model()
        requested = getattr(getattr(host, 'preferences', None), 'reasoning_level', '')
        if self.effort.findData(requested) >= 0:
            self.effort.setCurrentIndex(self.effort.findData(requested))

    def sync_model(self):
        from codepulse.reasoning import reasoning_options, reasoning_title
        selected = self.effort.currentData()
        self.effort.clear()
        self.effort.addItem('Default', '')
        index = self.model.currentData()
        provider = self.providers[index] if index is not None and index < len(self.providers) else None
        options = reasoning_options(provider) if provider is not None and getattr(provider, 'thinking', None) is not False else ()
        for level, _api in options:
            self.effort.addItem(reasoning_title(provider, level), level)
        self.effort.setCurrentIndex(max(0, self.effort.findData(selected)))
        self.sync_kind()

    def sync_kind(self):
        agent = self.kind.currentData() == 'agent'
        self.permission.setEnabled(agent)
        self.limits_button.setEnabled(agent)
        for spin, _ in self.run_limits.values():
            spin.setEnabled(agent)
        self.model.setEnabled(agent and bool(self.providers))
        self.effort.setEnabled(agent and self.effort.count() > 1)

    def set_busy(self, busy):
        self.busy = busy
        self.sync_ready()

    def sync_ready(self):
        self.save_button.setEnabled(
            not self.busy and bool(self.name.text().strip()) and bool(self.prompt.toPlainText().strip())
        )

    def execution_policy(self, host):
        from codepulse.runtime_services import desktop_execution_policy
        policy = desktop_execution_policy(host)
        policy.update(self.model_source)
        policy['permission_mode'] = self.permission.currentData()
        index = self.model.currentData()
        if index is not None and index < len(self.providers):
            provider = self.providers[index]
            policy.update(provider_name=provider.name, provider_model=provider.model)
        if self.effort.currentData():
            policy['reasoning_level'] = self.effort.currentData()
        return policy

    def sync_trigger(self):
        key = self.trigger.currentData()
        self.timing.setCurrentIndex(1 if key == 'interval' else 2 if key == 'cron' else 0)
        self.when.setDisplayFormat('HH:mm' if key == 'daily' else 'yyyy-MM-dd HH:mm')
        # Time-only mode restricts the range to one day. Restore it before setting dates.
        if key != 'daily':
            self.when.setDateTimeRange(*self._date_range)
        self.expiry.setEnabled(key != 'date')
        self.sync_expiry()

    def sync_expiry(self):
        self.end_at.setVisible(self.trigger.currentData() != 'date' and self.expiry.currentData() == 'until')

    def reset(self, template=None):
        self.task_timezone = None
        self._loaded_times.clear()
        self._saved_limits = None
        self.limits_button.setChecked(False)
        self.toggle_limits(False)
        for spin, initial in self.run_limits.values():
            spin.setValue(initial)
        self.heading.setText('新建定时任务')
        self.save_button.setText('创建')
        self.name.clear()
        self.prompt.clear()
        self.kind.setCurrentIndex(0)
        self.trigger.setCurrentIndex(self.trigger.findData('daily'))
        stamp = QDateTime.currentDateTime().addDays(1)
        stamp.setTime(QTime(9, 0))
        self.when.setDateTime(stamp)
        self.seconds.setValue(0)
        self.minutes.setValue(60)
        self.cron.setText('0 9 * * *')
        self.expiry.setCurrentIndex(0)
        self.end_at.setDateTime(QDateTime.currentDateTime().addDays(30))
        self.advanced_button.setChecked(False)
        self.toggle_advanced(False)
        self.error.clear()
        if template is not None:
            _symbol, _cat, name, _summary, prompt, trigger, schedule_val, _lbl, kind = TEMPLATES[template]
            self.name.setText(name)
            self.prompt.setPlainText(prompt)
            self.kind.setCurrentIndex(self.kind.findData(kind))
            self.trigger.setCurrentIndex(self.trigger.findData(trigger))
            if trigger == 'cron':
                self.cron.setText(str(schedule_val))
            elif trigger == 'interval':
                self.minutes.setValue(int(schedule_val))

    def load_task(self, task, host):
        """Restore the complete definition, including non-default execution policy."""
        self.reset()
        self.configure(host)
        self.heading.setText('设置定时任务')
        self.save_button.setText('保存')
        spec = task['spec']
        self.task_timezone = spec['timezone']
        self._saved_limits = set(spec)
        for field, (spin, initial) in self.run_limits.items():
            spin.setValue(int(spec.get(field, initial)))
        self.name.setText(spec['name'])
        self.prompt.setPlainText(spec['prompt'])
        self.kind.setCurrentIndex(self.kind.findData(spec['kind']))
        trigger = spec.get('trigger', 'cron')
        self.trigger.setCurrentIndex(self.trigger.findData(trigger))
        if trigger == 'cron':
            self.cron.setText(spec['cron'])
        elif trigger == 'interval':
            self.minutes.setValue(spec['seconds'] // 60)
            self.seconds.setValue(spec['seconds'] % 60)
        elif trigger == 'date':
            self.when.setDateTime(self.wall_time(spec['run_at'], spec['timezone']))
        if spec.get('end_at'):
            self.expiry.setCurrentIndex(self.expiry.findData('until'))
            self.end_at.setDateTime(self.wall_time(spec['end_at'], spec['timezone']))
        for field, widget in (('run_at', self.when), ('end_at', self.end_at)):
            if spec.get(field) and (field != 'run_at' or trigger == 'date'):
                self._loaded_times[field] = (widget.dateTime(), spec[field])
        policy = spec.get('execution', spec.get('_execution', {}))
        self.permission.setCurrentIndex(max(0, self.permission.findData(policy.get('permission_mode', 'default'))))
        from codepulse.model_scope import validate_execution_source
        source = validate_execution_source(policy)
        matched = False
        for index, provider in enumerate(self.providers):
            if ((not source or source == self.model_source)
                    and (provider.name, provider.model) == (policy.get('provider_name'), policy.get('provider_model'))):
                self.model.setCurrentIndex(index)
                matched = True
                break
        if not matched and policy.get('provider_model'):
            self.model.addItem(model_selector_labels('', policy['provider_model'])[1] + '（未连接）', None)
            self.model.setCurrentIndex(self.model.count() - 1)
        self.effort.setCurrentIndex(max(0, self.effort.findData(policy.get('reasoning_level', ''))))

    @staticmethod
    def wall_time(value, zone):
        stamp = datetime.fromisoformat(value).astimezone(ZoneInfo(zone))
        return QDateTime(stamp.year, stamp.month, stamp.day, stamp.hour, stamp.minute, stamp.second)

    def _timestamp(self, field, widget):
        stamp = widget.dateTime()
        original = self._loaded_times.get(field)
        if original and original[0] == stamp:
            return original[1]
        return stamp.toString('yyyy-MM-ddTHH:mm:00')

    def arguments(self):
        from tzlocal import get_localzone_name
        from codepulse.automation.triggers import normalize_spec
        from codepulse.automation.specs import validate
        values = {
            'action': 'create',
            'name': self.name.text().strip(),
            'prompt': self.prompt.toPlainText().strip(),
            'kind': self.kind.currentData(),
            'timezone': self.task_timezone or get_localzone_name(),
        }
        key = self.trigger.currentData()
        if key == 'interval':
            values.update(trigger='interval', seconds=self.minutes.value() * 60 + self.seconds.value())
        elif key in {'cron', 'daily', 'weekly'}:
            stamp = self.when.dateTime()
            cron = (self.cron.text().strip() if key == 'cron' else
                    f'{stamp.time().minute()} {stamp.time().hour()} * * '
                    + (str(stamp.date().dayOfWeek() - 1) if key == 'weekly' else '*'))
            values.update(trigger='cron', cron=cron)
        else:
            values.update(trigger='date', run_at=self._timestamp('run_at', self.when))
        if key != 'date' and self.expiry.currentData() == 'until':
            values['end_at'] = self._timestamp('end_at', self.end_at)
        if values['kind'] == 'agent':
            # Renaming an old task must not rewrite unspecified policy defaults.
            for field, (spin, initial) in self.run_limits.items():
                if self._saved_limits is None or field in self._saved_limits or spin.value() != initial:
                    values[field] = spin.value()
        validate('schedule', values)
        normalize_spec(values)
        return values


def status_pill_qss(bg_token: str = 'hover', fg_token: str = 'ink_soft') -> str:
    """Shared QSS for automation status pills across hub and detail header."""
    return (
        f'QLabel#hubStatusPill {{ background:@{bg_token}; color:@{fg_token};'
        ' border-radius:10px; padding:3px 10px; font-size:12px; font-weight:500; }'
    )


TASK_CARD_ACTION_QSS = (
    'QPushButton#taskCardAction { background:transparent; color:@ink_soft; border:1px solid @border_strong;'
    ' border-radius:8px; padding:4px 12px; font-size:12px; font-weight:500; }'
    'QPushButton#taskCardAction:hover { background:@hover; border-color:@focus; color:@ink; }'
    'QPushButton#taskCardAction:disabled { color:@muted; }'
)


def style_workspace(page):
    dark = theme.is_dark()
    cta_bg = '@ink' if dark else '@checked'
    cta_fg = '@canvas' if dark else '@checked_ink'
    cta_hover = '@ink_soft' if dark else '@ink'
    template = (
        'QWidget#automationPage, QWidget#taskContent, QWidget#taskHub { background:transparent; color:@ink; }'
        'QFrame#taskTemplateCard, QFrame#pulseTaskCard { background:transparent; border:0; }'
        'QFrame#taskCardDivider { background:@divider; border:0; }'
        'QLabel { color:@ink; background:transparent; border:0; }'
        'QLabel#hubTitle { font-size:20px; font-weight:700; }'
        'QLabel#taskSectionTitle { font-size:13px; font-weight:500; color:@ink; }'
        'QLabel#taskCardTitle { font-size:13px; font-weight:500; color:@ink; }'
        'QLabel#taskCardSummary { color:@ink_soft; font-size:12px; font-weight:400; }'
        'QLabel#taskScheduleTag, QLabel#taskFaint[scheduleTag="true"] { color:@muted; background:@hover; border-radius:5px; padding:1px 7px 3px 7px; font-size:11px; font-weight:400; }'
        'QLabel#taskCategoryTag { color:@muted; background:@hover; border-radius:5px; padding:1px 7px 3px 7px; font-size:11px; font-weight:400; }'
        'QLabel#taskCardCta { color:@muted; font-size:11.5px; font-weight:500; }'
        'QLabel#taskMuted, QLabel#taskEmptyHint { color:@muted; font-size:11.5px; font-weight:400; }'
        'QLabel#taskFaint { color:@faint; font-size:11.5px; font-weight:400; }'
        'QLabel#taskError { color:@danger; font-weight:400; }'
        + status_pill_qss('hover', 'ink_soft') +
        f'QLineEdit#hubSearch {{ color:@ink; background:{"#131418" if dark else "#ffffff"}; border:1px solid {"#252832" if dark else "#e2e2e2"};'
        ' border-radius:16px; padding:4px 12px; font-size:12px; font-weight:400; }'
        'QLineEdit#hubSearch:focus { border-color:@focus; }'
        'QPushButton { background:transparent; color:@ink_soft; border:1px solid @border_strong;'
        ' border-radius:9px; padding:7px 12px; }'
        'QPushButton:hover { background:@hover; } QPushButton:disabled { color:@muted; }'
        'QPushButton#taskFlat { border:0; text-align:left; padding:7px 26px 7px 4px; }'
        'QPushButton#taskBackLink { border:0; padding:0 10px 2px 10px; border-radius:8px; color:@muted; font-size:13px; font-weight:500; }'
        'QPushButton#taskBackLink:hover { background:@hover; color:@ink; }'
        'QPushButton#taskPrimaryCTA, QPushButton#taskPrimaryCTA:hover, QPushButton#taskPrimaryCTA:disabled {'
        ' background:transparent; border:0; padding:0; }'
        'QPushButton#hubFilter { color:@muted; border:0; padding:0 14px 2px 14px; border-radius:15px; font-size:12.5px; font-weight:500; }'
        'QPushButton#hubFilter:hover { background:@hover; color:@ink; }'
        'QPushButton#hubFilter:checked { color:@ink; background:@selected; }'
        'QPushButton#hubGhostToggle { border:1px solid @border_strong; border-radius:14px; padding:0 12px 2px 12px; color:@muted; font-size:12px; font-weight:500; }'
        'QPushButton#hubGhostToggle:checked { background:@selected; color:@ink; border-color:@focus; }'
        'QPushButton#taskCardIconBtn { border:0; border-radius:7px; padding:0; color:@muted; font-size:16px; }'
        'QPushButton#taskCardIconBtn:hover { background:@hover; color:@ink; }'
        + TASK_CARD_ACTION_QSS +
        'QPushButton#taskCardLinkBtn { border:0; border-radius:8px; padding:3px 8px 5px 8px; color:@ink_soft; font-size:12px; }'
        'QPushButton#taskCardLinkBtn:hover { background:@hover; color:@ink; }'
        f'QPushButton#taskPrimary {{ background:{cta_bg}; color:{cta_fg}; border-color:{cta_bg};'
        ' border-radius:17px; padding:0 20px 2px 20px; font-size:13px; font-weight:500; }'
        f'QPushButton#taskPrimary:hover {{ background:{cta_hover}; border-color:{cta_hover}; }}'
        'QPushButton#taskPrimary:disabled { background:@hover; color:@muted; border-color:@border; }'
        'QPushButton#taskCancel { background:@hover; border-color:transparent; border-radius:17px; padding:0 20px 2px 20px; font-size:13px; font-weight:500; }'
        'QPushButton#taskClose { border:0; font-size:23px; padding:0; }'
        'QLineEdit, QPlainTextEdit, QDateTimeEdit, QSpinBox, QComboBox {'
        ' background:@sheet; color:@ink; border:1px solid @border_strong; border-radius:8px; padding:7px 10px; }'
        'QComboBox QAbstractItemView { background:@sheet; color:@ink; selection-background-color:@selected; }'
        'QComboBox { padding-right:24px; }'
        ' QComboBox::down-arrow, QDateTimeEdit::down-arrow, QDateTimeEdit::up-arrow,'
        ' QSpinBox::up-arrow, QSpinBox::down-arrow { image:none; width:0; height:0; }'
        'QDateTimeEdit::up-button, QDateTimeEdit::down-button, QSpinBox::up-button, QSpinBox::down-button {'
        ' background:transparent; border:0; }'
        'QComboBox#taskChatModel { background:transparent; border:0; }'
        'QComboBox::drop-down, QDateTimeEdit::drop-down { border:0; width:22px; background:transparent; }'
        'QFrame#taskFormCard { background:@sheet; border:1px solid @border_strong; border-radius:14px; }'
        'QFrame#taskFormRow { background:transparent; border:0; }'
        'QLineEdit#taskNameInline { background:transparent; color:@ink; border:0; padding:10px 18px; }'
        'QPlainTextEdit#taskPromptInline { background:transparent; color:@ink; border:0; padding:10px 18px; font-size:14px; }'
        'QFrame#taskFormRow QComboBox, QFrame#taskFormRow QDateTimeEdit, QFrame#taskFormRow QSpinBox {'
        ' background:@field; color:@ink; border:1px solid @border_strong; border-radius:8px; padding:6px 26px 6px 10px; }'
        'QLineEdit#taskCronEdit {'
        ' background:@field; color:@ink; border:1px solid @border_strong; border-radius:8px; padding:6px 10px; }'
        'QDateTimeEdit QLineEdit, QSpinBox QLineEdit { background:transparent; border:0; padding:0; margin:0; }'
        'QFrame#taskFormRow QComboBox:hover, QFrame#taskFormRow QDateTimeEdit:hover,'
        ' QFrame#taskFormRow QSpinBox:hover, QLineEdit#taskCronEdit:hover { border-color:@focus; }'
        'QFrame#taskSettingCard, QFrame#taskSettingRow {'
        ' background:@sheet; border:1px solid @border_strong; border-radius:14px; }'
        'QWidget#taskDetailHeader { border-bottom:1px solid @divider; }'
        'QScrollArea { background:transparent; border:0; }'
        'QScrollArea#taskHubScroll QScrollBar:vertical, QScrollArea#taskFormScroll QScrollBar:vertical {'
        ' background:transparent; width:10px; margin:4px 0 12px 0; padding:0; border:none; }'
        'QScrollArea#taskHubScroll QScrollBar::handle:vertical, QScrollArea#taskFormScroll QScrollBar::handle:vertical {'
        ' background:@shell_scrollbar; border-radius:3px; min-height:30px; margin:0 2px; border:none; }'
        'QScrollArea#taskHubScroll QScrollBar::handle:vertical:hover, QScrollArea#taskFormScroll QScrollBar::handle:vertical:hover {'
        ' background:@muted; }'
        'QScrollArea#taskHubScroll QScrollBar::handle:vertical:disabled, QScrollArea#taskFormScroll QScrollBar::handle:vertical:disabled {'
        ' background:transparent; }'
        'QScrollArea#taskHubScroll QScrollBar::add-line:vertical, QScrollArea#taskHubScroll QScrollBar::sub-line:vertical,'
        ' QScrollArea#taskFormScroll QScrollBar::add-line:vertical, QScrollArea#taskFormScroll QScrollBar::sub-line:vertical { height:0; border:none; }'
        'QScrollArea#taskHubScroll QScrollBar::add-page:vertical, QScrollArea#taskHubScroll QScrollBar::sub-page:vertical,'
        ' QScrollArea#taskFormScroll QScrollBar::add-page:vertical, QScrollArea#taskFormScroll QScrollBar::sub-page:vertical { background:transparent; }'
        'QScrollArea > QWidget > QWidget { background:transparent; }'
        'QTextBrowser { background:transparent; color:@ink; border:0; padding:0; }')
    if theme.animation_enabled():
        template = template.replace('@sheet', '@glass_bg')
    page.setProperty('_codepulseStandaloneStyle', True)
    # 样式表仅挂在 page 根节点一次：hub_scroll / form_scroll / detail 均是其后代，
    # 重复写入会触发整棵子树多次重抛光；且不登记 STYLE_TEMPLATE_PROPERTY，
    # 避免 refresh_widgets 先套旧字面量模板、_refresh_theme_palette 再重写第二遍。
    page.setProperty(theme.STYLE_TEMPLATE_PROPERTY, None)
    theme.apply_stylesheet(page, theme.css(template))
