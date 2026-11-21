"""Responsive task management shared with the native automation tools."""
from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import QSize, Qt, QThreadPool, QTimer, Slot
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QHBoxLayout, QListWidget, QListWidgetItem,
    QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from codepulse.automation.client import call, ensure_service
from codepulse.automation.paths import automation_home
from codepulse.desktop.theme.desktop_typography import control_font
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.desktop.automation.desktop_automation_ui import TaskForm, TaskGallery, TaskListDelegate, WEEKEND_PROMPT, button, scroll_page, style_workspace
from codepulse.desktop.automation.desktop_automation_chat import TaskConversation, next_time
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scaling import mark_deferred_typography, sync_deferred_typography_on_show
from codepulse.glass import label
from codepulse.glass.surface import window_corner_radius, window_surface_path


STATES = {'active': '已启用', 'paused': '已暂停', 'completed': '已完成', 'missed': '已错过', 'expired': '已到期'}
RUN_STATES = {'running': '执行中', 'completed': '已完成', 'partial': '部分完成', 'failed': '失败', 'needs_attention': '需要处理',
              'missed': '已错过', 'interrupted': '已中断', 'skipped': '已跳过', 'timeout': '超时'}


class AutomationPage(QWidget):
    def paintEvent(self, event):
        if theme.animation_enabled():
            # The main panel already paints the correctly aligned wallpaper.
            # A second opaque page fill would hide it beneath every task view.
            return
        # 定时任务页铺满阅读区，底边就是窗口底边：底色沿窗口外形填充，
        # 否则下方两个圆角会被这层直角底色盖住。
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            painter.fillPath(window_surface_path(self), theme.token_color("topbar"))

    def __init__(self, window):
        super().__init__(window)
        self.host = window
        self.project = window.project
        self.setObjectName('automationPage')
        self.setFont(control_font(14))
        self.jobs = {}
        self.data = {}
        self.details = {}
        self.detail_runs = {}
        self.ticket = 0
        self.creating = False
        self.editing_id = None
        self.followup_pending = None
        self.pending_selection = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.sidebar = QWidget(objectName='taskSidebar')
        self.sidebar.setFixedWidth(230)
        side = QVBoxLayout(self.sidebar)
        side.setContentsMargins(14, 18, 14, 16)
        side.setSpacing(12)
        self.new_button = button('＋  新建任务', self.new_task, 'taskFlat')
        side.addWidget(self.new_button)
        self.tasks_heading = label('暂无安排的任务', 'taskMuted', font_size=13)
        self.tasks_heading.setWordWrap(True)
        side.addWidget(self.tasks_heading)
        self.task_list = QListWidget()
        self.task_list.viewport().setAutoFillBackground(False)
        self.task_list.setItemDelegate(TaskListDelegate(self.task_list))
        self.task_list.setWordWrap(True)
        self.task_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.task_list.currentItemChanged.connect(self.select_task)
        side.addWidget(self.task_list, 1)
        layout.addWidget(self.sidebar)
        content_column = QVBoxLayout()
        content_column.setContentsMargins(0, 0, 0, 0)
        content_column.setSpacing(0)
        self.status = label('', 'taskError', font_size=13)
        self.status.setWordWrap(True)
        self.status.setContentsMargins(24, 12, 24, 8)
        self.status.hide()
        content_column.addWidget(self.status)
        self.content = QStackedWidget(objectName='taskContent')
        self.content.setMinimumWidth(0)
        content_column.addWidget(self.content, 1)
        layout.addLayout(content_column, 1)
        self.gallery_scroll, _body = scroll_page()
        self.gallery = TaskGallery(self.choose_template)
        self.gallery_scroll.setWidget(self.gallery)
        self.content.addWidget(self.gallery_scroll)
        self.detail = TaskConversation(self.edit_task, self.mutate, self.save_followup, self.host)
        self.detail.permission_requested.connect(self.change_permission)
        self.detail_title = self.detail.title
        self.next_run = self.detail.next_run
        self.results = self.detail.results
        self.action_controls = self.detail.action_controls
        self.controls = list(self.action_controls.values())
        self.content.addWidget(self.detail)
        self.form_scroll, form_body = scroll_page()
        self.form_scroll.setObjectName('taskFormScroll')
        # Keep the centered form's width and responsive breakpoint stable when
        # expanding advanced settings makes the page tall enough to scroll.
        self.form_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        form_layout = QHBoxLayout(form_body)
        form_layout.setContentsMargins(0, 0, 0, 0)
        self.form = TaskForm(self.create_task, self.cancel_create)
        form_layout.addStretch(1)
        form_layout.addWidget(self.form, 100)
        form_layout.addStretch(1)
        self.content.addWidget(self.form_scroll)
        style_workspace(self)
        mark_deferred_typography(self)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)

    def _refresh_theme_palette(self):
        style_workspace(self)

    def showEvent(self, event):
        super().showEvent(event)
        sync_deferred_typography_on_show(self)
        self.timer.start(5000)
        self.refresh()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def show_error(self, message):
        self.status.setText(message)
        self.status.show()

    def selected_id(self):
        item = self.task_list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def render_list(self, *_):
        selected = self.pending_selection or self.selected_id()
        self.pending_selection = None
        self.task_list.blockSignals(True)
        self.task_list.clear()
        for task in self.data.get('tasks', []):
            spec = task['spec']
            item = QListWidgetItem(spec['name'] + '\n' + next_time(task))
            item.setData(Qt.ItemDataRole.UserRole, task['id'])
            item.setToolTip(spec['name'] + '\n下次执行：' + (task['next_run_time'] or '—'))
            item.setSizeHint(QSize(180, 78))
            self.task_list.addItem(item)
            row = QWidget(objectName='taskListRow')
            row.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            row_layout = QVBoxLayout(row)
            row_layout.setContentsMargins(10, 10, 10, 10)
            row_layout.setSpacing(4)
            title = label(spec['name'], font_size=14)
            title.setMinimumWidth(0)
            title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            title.setTextFormat(Qt.TextFormat.PlainText)
            timing = label(next_time(task), 'taskMuted', font_size=12)
            timing.setWordWrap(True)
            row_layout.addWidget(title)
            row_layout.addWidget(timing)
            self.task_list.setItemWidget(item, row)
            if task['id'] == selected:
                self.task_list.setCurrentItem(item)
        if not self.creating and not self.task_list.currentItem() and self.task_list.count():
            self.task_list.setCurrentRow(0)
        self.task_list.blockSignals(False)
        self.tasks_heading.setText('已安排' if self.task_list.count() else '暂无安排的任务')
        self.show_result()

    def select_task(self, current, _previous):
        if current:
            self.creating = False
        self.show_result()

    def new_task(self, template=None):
        # clicked(bool) is not a template index.
        if isinstance(template, bool):
            template = None
        self.creating = True
        self.editing_id = None
        self.task_list.blockSignals(True)
        self.task_list.setCurrentRow(-1)
        self.task_list.blockSignals(False)
        self.form.reset(template)
        self.form.configure(self.host)
        self.content.setCurrentWidget(self.form_scroll)
        self.form.name.setFocus()

    def choose_template(self, index):
        if self.jobs:
            return
        if index != 0:
            self.new_task(index)
            return
        # This template is complete and can be scheduled without extra input.
        # Never synthesize a task/confirmation before the service commits it.
        self.form.reset(0)
        self.form.configure(self.host)
        self.form.name.setText('周末好文推荐')
        self.form.prompt.setPlainText(WEEKEND_PROMPT)
        self.form.cron.setText('0 8 * * 5')
        self.editing_id = None
        self.create_task()

    def edit_task(self):
        task = self.details.get(self.selected_id())
        if not task or self.jobs:
            return
        self.creating = True
        self.editing_id = task['id']
        self.editing_spec = deepcopy(task['spec'])
        self.form.load_task(task, self.host)
        self.content.setCurrentWidget(self.form_scroll)
        self.form_scroll.verticalScrollBar().setValue(0)

    def save_followup(self):
        task = self.details.get(self.selected_id())
        addition = self.detail.input.toPlainText().strip()
        if not task or not addition or self.jobs:
            return
        spec = task['spec']
        prompt = spec['prompt'] + '\n\n补充要求：\n' + addition
        if len(prompt) > 16000:
            self.show_error('任务内容不能超过 16000 个字符，请在任务设置中精简后再保存。')
            return
        arguments = {'action': 'update', 'task_id': task['id'], 'prompt': prompt}
        policy = dict(spec.get('execution', {}))
        if spec['kind'] == 'agent' and (choice := self.detail.model.currentData()):
            choice = tuple(choice)
            previous = (policy.get('provider_name'), policy.get('provider_model'),
                        policy.get('model_scope', ''), policy.get('model_config_path', ''))
            policy.update(provider_name=choice[0], provider_model=choice[1])
            if len(choice) == 4 and choice[2]:
                policy.update(model_scope=choice[2], model_config_path=choice[3])
            # A model change must not carry unsupported reasoning parameters.
            if choice != previous:
                policy.pop('reasoning_level', None)
            arguments['_execution'] = policy
        self.followup_pending = (task['id'], self.detail.input.toPlainText())
        self.submit('followup', lambda: call('schedule', self.project, arguments))

    def cancel_create(self):
        self.creating = False
        self.editing_id = None
        self.render_list()

    def create_task(self):
        if self.jobs:
            self.form.error.setText('后台正在处理请求，请稍后再试。')
            return
        try:
            arguments = self.form.arguments()
        except (ValueError, TypeError) as exc:
            self.form.error.setText(str(exc))
            return
        if arguments['kind'] == 'agent':
            arguments['_execution'] = self.form.execution_policy(self.host)
        if self.editing_id:
            original = self.editing_spec
            arguments.update(action='update', task_id=self.editing_id, timezone=original['timezone'])
            if not self.form.end_at.isVisible():
                arguments['end_at'] = None
            if arguments['kind'] == 'agent':
                policy = arguments['_execution']
                saved_policy = original.get('execution', {})
                policy['allowed_tools'] = saved_policy.get('allowed_tools', [])
                if self.form.model.currentData() is None:
                    for key in ('model_scope', 'model_config_path'):
                        policy.pop(key, None)
                    policy.update({key: value for key, value in saved_policy.items()
                                   if key in {'provider_name', 'provider_model', 'reasoning_level',
                                              'model_scope', 'model_config_path'}})
            # Retain the existing interval anchor and exact seconds when only
            # editing the task text/model; the form displays whole minutes.
            if (arguments['trigger'] == original.get('trigger') == 'interval'
                    and arguments['seconds'] == original['seconds'] // 60 * 60):
                arguments.pop('trigger')
                arguments.pop('seconds')
        self.form.error.clear()
        self.submit('edit' if self.editing_id else 'create', lambda: call('schedule', self.project, arguments))

    def sync_controls(self):
        task = next((task for task in self.data.get('tasks', []) if task['id'] == self.selected_id()), None)
        for action, control in self.action_controls.items():
            allowed = bool(task) and not self.jobs
            if task and action in {'pause', 'resume'}:
                allowed = allowed and task['state'] == ('active' if action == 'pause' else 'paused')
            if task and action == 'continue_run':
                runs = self.detail_runs.get(task['id'],
                                            [run for run in self.data.get('runs', []) if run['task_id'] == task['id']])
                allowed = allowed and bool(runs) and runs[0]['status'] in {'interrupted', 'timeout', 'partial', 'needs_attention', 'failed'}
            control.setEnabled(allowed)
        self.form.set_busy(bool(self.jobs))
        self.detail.busy = bool(self.jobs) or self.selected_id() not in self.details
        self.detail.sync_ready()
        self.new_button.setEnabled(not self.jobs)
        for card in self.gallery.cards:
            card.setEnabled(not self.jobs)

    def change_permission(self, mode):
        """任务聊天里的权限下拉：直接切档并持久化，语义与会话输入栏一致。"""
        task = self.details.get(self.selected_id())
        if not task or self.jobs or task['spec'].get('kind') != 'agent':
            return
        policy = dict(task['spec'].get('execution', {}))
        if policy.get('permission_mode', 'default') == mode:
            return
        policy['permission_mode'] = mode
        arguments = {'action': 'update', 'task_id': task['id'], '_execution': policy}
        self.submit('permission', lambda: call('schedule', self.project, arguments))

    def submit(self, kind, function):
        if self.jobs:
            return
        self.ticket += 1
        job = WorkspaceJob(kind, self.ticket, lambda _: function())
        job.signals.completed.connect(self.completed)
        self.jobs[self.ticket] = job
        self.sync_controls()
        QThreadPool.globalInstance().start(job)

    def refresh(self):
        if not self.jobs:
            self.submit('list', lambda: call('schedule_list', self.project))

    def mutate(self, action):
        task_id = self.selected_id()
        if task_id:
            if action == 'delete':
                # 删除任务连同其执行历史一起清掉，且不可逆——「⋯」菜单里的红字
                # 只是提示不是拦截，这里补上与删会话同一道确认门。
                item = self.task_list.currentItem()
                name = (item.text().split('\n')[0] if item else '') or task_id
                if not self.host._confirm("删除定时任务", f"删除任务「{name}」？此操作不可撤销。", "删除"):
                    return
            self.submit('mutate', lambda: call('schedule', self.project, {'action': action, 'task_id': task_id}))
        else:
            self.show_error('请先选择任务')

    @Slot(object)
    def completed(self, response):
        kind, ticket, data, error = response
        self.jobs.pop(ticket, None)
        self.sync_controls()
        if error:
            self.show_error(error)
            if kind in {'create', 'edit'}:
                self.form.error.setText(error)
            if kind == 'followup':
                self.followup_pending = None
            return
        self.status.clear()
        self.status.hide()
        if kind in {'mutate', 'create', 'edit', 'followup'}:
            if kind in {'create', 'edit'}:
                self.creating = False
                self.editing_id = None
                task = deepcopy(data['task'])
                self.detail.model_choices.pop(task['id'], None)
                task.setdefault('next_run_time', data.get('next_run_time'))
                self.pending_selection = task['id']
                self.data.setdefault('tasks', [])
                self.data['tasks'] = [item for item in self.data['tasks'] if item['id'] != task['id']]
                self.data['tasks'].insert(0, task)
                self.details[task['id']] = task
                self.detail_runs.setdefault(task['id'], [])
                self.render_list()
            if kind == 'followup' and self.followup_pending:
                task_id, text = self.followup_pending
                self.detail.model_choices.pop(task_id, None)
                if self.detail.drafts.get(task_id) == text:
                    self.detail.drafts.pop(task_id, None)
                    if self.detail.task_id == task_id:
                        self.detail.input.clear()
                self.followup_pending = None
            self.refresh()
        elif kind == 'detail':
            if data['tasks']:
                task = data['tasks'][0]
                self.details[task['id']] = task
                self.detail_runs[task['id']] = data['runs']
            self.show_result()
        else:
            self.data = data
            self.details.clear()
            self.detail_runs.clear()
            self.render_list()

    def show_result(self):
        self.sync_controls()
        if self.creating:
            return
        task_id = self.selected_id()
        task = next((task for task in self.data.get('tasks', []) if task['id'] == task_id), None)
        runs = [run for run in self.data.get('runs', []) if task_id is None or run['task_id'] == task_id]
        if task_id and task:
            if task_id in self.details:
                task, runs = self.details[task_id], self.detail_runs[task_id]
            elif not self.jobs:
                self.submit('detail', lambda: call('schedule_list', self.project, {'task_id': task_id}))
        if task:
            self.content.setCurrentWidget(self.detail)
            self.detail.display(task, runs, list(getattr(self.host, 'providers', [])), STATES, RUN_STATES)
        else:
            self.content.setCurrentWidget(self.gallery_scroll)
        self.sync_controls()


def open_automation(window):
    from codepulse.desktop.settings.desktop_plugins import close_plugins
    close_plugins(window)
    window._plugin_return = False
    window._close_settings_page()
    page = getattr(window, '_automation_page', None)
    if page is None or page.project != window.project:
        if page is not None:
            window.main_stack.removeWidget(page)
            page.deleteLater()
        page = AutomationPage(window)
        window._automation_page = page
        window.main_stack.addWidget(page)
    window._automation_active = True
    window.schedules_button.setChecked(True)
    window.main_stack.setCurrentWidget(page)
    window.file_workspace.sync_visibility()
    window.reference_chrome.sync()


def close_automation(window):
    if not getattr(window, '_automation_active', False):
        return
    window._automation_active = False
    window.schedules_button.setChecked(False)
    window.main_stack.setCurrentWidget(window.chat_panel)
    window.file_workspace.sync_visibility()
    window.reference_chrome.sync()


def resume_service_if_configured(window):
    if not (automation_home() / 'tasks.sqlite3').exists():
        return
    job = WorkspaceJob('automation-start', 0, lambda _: ensure_service())
    window._automation_start_job = job
    QThreadPool.globalInstance().start(job)
