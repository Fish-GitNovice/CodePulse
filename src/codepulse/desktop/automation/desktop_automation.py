"""Single-canvas task automation hub shared with the native automation tools."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sqlite3

from PySide6.QtCore import QThreadPool, QTimer, Qt, Slot
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QHBoxLayout, QStackedWidget, QVBoxLayout, QWidget

from codepulse.automation.client import call, ensure_service
from codepulse.automation.outcomes import RESUMABLE, RUN_STATES
from codepulse.automation.paths import automation_home
from codepulse.automation.store import Store, run_artifacts, task_preview
from codepulse.desktop.automation.desktop_automation_chat import TaskConversation
from codepulse.desktop.automation.desktop_automation_ui import (
    TaskForm, TaskHub, scroll_page, style_workspace, suspend_updates,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scaling import hold_typography, mark_deferred_typography, sync_deferred_typography_on_show
from codepulse.desktop.theme.desktop_typography import control_font
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.glass import label
from codepulse.glass.surface import window_corner_radius, window_surface_path


STATES = {'active': '已启用', 'paused': '已暂停', 'completed': '已完成', 'missed': '已错过', 'expired': '已到期'}


def _project_has_saved_tasks(project) -> bool:
    """Return True if local storage already has tasks for this project so initial load avoids an empty-state flash."""
    db_path = automation_home() / 'tasks.sqlite3'
    if not db_path.exists():
        return False
    try:
        resolved = str(Path(project).resolve())
        with sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=0.05) as db:
            return db.execute('SELECT 1 FROM tasks WHERE project=? LIMIT 1', (resolved,)).fetchone() is not None
    except (OSError, sqlite3.Error):
        return False


def _load_saved_tasks_snapshot(project) -> dict | None:
    """Read-only snapshot of saved tasks/runs so first open renders immediately before the daemon responds."""
    db_path = automation_home() / 'tasks.sqlite3'
    if not db_path.exists():
        return None
    try:
        resolved = str(Path(project).resolve())
        with sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro', uri=True, timeout=0.05) as db:
            db.row_factory = sqlite3.Row
            task_rows = db.execute(
                "SELECT * FROM tasks WHERE project=? ORDER BY state IN ('active','paused') DESC, "
                "created DESC, id DESC LIMIT 200",
                (resolved,),
            ).fetchall()
            tasks = Store._decode_rows(task_rows)
            if not tasks:
                return None
            tasks = [task_preview(dict(task, next_run_time=None)) for task in tasks]
            run_rows = db.execute(
                'SELECT * FROM runs WHERE project=? ORDER BY started DESC, rowid DESC LIMIT 30',
                (resolved,),
            ).fetchall()
            runs = [{**dict(row), 'artifacts': run_artifacts(row['artifacts'])} for row in run_rows]
            return {'status': 'ok', 'tasks': tasks, 'runs': runs}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


def _complete_task(task):
    return bool(task and not any(task.get(k) for k in ('is_preview', 'prompt_truncated', 'tools_truncated')))


class AutomationPage(QWidget):
    def paintEvent(self, event):
        if theme.animation_enabled():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            painter.fillPath(window_surface_path(self), theme.token_color("canvas" if theme.is_dark() else "page"))

    def __init__(self, window):
        super().__init__(window)
        self.host = window
        self.project = window.project
        self.setObjectName('automationPage')
        self.setProperty('_codepulseDeferredTheme', True)
        self._rendered_theme_key = None
        self._refreshing_theme = False
        self._appearance_pending = False
        self.setFont(control_font(14))
        self.jobs = {}
        self.job_kinds = {}
        self.data = {}
        self.details = {}
        self.detail_runs = {}
        self.ticket = 0
        self.creating = False
        self.editing_id = None
        self.current_task_id = None
        self._pending_edit = None
        self.deleting_id = None
        self.followup_pending = None
        self.pending_selection = None
        self._queued_submission = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        with hold_typography(self, fonts=False):
            self.status = label('', 'taskError', font_size=13)
            self.status.setWordWrap(True)
            self.status.setContentsMargins(28, 12, 28, 6)
            self.status.hide()
            root.addWidget(self.status)

            self.content = QStackedWidget(objectName='taskContent')
            self.content.setMinimumWidth(0)
            root.addWidget(self.content, 1)

            # View 0: Single-canvas Automation Hub
            saved_snapshot = _load_saved_tasks_snapshot(self.project)
            defer_empty = False if saved_snapshot is not None else _project_has_saved_tasks(self.project)
            self.hub_scroll, _hub_body = scroll_page()
            self.hub_scroll.setObjectName('taskHubScroll')
            self.hub = self.gallery = TaskHub(
                on_new=self.new_task,
                on_choose_template=self.choose_template,
                on_open=self.open_task,
                on_toggle=self.toggle_task,
                on_run_now=self.run_task_now,
                on_edit=self.edit_task,
                on_continue=self.continue_task,
                on_delete=self.delete_task,
                on_refresh=self.refresh,
                defer_empty=defer_empty,
            )
            self.hub_scroll.setWidget(self.hub)
            self.new_button = self.hub.new_button
            self.tasks_heading = self.hub.tasks_heading
            self.content.addWidget(self.hub_scroll)

            # View 1: Task Detail & Execution Conversation
            self.detail = TaskConversation(
                self.edit_task,
                self.mutate,
                self.save_followup,
                self.host,
                back=self.back_to_hub,
            )
            self.detail.permission_requested.connect(self.change_permission)
            self.detail_title = self.detail.title
            self.next_run = self.detail.next_run
            self.results = self.detail.results
            self.action_controls = self.detail.action_controls
            self.controls = list(self.action_controls.values())
            self.content.addWidget(self.detail)

            # View 2: Task Create / Edit Form
            self.form_scroll, form_body = scroll_page()
            self.form_scroll.setObjectName('taskFormScroll')
            self.form_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            form_layout = QHBoxLayout(form_body)
            form_layout.setContentsMargins(0, 0, 0, 0)
            self.form = TaskForm(self.create_task, self.cancel_create)
            form_layout.addStretch(1)
            form_layout.addWidget(self.form, 100)
            form_layout.addStretch(1)
            self.content.addWidget(self.form_scroll)

            style_workspace(self)
            self._rendered_theme_key = (theme.is_dark(), theme.overlay_revision())
            if saved_snapshot is not None:
                self.data = saved_snapshot
                self.render_list()
        mark_deferred_typography(self)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)

    def _refresh_theme_palette(self):
        if getattr(self, '_refreshing_theme', False):
            return
        self._refreshing_theme = True
        try:
            style_workspace(self)
            theme.refresh_widgets(self)
            self.hub.refresh_theme()
            self.detail.refresh_theme()
            self._rendered_theme_key = (theme.is_dark(), theme.overlay_revision())
            self._appearance_pending = False
        finally:
            self._refreshing_theme = False

    def showEvent(self, event):
        super().showEvent(event)
        sync_deferred_typography_on_show(self)
        key = (theme.is_dark(), theme.overlay_revision())
        if getattr(self, '_rendered_theme_key', None) != key:
            self._refresh_theme_palette()
        elif getattr(self, '_appearance_pending', False):
            self._appearance_pending = False
            prefs = (getattr(self.host, '_appearance_preferences', None)
                     or getattr(self.host, 'preferences', None))
            if prefs is not None:
                self.detail.apply_appearance(prefs, None, live=False)
        self.timer.start(5000)
        self.refresh()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def show_error(self, message):
        self.status.setText(message)
        self.status.show()

    def _find_task(self, task_id):
        if not task_id:
            return None
        return next((task for task in self.data.get('tasks', []) if task['id'] == task_id), None)

    def selected_id(self):
        return self.current_task_id if self._find_task(self.current_task_id) else None

    def _mark_task_runs_seen(self, task_id):
        if not task_id:
            return
        from codepulse.desktop.shell.desktop_inbox import mark_automation_task_runs_seen
        if mark_automation_task_runs_seen(self.project, task_id) > 0:
            self._refresh_rail_badges()

    def _refresh_rail_badges(self):
        rail = getattr(self.host, 'left_rail', None)
        if rail is not None and hasattr(rail, '_refresh_badges'):
            rail._refresh_badges(force=True)

    def render_list(self, *_):
        selected_from_pending = False
        if self.pending_selection:
            self.current_task_id = self.pending_selection
            self.pending_selection = None
            selected_from_pending = True
        if self.current_task_id and not self._find_task(self.current_task_id):
            self.current_task_id = None
        if selected_from_pending and self.current_task_id:
            self._mark_task_runs_seen(self.current_task_id)
        self.hub.set_data(self.data.get('tasks', []), self.data.get('runs', []))
        self.show_result()

    def open_task(self, task_id):
        self._pending_edit = None
        if not self._find_task(task_id):
            return
        self.creating = False
        self.editing_id = None
        self.current_task_id = task_id
        self._mark_task_runs_seen(task_id)
        self.show_result()

    def back_to_hub(self):
        self._pending_edit = None
        self.creating = False
        self.editing_id = None
        self.current_task_id = None
        self.show_result()

    def new_task(self, template=None):
        self._pending_edit = None
        if isinstance(template, bool):
            template = None
        self.creating = True
        self.editing_id = None
        self.form.reset(template)
        self.form.configure(self.host)
        self.content.setCurrentWidget(self.form_scroll)
        self.form_scroll.verticalScrollBar().setValue(0)
        self.form.name.setFocus()

    def choose_template(self, index):
        if self._is_mutating():
            return
        self.new_task(index)

    def edit_task(self, task_id=None):
        if isinstance(task_id, bool):
            task_id = None
        target_id = task_id or self.selected_id()
        if self._is_mutating() or not self._find_task(target_id):
            return
        task = self.details.get(target_id)
        if not _complete_task(task):
            self._pending_edit = target_id
            # List entries (including disk snapshots) are display projections only.
            def fetch():
                result = call('schedule_list', self.project, {'task_id': target_id})
                item = next((t for t in result['tasks'] if t['id'] == target_id), None)
                if not _complete_task(item):
                    raise ValueError('无法读取完整任务，请刷新重试')
                return item

            self.submit('load_edit', fetch)
            return
        self.creating = True
        self.editing_id = task['id']
        self.current_task_id = task['id']
        self.editing_spec = deepcopy(task['spec'])
        self.form.load_task(task, self.host)
        self._loaded_prompt = self.form.prompt.toPlainText()
        self._loaded_name = self.form.name.text()
        self._loaded_model = (self.form.model.currentIndex(), self.form.effort.currentData())
        self.content.setCurrentWidget(self.form_scroll)
        self.form_scroll.verticalScrollBar().setValue(0)

    def save_followup(self):
        task = self.details.get(self.selected_id())
        addition = self.detail.input.toPlainText().strip()
        if not task or not addition or self._is_mutating():
            return
        spec = task['spec']
        prompt = spec['prompt'] + '\n\n补充要求：\n' + addition
        if len(prompt) > 16000:
            self.show_error('任务内容不能超过 16000 个字符，请在任务设置中精简后再保存。')
            return
        arguments = {'action': 'update', 'task_id': task['id'], 'prompt': prompt}
        if 'revision' in spec:
            arguments['_expected_revision'] = spec['revision']
        policy = dict(spec.get('execution', {}))
        if spec['kind'] == 'agent' and (choice := self.detail.model.currentData()):
            choice = tuple(choice)
            previous = (policy.get('provider_name'), policy.get('provider_model'),
                        policy.get('model_scope', ''), policy.get('model_config_path', ''))
            policy.update(provider_name=choice[0], provider_model=choice[1])
            if len(choice) == 4 and choice[2]:
                policy.update(model_scope=choice[2], model_config_path=choice[3])
            rs = getattr(self.detail.model, 'reasoning_selector', None)
            if rs is not None and rs.isEnabled():
                level = rs.currentData()
                if level:
                    policy['reasoning_level'] = level
                else:
                    policy.pop('reasoning_level', None)
            elif choice != previous:
                policy.pop('reasoning_level', None)
            arguments['_execution'] = policy
        self.followup_pending = (task['id'], self.detail.input.toPlainText())
        self.submit('followup', lambda: call('schedule', self.project, arguments))

    def cancel_create(self):
        self.creating = False
        self.editing_id = None
        self.render_list()

    def create_task(self):
        if self._is_mutating():
            self.form.error.setText('后台正在处理请求，请稍后再试。')
            return
        try:
            arguments = self.form.arguments()
        except (ValueError, TypeError) as exc:
            self.form.error.setText(str(exc))
            return
        if arguments['kind'] == 'agent':
            arguments['_execution'] = self.form.execution_policy(self.host)
            previous = self.editing_spec.get('execution', {}) if self.editing_id else {}
            if not self._confirm_permission(previous, arguments['_execution'].get('permission_mode')):
                return
        if self.editing_id:
            original = self.editing_spec
            arguments.update(action='update', task_id=self.editing_id, timezone=original['timezone'])
            if 'revision' in original:
                arguments['_expected_revision'] = original['revision']
            if self.form.prompt.toPlainText() == self._loaded_prompt:
                arguments.pop('prompt')
            if self.form.name.text() == self._loaded_name:
                arguments.pop('name')
            if 'end_at' not in arguments:
                arguments['end_at'] = None
            if arguments['kind'] == 'agent':
                policy = arguments['_execution']
                saved_policy = original.get('execution', {})
                for key in ('allowed_tools', 'mcp_servers', 'mcp_tool_scope'):
                    if key in saved_policy:
                        policy[key] = saved_policy[key]
                    else:
                        policy.pop(key, None)
                if (arguments['kind'] == original.get('kind')
                        and self._loaded_model == (self.form.model.currentIndex(), self.form.effort.currentData())):
                    arguments['_execution'] = {**saved_policy, 'permission_mode': policy['permission_mode']}
                elif self.form.model.currentData() is None:
                    for key in ('model_scope', 'model_config_path'):
                        policy.pop(key, None)
                    policy.update({key: value for key, value in saved_policy.items()
                                   if key in {'provider_name', 'provider_model', 'reasoning_level',
                                              'model_scope', 'model_config_path'}})
            if (arguments['trigger'] == original.get('trigger') == 'interval'
                    and arguments['seconds'] == original['seconds']):
                arguments.pop('trigger')
                arguments.pop('seconds')
            # Avoid rewriting ignored fields, such as seconds or model settings not exposed in the UI.
            for key in ('timezone', 'end_at', 'kind', 'cron', 'run_at', 'trigger'):
                if key in arguments and arguments[key] == original.get(key):
                    arguments.pop(key)
            if '_expected_revision' in arguments and arguments.get('_execution') == original.get('execution'):
                arguments.pop('_execution', None)
        self.form.error.clear()
        self.submit('edit' if self.editing_id else 'create', lambda: call('schedule', self.project, arguments))

    def _is_mutating(self):
        if self._queued_submission is not None:
            return True
        return any(kind in {'create', 'edit', 'mutate', 'followup', 'permission', 'load_edit'}
                   for kind in self.job_kinds.values())

    def sync_controls(self):
        busy = self._is_mutating()
        task = self._find_task(self.selected_id())
        for action, control in self.action_controls.items():
            allowed = bool(task) and not busy
            if task and action in {'pause', 'resume'}:
                allowed = allowed and task['state'] == ('active' if action == 'pause' else 'paused')
            if task and action == 'continue_run':
                runs = self.detail_runs.get(task['id'],
                                            [run for run in self.data.get('runs', []) if run['task_id'] == task['id']])
                allowed = allowed and bool(runs) and runs[0]['status'] in RESUMABLE
            control.setEnabled(allowed)
        self.form.set_busy(busy)
        self.detail.busy = busy or self.selected_id() not in self.details
        self.detail.sync_ready()
        self.hub.set_busy(busy)

    def _confirm_permission(self, policy, mode):
        if mode != 'bypassPermissions' or policy.get('permission_mode') == mode:
            return True
        from codepulse.desktop.chat.desktop_full_access import confirm_access_change
        return confirm_access_change(self.host, scheduled=True)

    def change_permission(self, mode):
        task = self.details.get(self.selected_id())
        if not task or self._is_mutating() or task['spec'].get('kind') != 'agent':
            self.show_result()
            return
        policy = dict(task['spec'].get('execution', {}))
        if policy.get('permission_mode', 'default') == mode:
            return
        if not self._confirm_permission(policy, mode):
            self.show_result()
            return
        policy['permission_mode'] = mode
        arguments = {'action': 'update', 'task_id': task['id'], '_execution': policy}
        if 'revision' in task['spec']:
            arguments['_expected_revision'] = task['spec']['revision']
        self.submit('permission', lambda: call('schedule', self.project, arguments))

    def submit(self, kind, function):
        if self.jobs:
            if kind in {'create', 'edit', 'mutate', 'followup', 'permission', 'load_edit'} and not self._is_mutating():
                self._queued_submission = (kind, function)
                self.sync_controls()
            return
        self.ticket += 1
        job = WorkspaceJob(kind, self.ticket, lambda _: function())
        job.signals.completed.connect(self.completed)
        self.jobs[self.ticket] = job
        self.job_kinds[self.ticket] = kind
        self.sync_controls()
        QThreadPool.globalInstance().start(job)

    def refresh(self):
        if not self.jobs:
            self.submit('list', lambda: call('schedule_list', self.project))

    def toggle_task(self, task_id, enabled):
        self.mutate('resume' if enabled else 'pause', task_id)

    def run_task_now(self, task_id):
        self.mutate('run_now', task_id)

    def continue_task(self, task_id):
        self.mutate('continue_run', task_id)

    def delete_task(self, task_id):
        self.mutate('delete', task_id)

    def mutate(self, action, task_id=None):
        if isinstance(task_id, bool):
            task_id = None
        target_id = task_id or self.selected_id()
        if not target_id or not self._find_task(target_id):
            self.show_error('请先选择任务')
            return
        if action == 'delete':
            if self._is_mutating():
                return
            task = self._find_task(target_id)
            name = (task['spec'].get('name') if task else '') or target_id
            if not self.host._confirm("删除定时任务", f"删除任务「{name}」？此操作不可撤销。", "删除"):
                return
            self.deleting_id = target_id
            if self.current_task_id == target_id:
                self.current_task_id = None
        else:
            if self._is_mutating():
                if action in {'pause', 'resume'}:
                    self.render_list()
                return
            self.deleting_id = None
        self.submit('mutate', lambda: call('schedule', self.project, {'action': action, 'task_id': target_id}))

    @Slot(object)
    def completed(self, response):
        kind, ticket, data, error = response
        self.jobs.pop(ticket, None)
        self.job_kinds.pop(ticket, None)
        self.sync_controls()
        if error:
            self.show_error(error)
            if kind in {'create', 'edit'}:
                self.form.error.setText(error)
            if kind == 'load_edit':
                self._pending_edit = None
            if kind == 'mutate':
                self.deleting_id = None
                self.render_list()
            if kind == 'followup':
                self.followup_pending = None
            if kind == 'permission':
                self.show_result()
            if not self.jobs and self._queued_submission is not None:
                queued_kind, queued_fn = self._queued_submission
                self._queued_submission = None
                self.submit(queued_kind, queued_fn)
            return
        self.status.clear()
        self.status.hide()
        if kind in {'mutate', 'create', 'edit', 'followup', 'permission'}:
            if kind == 'permission' and isinstance(data, dict) and data.get('task'):
                task = deepcopy(data['task'])
                self.details[task['id']] = task
                self.detail_runs.setdefault(task['id'], [])
                tasks = list(self.data.get('tasks', []))
                for idx, item in enumerate(tasks):
                    if item.get('id') == task['id']:
                        tasks[idx] = task
                        break
                self.data['tasks'] = tasks
                self.render_list()
            if kind == 'mutate' and self.deleting_id:
                deleted_id = self.deleting_id
                self.deleting_id = None
                self.data['tasks'] = [item for item in self.data.get('tasks', []) if item['id'] != deleted_id]
                self.data['runs'] = [run for run in self.data.get('runs', []) if run.get('task_id') != deleted_id]
                self.details.pop(deleted_id, None)
                self.detail_runs.pop(deleted_id, None)
                if self.current_task_id == deleted_id:
                    self.current_task_id = None
                self.render_list()
                self._refresh_rail_badges()
            if kind in {'create', 'edit'}:
                self.creating = False
                self.editing_id = None
                task = deepcopy(data['task'])
                self.detail.model_choices.pop(task['id'], None)
                task.setdefault('next_run_time', data.get('next_run_time'))
                self.pending_selection = task['id']
                self.current_task_id = task['id']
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
        elif kind == 'load_edit':
            if self._pending_edit == data['id']:
                self._pending_edit = None
                self.details[data['id']] = data
                self.edit_task(data['id'])
        elif kind == 'detail':
            if data['tasks']:
                task = data['tasks'][0]
                if not _complete_task(task):
                    self.show_error('任务详情不完整，请刷新后重试')
                    return
                self.details[task['id']] = task
                self.detail_runs[task['id']] = data['runs']
            self.show_result()
        else:
            if not (data == self.data and self.hub._loaded):
                self.data = data
                self.details.clear()
                self.detail_runs.clear()
                self.render_list()
        if not self.jobs and self._queued_submission is not None:
            queued_kind, queued_fn = self._queued_submission
            self._queued_submission = None
            self.submit(queued_kind, queued_fn)

    def show_result(self):
        self.sync_controls()
        if self.creating:
            return
        task_id = self.selected_id()
        task = self._find_task(task_id)
        runs = [run for run in self.data.get('runs', []) if task_id is None or run['task_id'] == task_id]
        if task_id and task:
            if task_id in self.details:
                task, runs = self.details[task_id], self.detail_runs.get(task_id, runs)
            elif not self.jobs:
                self.submit('detail', lambda: call('schedule_list', self.project, {'task_id': task_id}))
        if task:
            self.content.setCurrentWidget(self.detail)
            self.detail.display(task, runs, list(getattr(self.host, 'providers', [])), STATES, RUN_STATES)
        else:
            self.content.setCurrentWidget(self.hub_scroll)
        self.sync_controls()


def open_automation(window):
    with suspend_updates(getattr(window, 'main_card', None)):
        if hasattr(window, '_close_auxiliary_pages'):
            window._close_auxiliary_pages(exclude='schedules')
        else:
            from codepulse.desktop.settings.desktop_plugins import close_plugins
            from codepulse.desktop.shell.desktop_usage import close_usage
            close_plugins(window)
            close_usage(window)
        window._plugin_return = False
        window._close_settings_page()
        page = getattr(window, '_automation_page', None)
        if page is None or page.project != window.project:
            if page is not None:
                window.main_stack.removeWidget(page)
                page.deleteLater()
            with hold_typography():
                page = AutomationPage(window)
                window._automation_page = page
                window.main_stack.addWidget(page)
        window._automation_active = True
        window.main_stack.setCurrentWidget(page)
        window.schedules_button.setChecked(True)
        window.file_workspace.sync_visibility()
        window.reference_chrome.sync()


def close_automation(window):
    if not getattr(window, '_automation_active', False):
        return
    with suspend_updates(getattr(window, 'main_card', None)):
        window._automation_active = False
        window.schedules_button.setChecked(False)
        if window.main_stack.currentWidget() is getattr(window, '_automation_page', None):
            window.main_stack.setCurrentWidget(window.chat_panel)
        window.file_workspace.sync_visibility()
        window.reference_chrome.sync()


def _has_active_automation_tasks() -> bool:
    """Return True if local storage currently has at least one active scheduled task."""
    db_path = automation_home() / 'tasks.sqlite3'
    if not db_path.exists():
        return False
    try:
        with sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=0.05) as db:
            return db.execute("SELECT 1 FROM tasks WHERE state='active' LIMIT 1").fetchone() is not None
    except (OSError, sqlite3.Error):
        return False


def resume_service_if_configured(window):
    if not _has_active_automation_tasks():
        return
    job = WorkspaceJob('automation-start', 0, lambda cancelled: ensure_service(cancel_event=cancelled))
    window._automation_start_job = job
    QThreadPool.globalInstance().start(job)
