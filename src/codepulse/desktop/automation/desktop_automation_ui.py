"""Two-column task workspace: an introductory gallery and a real creation form."""
from __future__ import annotations

from PySide6.QtCore import QDateTime, QPointF, QTime, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QDateTimeEdit, QFrame, QGridLayout, QHBoxLayout, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
    QLineEdit, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget,
    QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox
from codepulse.glass import label
from codepulse.provider_catalog import model_display_name, model_selector_labels


def button(text, callback, name=''):
    control = QPushButton(text)
    control.setObjectName(name)
    control.setCursor(Qt.CursorShape.PointingHandCursor)
    control.clicked.connect(callback)
    return control


class TaskListDelegate(QStyledItemDelegate):
    """Paint selection behind the explicit two-label row, without duplicate text."""
    def paint(self, painter, option, index):
        option = QStyleOptionViewItem(option)
        self.initStyleOption(option, index)
        option.text = ''
        option.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, option, painter, option.widget)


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
            paint_chevron(self, self.width() - 13)


class AdvancedButton(QPushButton):
    def __init__(self, callback):
        super().__init__('高级')
        self.setObjectName('taskFlat')
        self.setCheckable(True)
        self.setMinimumWidth(82)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(callback)

    def paintEvent(self, event):
        super().paintEvent(event)
        paint_chevron(self, self.width() - 17, expanded=self.isChecked())


class TaskIcon(QWidget):
    def __init__(self, symbol, size=24):
        super().__init__()
        self.symbol = symbol
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import ICONS, icon
        ICONS.update({
            'task_book': '<path d="M12 5c-3-2-7-2-9-1v15c3-1 6-1 9 1 3-2 6-2 9-1V4c-2-1-6-1-9 1v15"/>',
            'task_price': '<path d="M3 4h9l9 9-8 8-10-10V4Z"/><circle cx="7.5" cy="8" r="1"/>',
            'task_music': '<path d="M9 18V5l11-2v13M9 8l11-2"/><ellipse cx="6" cy="18" rx="3" ry="2"/><ellipse cx="17" cy="16" rx="3" ry="2"/>',
            'task_meal': '<path d="M4 3v6c0 3 6 3 6 0V3M7 3v18M20 21V3c-5 1-6 10 0 10"/>',
            'task_sleep': '<path d="M20 15A9 9 0 0 1 9 3a9 9 0 1 0 11 12Z"/>',
            'task_plane': '<path d="m22 2-7 20-4-9-9-4 20-7ZM11 13l6-6"/>',
        })
        with QPainter(self) as painter:
            icon(self.symbol, theme.token('ink_soft'), self.devicePixelRatioF(), self.width()).paint(painter, self.rect())


TEMPLATES = (
    ('task_book', '找些周末读物', '每周六，为我推荐一篇值得一读的文章。', '0 9 * * 5', 'agent'),
    ('task_price', '价格提醒', '每天查看关注商品的价格，整理价格变化。', '0 9 * * *', 'agent'),
    ('task_music', '查找演出', '每周查找我所在城市的音乐演出。', '0 10 * * 4', 'agent'),
    ('task_meal', '每周饮食计划', '规划下一周的餐食，并列出食材采购清单。', '0 10 * * 6', 'agent'),
    ('task_sleep', '睡眠提醒', '该放下手机、准备休息了。', '0 22 * * *', 'reminder'),
    ('task_plane', '为旅行搜索航班', '查询旅行航班并整理价格。', '0 9 * * *', 'agent'),
)

WEEKEND_PROMPT = ('每周六，帮我找一篇最近两周内发表、可免费阅读的优秀文章或随笔。'
                  '根据你对我兴趣的了解来挑选，或在科学、文化和历史三个主题之间轮换。'
                  '附上发布日期、原文链接、预计阅读时长和推荐理由，尽量避免重复推荐。')


def scroll_page():
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QScrollArea.Shape.NoFrame)
    scroll.viewport().setAutoFillBackground(False)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    body = QWidget()
    scroll.setWidget(body)
    return scroll, body


