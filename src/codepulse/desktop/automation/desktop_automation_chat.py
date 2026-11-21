"""Conversation presentation for a persisted scheduled task."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QAction, QPalette
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QSizePolicy,
    QVBoxLayout, QWidget,
)

from codepulse.desktop.automation.desktop_automation_ui import TaskIcon, button
from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.theme.desktop_typography import text_font
from codepulse.glass import LiquidPanel, PromptEdit, button as chat_button, label
from codepulse.glass.controls import GlassSelector, GlassSessionPopup
from codepulse.preferences import Preferences
from codepulse.provider_catalog import model_display_name, model_selector_labels
from codepulse.desktop.theme import desktop_theme as theme


WEEKDAYS = ('一', '二', '三', '四', '五', '六', '日')


def next_time(task):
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


def recurrence(spec):
    if spec.get('trigger') == 'interval':
        return f"每 {spec['seconds'] // 60} 分钟"
    if spec.get('trigger') == 'date':
        return '一次性任务'
    parts = spec.get('cron', '').split()
    if len(parts) == 5:
        minute, hour, day, month, week = parts
        if minute.isdigit() and hour.isdigit() and day == month == '*':
            prefix = '每天' if week == '*' else ('每周' + WEEKDAYS[int(week)]
                                                if week.isdigit() and int(week) < 7 else '按计划')
            return f'{prefix} {int(hour):02d}:{int(minute):02d}'
    return '按计划执行'


class TaskConversation(QWidget):
    permission_requested = Signal(str)

    def __init__(self, edit, mutate, send, host):
        super().__init__()
        self.task_id = None
        self.drafts = {}
        self.model_choices = {}
        self.host = host
        self.rendered = None
        self.busy = False
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        header = QHBoxLayout()
        header.setContentsMargins(24, 16, 20, 16)
        self.title = label('', font_size=16)
        self.title.setMinimumWidth(0)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self.title, 1)
        self._action_popup = None
        self.action_controls = {}
        settings_action = QAction('任务设置', self)
        settings_action.triggered.connect(edit)
        self._menu_actions = [settings_action, None]
        for title, action in [('暂停', 'pause'), ('恢复', 'resume'), ('续做上次任务', 'continue_run'), ('立即执行', 'run_now'), ('删除', 'delete')]:
            control = QAction(title, self)
            control.triggered.connect(lambda _checked=False, key=action: mutate(key))
            # 删除任务不可逆，菜单里单独标红（`_show_actions` 读这个标记）。
            control.setProperty('dangerAction', action == 'delete')
            self.action_controls[action] = control
            self._menu_actions.append(control)
        self.more = button('⋯', self._show_actions, 'taskFlat')
        self.more.setAccessibleName('任务操作')
        self.more.popup_toggle = PopupToggle.attach(
            self.more, lambda: popup_open(self._action_popup), self._dismiss_actions)
        header.addWidget(self.more)
        root.addLayout(header)
        lane = QWidget()
        outer = QHBoxLayout(lane)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.addStretch(1)
        self.transcript = self.scroll = ChatTranscript()
        self.transcript.project = host.project
        self.transcript.setMaximumWidth(820)
        self.transcript.setMinimumWidth(0)
        self.transcript.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.transcript.apply_appearance(getattr(host, 'preferences', None) or Preferences())
        self.transcript.editRequested.connect(lambda _message: edit())
        self.user_message = self.transcript.start_message('user', historical=True, history_index=0)
        self.confirmation_message = self.transcript.start_message('assistant', historical=True, literal=True)
        self.prompt = self.user_message.body
        self.confirmation = self.confirmation_message.body
        card = QFrame(objectName='taskSettingRow')
        row = QHBoxLayout(card)
        row.setContentsMargins(16, 14, 16, 14)
        row.setSpacing(14)
        row.addWidget(TaskIcon('clock', 28))
        text = QVBoxLayout()
        self.card_title = label('', font_size=14)
        self.card_title.setWordWrap(True)
        self.next_run = label('', 'taskMuted', font_size=13)
        self.next_run.setWordWrap(True)
        text.addWidget(self.card_title)
        text.addWidget(self.next_run)
        row.addLayout(text, 1)
        self.open_button = button('打开', edit)
        row.addWidget(self.open_button)
        self.confirmation_message.column_layout.insertWidget(
            self.confirmation_message.column_layout.indexOf(self.confirmation_message.footer_slot), card)
        self.results_message = self.transcript.start_message('assistant', historical=True, literal=True)
        self.results = self.results_message.body
        outer.addWidget(self.transcript, 100)
        outer.addStretch(1)
        root.addWidget(lane, 1)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(24, 8, 24, 20)
        bottom.addStretch(1)
        composer = self.composer = LiquidPanel(radius=24, strength=.8)
        composer.setObjectName('composer')
        composer.setMaximumWidth(820)
        composer.setMinimumWidth(0)
        composer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        compose = QVBoxLayout(composer)
        compose.setContentsMargins(18, 14, 16, 11)
        compose.setSpacing(8)
        self.input = PromptEdit()
        self.input.setObjectName('promptInput')
        self.input.setFont(text_font(16))
        theme.style_widget(self.input, 'QPlainTextEdit { background:transparent; color:@ink; border:0; padding:0; }')
        self.input.setPlaceholderText('补充任务要求，发送后保存到此任务…')
        self.input.setAccessibleName('补充任务要求')
        self.input.setTabChangesFocus(True)
        self.input.submitted.connect(send)
        self.input.attachments_enabled = lambda: False
        self.input.setAcceptDrops(False)
        self.input.viewport().setAcceptDrops(False)
        self.input.textChanged.connect(self.draft_changed)
        compose.addWidget(self.input)
        toolbar = QHBoxLayout()
        # 权限档与模型选择都用普通聊天输入栏的同款组件：同字体、同扁平画法、
        # 「完全访问」同强调色——任务详情和会话页看上去必须是同一根输入栏。
        from codepulse.desktop.chat.desktop_permissions import PERMISSION_CHOICES, PERMISSION_SHORT_TITLES
        self.permission = GlassSelector("工具权限")
        self.permission.setProperty("composerFlat", True)
        self.permission.setProperty("hideArrow", True)
        self.permission.setFont(text_font(15))
        for title, mode, description, icon in PERMISSION_CHOICES:
            self.permission.addItem(title, mode, description, icon, PERMISSION_SHORT_TITLES[mode])
        self.permission.currentIndexChanged.connect(self._permission_picked)
        toolbar.addWidget(self.permission)
        toolbar.addStretch(1)
        self.model = ModelReasoningSelector()
        self.model.setProperty("composerFlat", True)
        self.model.setFont(text_font(15))
        self.model.currentIndexChanged.connect(self.model_changed)
        toolbar.addWidget(self.model)
        self.send_button = chat_button('↑', send, 'send', 34)
        self.send_button.setFixedHeight(34)
        self.send_button.setAccessibleName('保存补充要求')
        toolbar.addWidget(self.send_button)
        compose.addLayout(toolbar)
        bottom.addWidget(composer, 100)
        bottom.addStretch(1)
        root.addLayout(bottom)
        self.apply_appearance(getattr(host, '_appearance_preferences', None)
                              or getattr(host, 'preferences', None) or Preferences())
        self.sync_ready()

    def _dismiss_actions(self):
        if popup_open(self._action_popup):
            self._action_popup.close()

    def _show_actions(self):
        if popup_open(self._action_popup):
            self._dismiss_actions()
            return
        entries = [({'title': action.text(), 'callback': action.trigger,
                     'enabled': action.isEnabled(),
                     'danger': bool(action.property('dangerAction'))}
                    if action is not None else (None, None))
                   for action in self._menu_actions]
        menu = GlassSessionPopup(self, entries, width=210)
        menu.trigger = self.more
        self._action_popup = menu
        for action, row in zip((action for action in self._menu_actions if action is not None), menu.rows):
            action.enabledChanged.connect(row.setEnabled)
        corner = self.more.mapToGlobal(QPoint(self.more.width(), self.more.height()))
        bounds = self.more.screen().availableGeometry()
        # 卡面右缘对齐按钮右缘、卡面顶缘离按钮底 5px：坐标按窗口矩形算，先
        # 补偿弹窗自带的 POPUP_MARGIN 透明投影环。
        menu.move(max(bounds.left(), min(corner.x()-menu.width()+POPUP_MARGIN, bounds.right()-menu.width()+1)),
                  max(bounds.top(), min(corner.y()+5-POPUP_MARGIN, bounds.bottom()-menu.height()+1)))
        menu.show()

    def hideEvent(self, event):
        self._dismiss_actions()
        super().hideEvent(event)

    def apply_appearance(self, preferences, fields=None, *, live=False, smooth=False):
        from codepulse.desktop.theme import desktop_typography as typography
        self.transcript.apply_appearance(preferences, fields, live=live, smooth=smooth)
        if fields is None or fields & {'theme', 'chat_font_size', 'chat_font_family'}:
            size, family = preferences.chat_font_size, preferences.chat_font_family
            self.input.setProperty("codepulseAbsoluteTypography", True)
            self.input.setFont(text_font(size, family=family, scaled=False))
            theme.style_widget(self.input,
                'QPlainTextEdit { background:transparent; color:@ink; border:0; padding:0;'
                ' selection-background-color:@text_selection; selection-color:@ink;'
                f' font-family:{typography.font_css(family)}; font-size:{size}px;'
                f' font-weight:{typography.font_weight(family)}; }}')
            palette = self.input.palette()
            palette.setColor(QPalette.ColorRole.PlaceholderText, theme.token_color('faint'))
            self.input.setPalette(palette)
            self.input.sync_height()

    def draft_changed(self):
        if self.task_id:
            self.drafts[self.task_id] = self.input.toPlainText()
        self.sync_ready()

    def model_changed(self):
        if self.task_id:
            self.model_choices[self.task_id] = tuple(self.model.currentData() or ())

    def _permission_picked(self, _index):
        mode = self.permission.currentData()
        if self.task_id and mode:
            self.permission_requested.emit(mode)

    def sync_ready(self):
        self.send_button.setEnabled(bool(self.task_id and self.input.toPlainText().strip()) and not self.busy)
        self.open_button.setEnabled(bool(self.task_id) and not self.busy)
        self.permission.setEnabled(bool(self.task_id) and not self.busy)

    def display(self, task, runs, providers, states, run_states):
        task_id, spec = task['id'], task['spec']
        changed = task_id != self.task_id
        self.task_id = task_id
        if changed:
            self.input.setPlainText(self.drafts.get(task_id, ''))
            self.scroll.verticalScrollBar().setValue(0)
        policy = spec.get('execution', spec.get('_execution', {}))
        from codepulse.model_scope import execution_source
        source = execution_source(self.host)
        signature = repr((policy, source, [(provider.name, provider.model, model_display_name(provider))
                                           for provider in providers]))
        if changed or signature != getattr(self, 'policy_signature', None):
            self.policy_signature = signature
            self.model.blockSignals(True)
            self.model.clear()
            for provider in providers:
                self.model.add_provider(provider, data=(provider.name, provider.model,
                                                       source['model_scope'], source['model_config_path']))
            preferred = self.model_choices.get(task_id, (policy.get('provider_name'), policy.get('provider_model'),
                                                         policy.get('model_scope', ''), policy.get('model_config_path', '')))
            index = next((index for index in range(self.model.count())
                          if tuple(self.model.itemData(index)) == tuple(preferred)), -1)
            if index < 0 and all(preferred[:2]):
                short, title = model_selector_labels('', preferred[1])
                self.model.addItem(title + '（未连接）', preferred, description=preferred[1],
                                   short=short + '（未连接）')
                index = self.model.count() - 1
            self.model.setCurrentIndex(index)
            self.model.blockSignals(False)
        self.model.setVisible(spec['kind'] == 'agent' and bool(providers))
        mode = policy.get('permission_mode', 'default')
        index = next((index for index in range(self.permission.count())
                      if self.permission.itemData(index) == mode), 0)
        self.permission.blockSignals(True)
        self.permission.setCurrentIndex(index)
        self.permission.blockSignals(False)
        self.permission.setVisible(spec['kind'] == 'agent')
        self.title.setText(spec['name'])
        self.title.setToolTip(spec['name'])
        key = repr((task_id, spec, task['state'], task.get('next_run_time'),
                    task.get('created'), task.get('updated'), runs))
        if key != self.rendered:
            self.rendered = key
            self.card_title.setText(spec['name'])
            timing = next_time(task)
            self.next_run.setText(recurrence(spec) + ' · ' + timing)
            state = states.get(task['state'], task['state'])
            prefix = '已设置' if task['state'] == 'active' else state
            confirmation = (f'{prefix}：{recurrence(spec)}，按你的要求执行任务。\n'
                            + ('下次执行：' + timing if task.get('next_run_time') else timing))
            lines = []
            for run in reversed(runs):
                lines.extend([run_states.get(run['status'], run['status']) + ' · ' + run.get('started', ''),
                              run.get('result', '') or '执行中，结果完成后保存在此处。', ''])
            # 无人值守没人看过程区：执行记录里存下的成品路径在这里摆成卡片，标注带上
            # 执行时间——多次执行产出的同名文件才分得清是哪一次的。卡片取最新的在前，
            # 面板只展示四张，翻旧任务时最先看到的应该是最近一次的成果。
            entries = []
            for run in runs:
                when = (run.get('started') or '')[:16].replace('T', ' ')
                for item in run.get('artifacts') or []:
                    note = ' · '.join(part for part in (when, item.get('note') or '') if part)
                    entries.append((item['path'], note))
            with self.transcript.restore_batch(preserve_scroll=not changed):
                self.user_message.reset_body()
                self.user_message.append(spec['prompt'])
                self.confirmation_message.reset_body()
                self.confirmation_message.append(confirmation)
                self.confirmation_message.add_activity().finish()
                self.results_message.reset_body()
                self.results_message.append('\n'.join(lines))
                self.results_message.set_artifacts(entries)
                for message, field in ((self.user_message, 'created'),
                                       (self.confirmation_message, 'updated')):
                    value = task.get(field)
                    message.set_timestamp(datetime.fromisoformat(value).timestamp() if value else None)
                if not runs:
                    self.transcript.rows.removeWidget(self.results_message)
                    self.results_message.hide()
                elif self.transcript.rows.indexOf(self.results_message) < 0:
                    self.transcript.rows.addWidget(self.results_message)
            self.results_message.setVisible(bool(runs))
        self.sync_ready()
