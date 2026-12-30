"""Conversation presentation for a persisted scheduled task."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from PySide6.QtCore import QPoint, QTimer, Signal
from PySide6.QtGui import QAction, QPalette
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QSizePolicy,
    QVBoxLayout, QWidget,
)

from codepulse.artifacts import artifact_snapshot, resolve_artifact_source
from codepulse.desktop.automation.desktop_automation_ui import (
    TASK_CARD_ACTION_QSS, TaskIcon, button, format_next_time, format_recurrence, status_pill_qss,
)
from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector
from codepulse.desktop.desktop_glass_build import COMPOSER_WIDTH
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import set_ui_height, set_ui_size, text_font, ui_px
from codepulse.desktop.theme.desktop_ui import ui_font
from codepulse.glass import LiquidPanel, PromptEdit, button as chat_button, label
from codepulse.glass.controls import SEND_ROUND_BUTTON, GlassSelector, GlassSessionPopup
from codepulse.preferences import Preferences
from codepulse.provider_catalog import model_display_name, model_selector_labels


next_time = format_next_time
recurrence = format_recurrence


def format_run_time(value: str, timezone: str | None = None) -> str:
    """Format an ISO run timestamp cleanly for display inside task conversation results."""
    if not value:
        return ''
    try:
        stamp = datetime.fromisoformat(value)
        if timezone:
            stamp = stamp.astimezone(ZoneInfo(timezone))
        return stamp.strftime('%Y-%m-%d %H:%M')
    except (ValueError, KeyError):
        return value[:16].replace('T', ' ')


class TaskConversation(QWidget):
    permission_requested = Signal(str)

    def __init__(self, edit, mutate, send, host, back=None):
        super().__init__()
        self.task_id = None
        self.task_state = None
        self.drafts = {}
        self.model_choices = {}
        self.host = host
        self.rendered = None
        self.busy = False
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header_bar = QWidget(objectName='taskDetailHeader')
        header = QHBoxLayout(header_bar)
        header.setContentsMargins(ui_px(20), ui_px(12), ui_px(20), ui_px(12))
        header.setSpacing(ui_px(10))

        self.back_button = button('‹ 全部任务', back or (lambda: None), 'taskBackLink')
        self.back_button.setFont(ui_font(13, 500))
        set_ui_height(self.back_button, 30)
        self.back_button.setAccessibleName('返回任务列表')
        header.addWidget(self.back_button)

        sep = QFrame(objectName='taskCardDivider')
        sep.setFixedSize(1, ui_px(16))
        header.addWidget(sep)

        self.title = label('', font_size=15)
        self.title.setMinimumWidth(0)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self.title, 1)

        self.state_pill = QLabel('', objectName='hubStatusPill')
        self.state_pill.setFont(ui_font(12, 500))
        header.addWidget(self.state_pill)

        self.toggle_button = button('暂停', lambda: mutate('resume' if self.task_state == 'paused' else 'pause'), 'taskCardAction')
        self.toggle_button.setFont(ui_font(12, 500))
        header.addWidget(self.toggle_button)

        self.run_now_button = button('立即执行', lambda: mutate('run_now'), 'taskCardAction')
        self.run_now_button.setFont(ui_font(12, 500))
        header.addWidget(self.run_now_button)

        self.edit_button = button('编辑', edit, 'taskCardAction')
        self.edit_button.setFont(ui_font(12, 500))
        header.addWidget(self.edit_button)

        self._action_popup = None
        self.action_controls = {}
        settings_action = QAction('任务设置', self)
        settings_action.triggered.connect(edit)
        self._menu_actions = [settings_action, None]
        for title, action in [('暂停', 'pause'), ('恢复', 'resume'), ('续做上次任务', 'continue_run'),
                              ('立即执行', 'run_now'), ('删除', 'delete')]:
            control = QAction(title, self)
            control.triggered.connect(lambda _checked=False, key=action: mutate(key))
            control.setProperty('dangerAction', action == 'delete')
            self.action_controls[action] = control
            self._menu_actions.append(control)

        self.more = button('⋯', self._show_actions, 'taskCardIconBtn')
        set_ui_size(self.more, 28)
        self.more.setAccessibleName('任务操作')
        self.more.popup_toggle = PopupToggle.attach(
            self.more, lambda: popup_open(self._action_popup), self._dismiss_actions)
        header.addWidget(self.more)
        root.addWidget(header_bar)

        lane = QWidget()
        outer = QHBoxLayout(lane)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.addStretch(1)
        self.transcript = self.scroll = ChatTranscript()
        self.transcript.project = host.project
        self.transcript.setMaximumWidth(COMPOSER_WIDTH)
        self.transcript.setMinimumWidth(0)
        self.transcript.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.transcript.apply_appearance(getattr(host, 'preferences', None) or Preferences())
        self.transcript.editRequested.connect(lambda _message: edit())
        self.user_message = self.transcript.start_message('user', historical=True, history_index=0,
                                                          with_recall=False)
        self.confirmation_message = self.transcript.start_message('assistant', historical=True, literal=True)
        self.prompt = self.user_message.body
        self.confirmation = self.confirmation_message.body

        card = QFrame(objectName='taskSettingRow')
        row = QHBoxLayout(card)
        row.setContentsMargins(16, 14, 16, 14)
        row.setSpacing(14)
        row.addWidget(TaskIcon('task_pulse', 22, 'ink_soft'))
        text = QVBoxLayout()
        self.card_title = label('', font_size=14)
        self.card_title.setWordWrap(True)
        self.next_run = label('', 'taskMuted', font_size=13)
        self.next_run.setWordWrap(True)
        text.addWidget(self.card_title)
        text.addWidget(self.next_run)
        row.addLayout(text, 1)
        self.open_button = button('修改配置', edit, 'taskCardAction')
        self.open_button.setFont(ui_font(12, 500))
        self._style_open_button()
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
        composer = self.composer = LiquidPanel(radius=22, strength=.8)
        composer.setObjectName('composer')
        composer.setMaximumWidth(COMPOSER_WIDTH)
        composer.setMinimumWidth(0)
        composer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        compose = QVBoxLayout(composer)
        compose.setContentsMargins(16, 11, 14, 9)
        compose.setSpacing(7)
        # 与主输入卡保持一致：顶部对齐，使首行距上边线与工具栏距下边线等距。
        self.input = PromptEdit(center_content=False)
        self.input.setObjectName('promptInput')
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
        from codepulse.desktop.chat.desktop_permissions import PERMISSION_CHOICES, PERMISSION_SHORT_TITLES
        self.permission = GlassSelector("工具权限")
        self.permission.setProperty("composerFlat", True)
        self.permission.setProperty("hideArrow", True)
        self.permission.setFont(typography.control_font(12.5))
        perm_policy = self.permission.sizePolicy()
        perm_policy.setRetainSizeWhenHidden(True)
        self.permission.setSizePolicy(perm_policy)
        for title, mode, description, icon in PERMISSION_CHOICES:
            self.permission.addItem(title, mode, description, icon, PERMISSION_SHORT_TITLES[mode])
        self.permission.currentIndexChanged.connect(self._permission_picked)
        toolbar.addWidget(self.permission)
        toolbar.addStretch(1)

        self.model = ModelReasoningSelector()
        self.model.setProperty("composerFlat", True)
        self.model.setFont(typography.control_font(12.5))
        self.model.currentIndexChanged.connect(self.model_changed)
        toolbar.addWidget(self.model)

        # 与主输入卡同一套圆钮：盒子按「胶囊设计高 + 3」登记，圆面和模型胶囊同高。
        self.send_button = chat_button('↑', send, 'send', SEND_ROUND_BUTTON)
        set_ui_size(self.send_button, SEND_ROUND_BUTTON)
        self.send_button.setAccessibleName('保存补充要求')
        toolbar.addWidget(self.send_button)
        compose.addLayout(toolbar)
        bottom.addWidget(composer, 100)
        bottom.addStretch(1)
        root.addLayout(bottom)

        self._state_pill_tone = ('hover', 'ink_soft')
        self.apply_appearance(getattr(host, '_appearance_preferences', None)
                              or getattr(host, 'preferences', None) or Preferences())
        self.sync_ready()

    def _style_open_button(self):
        theme.style_widget(self.card_title, 'color:@ink; background:transparent; border:0;')
        theme.style_widget(self.next_run, 'color:@muted; background:transparent; border:0;')
        theme.style_widget(self.open_button, TASK_CARD_ACTION_QSS)

    def refresh_theme(self):
        self._style_open_button()
        tone = getattr(self, '_state_pill_tone', ('hover', 'ink_soft'))
        theme.style_widget(self.state_pill, status_pill_qss(tone[0], tone[1]))
        prefs = (getattr(self.host, '_appearance_preferences', None)
                 or getattr(self.host, 'preferences', None) or Preferences())
        self.apply_appearance(prefs, None, live=False)
        for message in self.transcript.messages:
            message._appearance_signature = None
            message._row_style_signature = None
        self.transcript._apply_messages_held(self.transcript.messages, prefs, None)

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
        menu = GlassSessionPopup(self, entries, width=None, compact=True)
        menu.trigger = self.more
        self._action_popup = menu
        for action, row in zip((action for action in self._menu_actions if action is not None), menu.rows):
            action.enabledChanged.connect(row.setEnabled)
        corner = self.more.mapToGlobal(QPoint(self.more.width(), self.more.height()))
        screen = self.more.screen()
        if screen is not None:
            bounds = screen.availableGeometry()
            menu.move(max(bounds.left(), min(corner.x() - menu.width() + POPUP_MARGIN, bounds.right() - menu.width() + 1)),
                      max(bounds.top(), min(corner.y() + 5 - POPUP_MARGIN, bounds.bottom() - menu.height() + 1)))
        else:
            menu.move(corner.x() - menu.width() + POPUP_MARGIN, corner.y() + 5 - POPUP_MARGIN)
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
            theme.style_widget(
                self.input,
                'QPlainTextEdit { background:transparent; color:@ink; border:0; padding:0;'
                ' selection-background-color:@text_selection; selection-color:@text_selection_ink;'
                f' font-family:{typography.font_css(family)}; font-size:{size}px;'
                f' font-weight:{typography.font_weight(family)}; }}',
            )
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
        ready = bool(self.task_id) and not self.busy
        self.send_button.setEnabled(bool(self.task_id and self.input.toPlainText().strip()) and not self.busy)
        self.open_button.setEnabled(ready)
        self.edit_button.setEnabled(ready)
        self.run_now_button.setEnabled(ready)
        self.toggle_button.setEnabled(ready and self.task_state in {'active', 'paused'})
        self.permission.setEnabled(ready)

    def display(self, task, runs, providers, states, run_states):
        task_id, spec = task['id'], task['spec']
        changed = task_id != self.task_id
        self.task_id = task_id
        self.task_state = task['state']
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

        state_text = states.get(task['state'], task['state'])
        self.state_pill.setText(state_text)
        tone = {'active': ('positive_soft', 'positive'), 'paused': ('hover', 'muted'),
                'missed': ('danger_soft', 'danger'), 'expired': ('warning_soft', 'warning'),
                'completed': ('positive_soft', 'positive')}.get(task['state'], ('hover', 'ink_soft'))
        self._state_pill_tone = tone
        theme.style_widget(self.state_pill, status_pill_qss(tone[0], tone[1]))
        self.toggle_button.setText('恢复' if task['state'] == 'paused' else '暂停')

        key = repr((task_id, spec, task['state'], task.get('next_run_time'),
                    task.get('created'), task.get('updated'), runs))
        if key != self.rendered:
            self.rendered = key
            self.card_title.setText(spec['name'])
            timing = next_time(task)
            self.next_run.setText(recurrence(spec) + ' · ' + timing)
            prefix = '已设置' if task['state'] == 'active' else state_text
            confirmation = (f'{prefix}：{recurrence(spec)}，按你的要求执行任务。\n'
                            + ('下次执行：' + timing if task.get('next_run_time') else timing))
            lines = []
            for run in reversed(runs):
                started = format_run_time(run.get('started', ''), spec.get('timezone'))
                header_line = ' · '.join(part for part in (run_states.get(run['status'], run['status']), started) if part)
                lines.extend([header_line, run.get('result', '') or '执行中，结果完成后保存在此处。', ''])
            entries = []
            for run in runs:
                when = (run.get('started') or '')[:16].replace('T', ' ')
                for item in run.get('artifacts') or []:
                    note = ' · '.join(part for part in (when, item.get('note') or '') if part)
                    snap = artifact_snapshot(item)
                    effective, _ = resolve_artifact_source(Path(item['path']), snap,
                                                          workspace_root=Path(task['project']) if task.get('project') else None)
                    entries.append((effective, note, snap, item.get('summary') or '', item.get('digest') or ''))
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
                    ts = None
                    if value:
                        try:
                            ts = datetime.fromisoformat(str(value)).timestamp()
                        except (ValueError, OSError, OverflowError, TypeError):
                            ts = None
                    message.set_timestamp(ts)
                if not runs:
                    self.transcript.rows.removeWidget(self.results_message)
                    self.results_message.hide()
                elif self.transcript.rows.indexOf(self.results_message) < 0:
                    self.transcript.rows.addWidget(self.results_message)
            self.results_message.setVisible(bool(runs))
        if changed:
            self.scroll.verticalScrollBar().setValue(0)
            QTimer.singleShot(0, self, lambda: self.scroll.verticalScrollBar().setValue(0))
        self.sync_ready()