class TaskGallery(QWidget):
    def __init__(self, choose):
        super().__init__()
        # Allow the scroll area to shrink to the current layout minimum instead
        # of retaining a taller size hint from the previous single-column layout.
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 32, 28, 32)
        outer.addStretch(1)
        content = self.inner = QWidget()
        content.setMaximumWidth(820)
        column = QVBoxLayout(content)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)
        column.addWidget(TaskIcon('clock', 54), 0, Qt.AlignmentFlag.AlignHCenter)
        title = label('安排任务', font_size=23)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        column.addWidget(title)
        hint = label('让 CodePulse 定期处理任务，在需要时提醒你。', 'taskMuted', font_size=14)
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setWordWrap(True)
        column.addWidget(hint)
        column.addSpacing(22)
        self.grid = QGridLayout()
        self.grid.setSpacing(16)
        self.cards = []
        for index, (symbol, name, prompt, _cron, _kind) in enumerate(TEMPLATES):
            card = QPushButton()
            card.setObjectName('taskTemplate')
            card.setAccessibleName(name)
            card.setCursor(Qt.CursorShape.PointingHandCursor)
            card.setMinimumHeight(98)
            row = QHBoxLayout(card)
            row.setContentsMargins(20, 18, 20, 18)
            row.setSpacing(16)
            row.addWidget(TaskIcon(symbol))
            text = QVBoxLayout()
            heading = label(name, font_size=16)
            detail = label(prompt, 'taskMuted', font_size=13)
            for widget in (heading, detail):
                widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                widget.setWordWrap(True)
                text.addWidget(widget)
            row.addLayout(text, 1)
            card.clicked.connect(lambda _=False, i=index: choose(i))
            self.cards.append(card)
        column.addLayout(self.grid)
        centered = QHBoxLayout()
        centered.addStretch(1)
        centered.addWidget(content, 100)
        centered.addStretch(1)
        outer.addLayout(centered)
        outer.addStretch(1)
        self.columns = 0
        self.reflow()

    def reflow(self):
        columns = 2 if self.width() >= 660 else 1
        if columns == self.columns:
            return
        self.columns = columns
        for index, card in enumerate(self.cards):
            self.grid.addWidget(card, index // columns, index % columns)
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(1, 1 if columns == 2 else 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()


class TaskForm(QWidget):
    def __init__(self, save, cancel):
        super().__init__()
        self.setMaximumWidth(940)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self.busy = False
        self.task_timezone = None
        self.providers = []
        column = QVBoxLayout(self)
        column.setContentsMargins(32, 32, 32, 32)
        column.setSpacing(20)
        heading = QHBoxLayout()
        self.heading = label('新建定时任务', font_size=23)
        heading.addWidget(self.heading)
        heading.addStretch()
        self.close_button = button('×', cancel, 'taskClose')
        self.close_button.setAccessibleName('取消新建任务')
        self.close_button.setFixedSize(34, 34)
        heading.addWidget(self.close_button)
        column.addLayout(heading)
        self.name = QLineEdit()
        self.name.setObjectName('taskName')
        self.name.setAccessibleName('任务名称')
        self.name.setMaxLength(120)
        self.name.setPlaceholderText('输入任务名称')
        self.name.setMinimumHeight(48)
        column.addWidget(self.name)
        composer = QFrame(objectName='taskComposer')
        compose = QVBoxLayout(composer)
        compose.setContentsMargins(16, 16, 16, 12)
        compose.setSpacing(12)
        self.prompt = QPlainTextEdit()
        self.prompt.setObjectName('taskPrompt')
        self.prompt.setAccessibleName('任务提示词')
        self.prompt.setPlaceholderText('添加提示词，描述你希望定期完成的任务…')
        self.prompt.setMinimumHeight(180)
        compose.addWidget(self.prompt)
        self.kind = AnimatedComboBox()
        self.kind.addItem('自动执行任务', 'agent')
        self.kind.addItem('仅发送提醒', 'reminder')
        self.kind.setFixedWidth(154)
        self.kind.setAccessibleName('任务类型')
        toolbar = QHBoxLayout()
        toolbar.addStretch(1)
        toolbar.addWidget(self.kind)
        compose.addLayout(toolbar)
        self.permission = AnimatedComboBox()
        for title, mode in [('默认权限', 'default'), ('允许编辑', 'acceptEdits'), ('完全访问', 'bypassPermissions')]:
            self.permission.addItem(title, mode)
        self.permission.setAccessibleName('执行权限')
        self.permission.setFixedWidth(160)
        self.permission.setToolTip('任务使用此权限档位和当前启用的工具。需要交互批准的操作会停止并记录。')
        access = QHBoxLayout()
        access.addWidget(label('执行权限', 'taskMuted', font_size=13))
        access.addWidget(self.permission)
        access.addStretch()
        compose.addLayout(access)
        column.addWidget(composer)
        self.trigger = AnimatedComboBox()
        for title, key in [('一次性', 'date'), ('每天', 'daily'), ('每周', 'weekly'), ('固定间隔', 'interval'), ('自定义 cron', 'cron')]:
            self.trigger.addItem(title, key)
        self.trigger.setAccessibleName('重复频率')
        self.when = TaskDateTimeEdit(QDateTime.currentDateTime().addSecs(3600))
        self.when.setDisplayFormat('yyyy-MM-dd HH:mm')
        self.when.setCalendarPopup(True)
        self.when.setAccessibleName('执行时间')
        self.minutes = QSpinBox()
        self.minutes.setRange(1, 525600)
        self.minutes.setValue(60)
        self.minutes.setSuffix(' 分钟')
        self.minutes.setAccessibleName('执行间隔')
        self.cron = QLineEdit('0 9 * * *')
        self.cron.setPlaceholderText('分 时 日 月 周，例如 0 9 * * 0-4')
        self.cron.setAccessibleName('Cron 表达式')
        self.cron.setToolTip('分 时 日 月 周；周一为 0，周日为 6。例如：0 9 * * 0-4')
        self.timing = QStackedWidget()
        for widget in (self.when, self.minutes, self.cron):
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
        self.schedule_grid = QGridLayout()
        self.schedule_grid.setSpacing(14)
        self.schedule_cards = [self.setting_card('重复', self.trigger),
                               self.setting_card('时间', self.timing),
                               self.setting_card('有效期', expiry_body)]
        self.schedule_columns = 0
        column.addLayout(self.schedule_grid)
        self.advanced_button = AdvancedButton(self.toggle_advanced)
        column.addWidget(self.advanced_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.advanced = QWidget()
        advanced_layout = QVBoxLayout(self.advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(12)
        self.model = AnimatedComboBox()
        self.model.setAccessibleName('执行模型')
        self.effort = AnimatedComboBox()
        self.effort.setAccessibleName('推理强度')
        for title, widget in [('模型', self.model), ('强度', self.effort)]:
            advanced_layout.addWidget(self.setting_row(title, widget))
        column.addWidget(self.advanced)
        self.advanced.hide()
        self.error = label('', 'taskError', font_size=13)
        self.error.setWordWrap(True)
        column.addWidget(self.error)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button('取消', cancel, 'taskCancel'))
        self.save_button = button('创建', save, 'taskPrimary')
        self.save_button.setMinimumWidth(86)
        actions.addWidget(self.save_button)
        column.addLayout(actions)
        column.addStretch(1)
        self.trigger.currentIndexChanged.connect(self.sync_trigger)
        self.expiry.currentIndexChanged.connect(self.sync_expiry)
        self.kind.currentIndexChanged.connect(self.sync_kind)
        self.model.currentIndexChanged.connect(self.sync_model)
        self.name.textChanged.connect(self.sync_ready)
        self.prompt.textChanged.connect(self.sync_ready)
        for control in (self.trigger, self.when, self.minutes, self.cron, self.expiry, self.end_at,
                        self.kind, self.permission, self.model, self.effort):
            control.setMinimumWidth(0)
            control.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        for control in (self.kind, self.permission):
            control.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.reflow()
        self.sync_trigger()
        self.sync_ready()

    @staticmethod
    def setting_card(title, control):
        card = QFrame(objectName='taskSettingCard')
        card.setMinimumHeight(76)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(5)
        layout.addWidget(label(title, 'taskMuted', font_size=12))
        layout.addWidget(control)
        return card

    @staticmethod
    def setting_row(title, control):
        row = QFrame(objectName='taskSettingRow')
        row.setMinimumHeight(52)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(16, 8, 12, 8)
        layout.addWidget(label(title, font_size=14))
        layout.addStretch(1)
        layout.addWidget(control, 2)
        return row

    def reflow(self):
        columns = 3 if self.width() >= 720 else 1
        if columns != self.schedule_columns:
            self.schedule_columns = columns
            for index, card in enumerate(self.schedule_cards):
                self.schedule_grid.addWidget(card, index // columns, index % columns, Qt.AlignmentFlag.AlignTop)
            for index in range(3):
                self.schedule_grid.setColumnStretch(index, 1 if index < columns else 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()

    def toggle_advanced(self, checked):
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
        self.model.setEnabled(agent and bool(self.providers))
        self.effort.setEnabled(agent and self.effort.count() > 1)

    def set_busy(self, busy):
        self.busy = busy
        self.sync_ready()

    def sync_ready(self):
        self.save_button.setEnabled(not self.busy and bool(self.name.text().strip())
                                    and bool(self.prompt.toPlainText().strip()))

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
        self.when.setToolTip('每周按所选日期的星期执行。' if key == 'weekly' else '')
        self.expiry.setEnabled(key != 'date')
        self.sync_expiry()

    def sync_expiry(self):
        self.end_at.setVisible(self.trigger.currentData() != 'date' and self.expiry.currentData() == 'until')

    def reset(self, template=None):
        self.task_timezone = None
        self.heading.setText('新建定时任务')
        self.save_button.setText('创建')
        self.name.clear()
        self.prompt.clear()
        self.kind.setCurrentIndex(0)
        self.trigger.setCurrentIndex(self.trigger.findData('daily'))
        stamp = QDateTime.currentDateTime().addDays(1)
        stamp.setTime(QTime(9, 0))
        self.when.setDateTime(stamp)
        self.minutes.setValue(60)
        self.cron.setText('0 9 * * *')
        self.expiry.setCurrentIndex(0)
        self.end_at.setDateTime(QDateTime.currentDateTime().addDays(30))
        self.advanced_button.setChecked(False)
        self.toggle_advanced(False)
        self.error.clear()
        if template is not None:
            _symbol, name, prompt, cron, kind = TEMPLATES[template]
            self.name.setText(name)
            context = {'task_price': '\n商品名称和链接：', 'task_music': '\n城市和喜欢的音乐类型：',
                       'task_plane': '\n出发地、目的地和出行日期：'}.get(_symbol, '')
            self.prompt.setPlainText(prompt + context)
            self.cron.setText(cron)
            self.trigger.setCurrentIndex(self.trigger.findData('cron'))
            self.kind.setCurrentIndex(self.kind.findData(kind))

    def load_task(self, task, host):
        """Restore the complete definition, including non-default execution policy."""
        self.reset()
        self.configure(host)
        self.heading.setText('设置定时任务')
        self.save_button.setText('保存')
        spec = task['spec']
        self.task_timezone = spec['timezone']
        self.name.setText(spec['name'])
        self.prompt.setPlainText(spec['prompt'])
        self.kind.setCurrentIndex(self.kind.findData(spec['kind']))
        trigger = spec.get('trigger', 'cron')
        self.trigger.setCurrentIndex(self.trigger.findData(trigger))
        if trigger == 'cron':
            self.cron.setText(spec['cron'])
        elif trigger == 'interval':
            self.minutes.setValue(spec['seconds'] // 60)
        elif trigger == 'date':
            self.when.setDateTime(self.wall_time(spec['run_at'], spec['timezone']))
        if spec.get('end_at'):
            self.expiry.setCurrentIndex(self.expiry.findData('until'))
            self.end_at.setDateTime(self.wall_time(spec['end_at'], spec['timezone']))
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
        from datetime import datetime
        from zoneinfo import ZoneInfo
        stamp = datetime.fromisoformat(value).astimezone(ZoneInfo(zone))
        return QDateTime(stamp.year, stamp.month, stamp.day, stamp.hour, stamp.minute, stamp.second)

    def arguments(self):
        from tzlocal import get_localzone_name
        from codepulse.automation.triggers import normalize_spec
        from codepulse.automation.specs import validate
        values = {'action': 'create', 'name': self.name.text().strip(), 'prompt': self.prompt.toPlainText().strip(),
                  'kind': self.kind.currentData(), 'timezone': self.task_timezone or get_localzone_name()}
        key = self.trigger.currentData()
        if key == 'interval':
            values.update(trigger='interval', seconds=self.minutes.value() * 60)
        elif key in {'cron', 'daily', 'weekly'}:
            stamp = self.when.dateTime()
            cron = (self.cron.text().strip() if key == 'cron' else
                    f'{stamp.time().minute()} {stamp.time().hour()} * * '
                    + (str(stamp.date().dayOfWeek() - 1) if key == 'weekly' else '*'))
            values.update(trigger='cron', cron=cron)
        else:
            # The selected IANA zone defines this wall time, including DST validation.
            values.update(trigger='date', run_at=self.when.dateTime().toString('yyyy-MM-ddTHH:mm:00'))
        if key != 'date' and self.expiry.currentData() == 'until':
            values['end_at'] = self.end_at.dateTime().toString('yyyy-MM-ddTHH:mm:00')
        validate('schedule', values)
        normalize_spec(values)
        return values


def style_workspace(page):
    template = (
        'QWidget#automationPage, QWidget#taskContent { background:transparent; color:@ink; }'
        'QWidget#taskSidebar { background:transparent; border-right:1px solid @border; }'
        'QLabel { color:@ink; background:transparent; border:0; }'
        'QLabel#taskMuted { color:@muted; } QLabel#taskError { color:@danger; }'
        'QPushButton { background:transparent; color:@ink_soft; border:1px solid @border;'
        ' border-radius:9px; padding:8px 12px; }'
        'QPushButton:hover { background:@hover; } QPushButton:disabled { color:@muted; }'
        'QPushButton#taskFlat { border:0; text-align:left; }'
        'QPushButton#taskPrimary { background:@accent_soft; color:@accent; border-color:@accent_soft; }'
        'QPushButton#taskPrimary:disabled { background:@hover; color:@muted; border-color:@hover; }'
        'QPushButton#taskCancel { background:@hover; border-color:transparent; border-radius:18px; padding:9px 22px; }'
        'QPushButton#taskClose { border:0; font-size:23px; padding:0; }'
        'QPushButton#taskTemplate { background:@sheet; border:1px solid @border; border-radius:18px; }'
        'QPushButton#taskTemplate:hover { background:@hover; border-color:@border_strong; }'
        'QListWidget { background:transparent; color:@ink; border:0; outline:0; }'
        'QListWidget::item { padding:0; margin:2px 0; border-radius:8px; }'
        'QListWidget::item:selected { background:@selected; }'
        'QListWidget::item:hover { background:@hover; }'
        'QLineEdit, QPlainTextEdit, QDateTimeEdit, QSpinBox, QComboBox {'
        ' background:@sheet; color:@ink; border:1px solid @border; border-radius:7px; padding:8px; }'
        'QComboBox QAbstractItemView { background:@sheet; color:@ink; selection-background-color:@selected; }'
        'QComboBox { padding-right:24px; } QComboBox::down-arrow, QDateTimeEdit::down-arrow { image:none; }'
        'QComboBox#taskChatModel { background:transparent; border:0; }'
        'QComboBox::drop-down, QDateTimeEdit::drop-down { border:0; width:22px; background:transparent; }'
        'QFrame#taskComposer { background:@sheet; border:1px solid @border; border-radius:22px; }'
        'QPlainTextEdit#taskPrompt { background:transparent; border:0; padding:4px; font-size:15px; }'
        'QLineEdit#taskName { border-radius:12px; padding:8px 14px; }'
        'QFrame#taskSettingCard, QFrame#taskSettingRow {'
        ' background:@sheet; border:1px solid @border; border-radius:16px; }'
        'QFrame#taskSettingCard QComboBox, QFrame#taskSettingCard QDateTimeEdit,'
        ' QFrame#taskSettingCard QSpinBox, QFrame#taskSettingCard QLineEdit,'
        ' QFrame#taskSettingRow QComboBox, QFrame#taskSettingRow QSpinBox, QFrame#taskSettingRow QLineEdit {'
        ' border:0; background:transparent; padding:6px 24px 6px 2px; }'
        # 滚动区只负责滚动：底色交给 automationPage 沿窗口外形画。这里的矩形
        # 底色会把窗口右下圆角盖成直角（用户报过「四个角不一致」）。
        'QScrollArea { background:transparent; border:0; }'
        'QScrollArea#taskFormScroll QScrollBar:vertical { background:transparent; width:10px; margin:0; }'
        'QScrollArea#taskFormScroll QScrollBar::handle:vertical {'
        ' background:@border_strong; border-radius:5px; min-height:24px; }'
        'QScrollArea#taskFormScroll QScrollBar::handle:vertical:disabled { background:transparent; }'
        'QScrollArea#taskFormScroll QScrollBar::add-line:vertical,'
        ' QScrollArea#taskFormScroll QScrollBar::sub-line:vertical { height:0; }'
        'QScrollArea#taskFormScroll QScrollBar::add-page:vertical,'
        ' QScrollArea#taskFormScroll QScrollBar::sub-page:vertical { background:transparent; }'
        'QScrollArea > QWidget > QWidget { background:transparent; }'
        'QTextBrowser { background:transparent; color:@ink; border:0; padding:0; }')
    if theme.animation_enabled():
        template = template.replace('@sheet', '@glass_bg')
    theme.style_widget(page, template)
    # The transcript's deferred theme boundary gives sibling branches their
    # own window stylesheet. Keep task rules local to those same branches so
    # generic transparent button rules cannot erase the template card surfaces.
    for branch in (page.sidebar, page.gallery_scroll, page.form_scroll, page.detail):
        theme.style_widget(branch, template)
