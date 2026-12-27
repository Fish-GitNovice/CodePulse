"""Project workspace switching, sidebar state, and session restore controller."""
from __future__ import annotations

from dataclasses import replace
import logging
from pathlib import Path
import threading
import time

from PySide6.QtCore import QSignalBlocker, QTimer, Qt
from PySide6.QtWidgets import QDialog, QFileDialog

from codepulse import model_scope
from codepulse.config import ConfigError
from codepulse.desktop.shell import desktop_panels
from codepulse.hook import Event as HookEvent
from codepulse.memory.context_trust import prompt_instructions
from codepulse.memory.manager import MemoryManager
from codepulse.session.projects import ProjectRegistry, ProjectView
from codepulse.sessions import delete_session


class ProjectSwitchController:
    """Manages project/workspace switches, sidebar sections, and session restoration."""

    def __init__(self, app) -> None:
        self._app = app
        self._reconciling_projects = False
        self._last_activate_reconcile = 0.0

    def _is_sidebar_collapsed(self) -> bool:
        sidebar = self._app.navigation_sidebar
        if hasattr(sidebar, "is_collapsed"):
            return bool(sidebar.is_collapsed())
        return bool(sidebar.isHidden())

    def _restore_sidebar_state(self):
        """启动时按上次记录恢复左栏开合；没有记录就默认展开。

        写入方只有用户手势（工具栏按钮 / Ctrl+\\ / 视图菜单 / 拖拽收起），
        所以这里读的键必须与它们写的是同一个，否则重启后的状态会和用户
        最后一次操作对不上。
        """
        collapsed = self._app._settings.value("navigation/collapsed", False, type=bool)
        sidebar = self._app.navigation_sidebar
        resize = getattr(self._app, 'navigation_resize', None)
        if hasattr(sidebar, "set_collapsed"):
            from codepulse.desktop.shell.desktop_activity_rail import RAIL_WIDTH

            sidebar.set_collapsed(collapsed)
            if collapsed:
                sidebar.setFixedWidth(RAIL_WIDTH)
            elif resize is not None:
                sidebar.setFixedWidth(resize.expanded_width)
            sidebar.setVisible(True)
        else:
            sidebar.setVisible(not collapsed)
        if resize is not None:
            resize.sync_geometry()
        self._sync_sidebar_toggle()
        # 窗口条（菜单栏）晚于本方法装配，等它建好再对一次菜单勾选态。
        QTimer.singleShot(0, self._app, self._sync_sidebar_toggle)

    def _sync_sidebar_toggle(self):
        """把工具栏按钮的勾选态对齐到左栏真实状态。

        按钮是 checkable 的：按下 = 已收起。以前只靠 `ReferenceChrome`
        每 500 毫秒轮询纠正，启动后或从设置页返回时会有一段时间图标与实际
        状态相反——用户照着图标点，得到的是相反的效果。
        """
        toggle = getattr(self._app, 'side_toggle', None)
        if toggle is not None:
            with QSignalBlocker(toggle):
                toggle.setChecked(self._is_sidebar_collapsed())
        rail = getattr(self._app, 'left_rail', None)
        if rail is not None:
            rail.sync_state()

    def _toggle_sidebar(self):
        resize = getattr(self._app, 'navigation_resize', None)
        if resize is not None:
            resize.cancel_drag()
        self._set_sidebar_visible(self._is_sidebar_collapsed())

    def _set_sidebar_visible(self, opening):
        sidebar = self._app.navigation_sidebar
        resize = getattr(self._app, 'navigation_resize', None)
        if resize is not None:
            resize.cancel_drag()
        crowded_width = resize.crowded_width if resize is not None else 1150
        if opening and self._app.width() < crowded_width and self._app.file_workspace.requested_open:
            self._app.file_workspace.set_open(False)
        if hasattr(sidebar, "set_collapsed"):
            from codepulse.desktop.shell.desktop_activity_rail import RAIL_WIDTH
            from codepulse.desktop.shell.desktop_navigation_resize import NavigationResizeHandle

            sidebar.set_collapsed(not opening)
            if opening:
                target_w = resize.expanded_width if resize is not None else NavigationResizeHandle.DEFAULT_WIDTH
                sidebar.setFixedWidth(target_w)
            else:
                sidebar.setFixedWidth(RAIL_WIDTH)
            sidebar.setVisible(True)
        else:
            if resize is not None:
                sidebar.setFixedWidth(resize.expanded_width)
            sidebar.setVisible(opening)
        self._app._settings.setValue("navigation/collapsed", self._is_sidebar_collapsed())
        self._sync_sidebar_toggle()
        if resize is not None:
            resize.sync_geometry()
        QTimer.singleShot(0, self._app, self._app._layout_stage)
        # 延迟到当前帧侧栏显隐、重排与重绘之后再刷盘，避免点击瞬间被 QSettings.sync() 卡顿。
        QTimer.singleShot(0, self._app._settings.sync)

    def _toggle_recent_section(self, expanded):
        """侧栏「最近」区的折叠开关；状态记进设置，重开应用保持。"""
        self._app._settings.setValue("navigation/recentExpanded", bool(expanded))
        navigation = self._app.sidebar_navigation
        has_recent = bool(navigation is not None and navigation.entries)
        self._app.recent_reveal.set_expanded(
            bool(expanded) and has_recent, max(0, self._app.recent_reveal.extent), animate=True
        )
        # 「查看更多」与空态提示跟着「最近」区一起藏/现。
        if navigation is not None:
            navigation.sync_recent_more_row()
            navigation.sync_recent_empty()

    def _toggle_spaces_section(self, expanded):
        """侧栏「空间」树的折叠开关；状态记进设置，重开应用保持。"""
        self._app._settings.setValue("navigation/spacesExpanded", bool(expanded))
        self._app.sidebar_navigation.fit_projects(animate=True)

    def _show_chat(self):
        """Return from the settings page to the current task."""
        stage = getattr(self._app, "main_card", None)
        prev_updates = stage.updatesEnabled() if stage is not None else True
        if stage is not None:
            stage.setUpdatesEnabled(False)
        try:
            self._app._plugin_return = False
            dismiss = getattr(self._app, "_dismiss_top_level_overlays", None)
            if callable(dismiss):
                dismiss(exclude="settings")
            self._app._close_auxiliary_pages()
            settings = getattr(self._app, "_settings_dialog", None)
            if settings is not None:
                settings.reject()
            self._app.file_workspace.sync_visibility()
            self._app.reference_chrome.sync()
            self._app.main_stack.setCurrentWidget(self._app.chat_panel)
            self._sync_sidebar_toggle()
            self._app._layout_stage()
            if self._app.input.isVisibleTo(self._app):
                self._app.input.setFocus()
        finally:
            if stage is not None:
                stage.setUpdatesEnabled(prev_updates)
        QTimer.singleShot(0, self._app, self._app._layout_stage)
        QTimer.singleShot(0, self._app.input, self._app.input.setFocus)

    def _toggle_file_workspace(self):
        has_aux = (
            self._app._has_auxiliary_page()
            if callable(getattr(self._app, "_has_auxiliary_page", None))
            else (getattr(self._app, '_automation_active', False)
                  or getattr(self._app, '_plugins_active', False)
                  or getattr(self._app, '_usage_active', False)
                  or getattr(self._app, '_inbox_active', False)
                  or getattr(self._app, '_runtime_active', False))
        )
        if has_aux:
            return
        workspace = getattr(self._app, "file_workspace", None)
        if workspace is not None:
            workspace.toggle_button.click()

    def _close_settings_page(self):
        settings = getattr(self._app, "_settings_dialog", None)
        if settings is not None:
            settings.reject()
            if getattr(self._app, "_settings_dialog", None) is settings and isinstance(settings, QDialog):
                QDialog.done(settings, QDialog.DialogCode.Rejected)

    def change_project(self):
        selected = QFileDialog.getExistingDirectory(self._app, "选择工作目录", str(self._app.selected_project or Path.home()))
        if selected:
            self._set_project(Path(selected).resolve(), opened=True)

    def open_create_project_dialog(self, *, prepare_new_session: bool = False):
        """Open the centered Create Project modal to pick a folder and optional display name."""
        from shiboken6 import isValid
        from codepulse.desktop.shell.desktop_create_project_dialog import CreateProjectDialog

        existing = getattr(self._app, "_create_project_dialog", None)
        if existing is not None and isValid(existing) and existing.isVisible():
            existing.raise_()
            existing.activateWindow()
            return existing
        dismiss = getattr(self._app, "_dismiss_top_level_overlays", None)
        if callable(dismiss):
            dismiss(exclude="create_project", close_settings=True)
        dialog = CreateProjectDialog(self._app, initial_dir=self._app.selected_project or Path.home())
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._app._create_project_dialog = dialog

        def _on_created(target: Path, custom_name: str):
            resolved = Path(target).resolve()
            if custom_name:
                self._app.project_registry.rename(resolved, custom_name)
            if prepare_new_session:
                self._set_project(resolved, opened=True, silent=True, reveal_in_sidebar=False)
                if self._app.project == resolved:
                    self._prepare_new_workspace_session()
            else:
                self._set_project(resolved, opened=True)

        def _on_destroyed():
            if getattr(self._app, "_create_project_dialog", None) is dialog:
                self._app._create_project_dialog = None

        dialog.projectCreated.connect(_on_created)
        dialog.destroyed.connect(_on_destroyed)
        dialog.show()
        return dialog

    # ── 新会话的空间选择器 ────────────────────────────────────────
    def _sync_workspace_picker(self):
        """把当前空间名同步到输入框上方的胶囊。"""
        picker = getattr(self._app, "workspace_picker", None)
        if picker is None:
            return
        project = self._app.selected_project
        title = self._app.project_registry.display_name(project) if project is not None else "默认工作区"
        picker.set_title(title)
        picker.set_clearable(project is not None)

    def _workspace_entries(self):
        """菜单项：已登记的空间 + 默认工作区。`None` 代表默认工作区。"""
        if self.reconcile_projects():
            QTimer.singleShot(0, self._app, self._app._refresh_sessions)
        entries = [(path, self._app.project_registry.display_name(path))
                   for path in self._app.project_registry.ordered_projects()]
        entries.append((None, "默认工作区"))
        return entries

    def _choose_workspace(self):
        self._app.workspace_picker.open_menu(
            self._workspace_entries(), self._app.selected_project,
            self._select_workspace, self._add_workspace)

    def _clear_workspace(self):
        """胶囊左侧的叉号：回到默认工作区（普通聊天）。"""
        if self._app.selected_project is None:
            return
        self._select_workspace(None)

    def _prepare_new_workspace_session(self):
        """切换空间后仍停在一张干净的新会话页，而不是恢复该空间的上一条聊天。"""
        self._app.transcript.clear()
        self._app._set_chat_title("新会话")
        self._app._set_chat_mode(False)
        self._sync_workspace_picker()
        self._app.input.setFocus()

    def _select_workspace(self, project):
        if project == self._app.selected_project:
            return
        if project is None:
            self.clear_project_selection(silent=True, reveal_in_sidebar=False)
        else:
            self._set_project(Path(project).resolve(), opened=False, silent=True,
                              reveal_in_sidebar=False)
        if self._app.selected_project == project:
            self._prepare_new_workspace_session()

    def _add_workspace(self):
        self.open_create_project_dialog(prepare_new_session=True)

    def reconcile_projects(self, *, refresh_ui: bool = False) -> list[Path]:
        """Prune vanished/externally removed spaces and release their UI caches/handles."""
        app = self._app
        if self._reconciling_projects or getattr(app, "_closing", False):
            return []
        registry = getattr(app, "project_registry", None)
        if registry is None:
            return []
        self._reconciling_projects = True
        pruned: list[Path] = []
        try:
            keep: list[Path] = []
            current_project = getattr(app, "project", None)
            if getattr(app, "busy", False) and current_project is not None:
                keep.append(current_project)
            runs = getattr(app, "session_runs", None)
            if runs is not None:
                for run in runs.runs.values():
                    run_ctrl = getattr(run, "controller", None)
                    run_project = getattr(run_ctrl, "project", None)
                    if getattr(run, "running", False) and run_project is not None:
                        keep.append(run_project)
            pruned = registry.prune_missing(keep=keep, sync_external=True)
            if not pruned:
                return []
            conv_view = getattr(app, "conversation_view", None)
            meta_cache = getattr(conv_view, "_project_metas_cache", None)
            if meta_cache is not None:
                for project in pruned:
                    meta_cache.pop(project, None)
            navigation = getattr(app, "sidebar_navigation", None)
            if navigation is not None:
                expanded_changed = False
                for project in pruned:
                    if project in navigation.expanded:
                        navigation.expanded.discard(project)
                        expanded_changed = True
                    navigation.show_all.discard(project)
                    navigation.collapsed_projects.discard(project)
                if expanded_changed:
                    navigation.save_expanded()
                navigation._project_snapshot = None
            from codepulse.tool.static_preview import previews
            monitor = getattr(app, "_model_config_watch", None)
            for project in pruned:
                try:
                    previews.close_project(project)
                except (OSError, ValueError):
                    logging.getLogger(__name__).debug("关闭已移除空间的预览失败：%s", project, exc_info=True)
                if monitor is not None and hasattr(monitor, "unwatch_project"):
                    monitor.unwatch_project(project)
        finally:
            self._reconciling_projects = False
        if refresh_ui:
            if getattr(app, "conversation_view", None) is not None:
                app._refresh_sessions()
            else:
                self._refresh_projects()
        return pruned

    def reconcile_projects_on_activate(self, *, min_interval: float = 1.0) -> list[Path]:
        """Throttled reconciliation when the window regains focus from Explorer/terminal."""
        app = self._app
        if (
            getattr(app, "_closing", False)
            or getattr(app, "_applying_theme", False)
            or getattr(app, "sidebar_navigation", None) is None
        ):
            return []
        now = time.monotonic()
        if now - self._last_activate_reconcile < min_interval:
            return []
        self._last_activate_reconcile = now
        return self.reconcile_projects(refresh_ui=True)

    def _refresh_projects(self):
        # 侧栏空间树由 SidebarNavigation 全权重建（一行一空间 + 展开的会话子列表）；
        # 原先的总览页平铺列表已随总览页一起删除。
        self.reconcile_projects()
        navigation = getattr(self._app, "sidebar_navigation", None)
        if navigation is not None:
            navigation.refresh(self._app._iter_recent_sessions())
            return
        if self._app.project_registry.persist(sync=False):
            QTimer.singleShot(0, self._app._settings.sync)

    @staticmethod
    def _project_session_key(project):
        return ProjectRegistry.session_key(project)

    # 「新任务」落盘时的默认标题：一句话没说就走的空会话只有这些名字。
    BLANK_SESSION_TITLES = frozenset({"新任务", "新会话", "未命名会话"})

    def _discard_blank_session(self):
        """丢掉「一句话没说就离开」的空会话档案。

        桌面端点「新任务」会立刻落一条空会话（侧栏要看得见、能改名），可用户
        如果没开始对话就切空间 / 切会话 / 退出，这条档案留着没有任何价值——
        下次进来还会被当成"上次的会话"恢复出来。这里在离开前把它删掉，
        连同记住的会话标识一起忘掉，免得下次又去加载一个不存在的档案。

        改过名的空会话不动：那是用户有意留下的草稿。
        """
        session_id = self._app.session_id
        if not session_id or self._app.conversation.history or self._app.busy:
            return False
        runs = getattr(self._app, "session_runs", None)
        if runs is not None and runs.find(self._app.project, session_id) is not None:
            return False
        # 标题只有被截断时才挂在 tooltip 上（`_set_chat_title`），短标题必须回落到
        # 文字本身——只看 tooltip 会把「新任务」读成空串，空会话就再也丢不掉了。
        title = (self._app._current_session_title() if getattr(self._app, "chat_title", None) is not None else "") or ""
        if title.strip() not in self._app.BLANK_SESSION_TITLES:
            return False
        # 输入框里有字、或者挂着附件，也算"有东西要留"：那不是空壳。
        composer = getattr(self._app, "input", None)
        if ((composer is not None and composer.toPlainText().strip())
                or getattr(self._app, "_attached_files", None) or getattr(self._app, "_attached_images", None)):
            return False
        project = self._app.project
        # 先松手：writer 还握着会话目录里的文件句柄时，Windows 删不掉目录。
        self._app.session_controller.close()
        self._app.session_id = None
        try:
            delete_session(str(project), session_id)
        except (OSError, ValueError):
            # 删不掉也不影响切走：只是留了一条空档案，不该打断导航。
            pass
        self._app._settings.remove(self._project_session_key(project))
        self._app._settings.remove("recent/" + self._app.project_registry.session_key(project) + "/" + session_id)
        view = self._app.project_registry.views.get(project)
        if view is not None and view.session_id == session_id:
            view.session_id = None
        return True

    def _remember_project_view(self, *, save=False, sync: bool = True):
        if (self._app.session_id is None
                and self._app.conversation is getattr(self._app, "_startup_home_conversation", None)):
            return
        project = self._app.project
        general = getattr(self._app, "_general_project", None)
        project_exists = (general is not None and project == general) or project.is_dir()
        if save and project_exists:
            self._app._flush_persistence()
            self._app.session_controller.save()
            # 切项目/关会话前把累计用量一并落盘：它不在消息流里，
            # `save()` 只写消息，不带这两个服务端读数。
            self._app._persist_usage()
        if hasattr(self._app, "conversation_view"):
            self._app.conversation_view.remember_current_state()
        if not project_exists:
            self._app.project_registry.views.pop(project, None)
            return
        self._app.project_registry.remember(project, ProjectView(
            self._app.conversation, self._app.session_id,
            self._app.chat_title.toolTip() or self._app.chat_title.text(), self._app.input.toPlainText(),
            dict(self._app._attached_files), dict(self._app._attached_images),
            (self._app.total_input_tokens, self._app.total_output_tokens, self._app.cache_read_tokens, self._app.cache_write_tokens),
            last_input=self._app.last_input_tokens,
            telemetry=getattr(self._app, "_session_telemetry", None),
        ), sync=sync)
        if not sync:
            QTimer.singleShot(0, self._app, self._app._settings.sync)

    def _restore_project_view(self):
        self._app._project_restore_done = False
        view = self._app.project_registry.views.get(self._app.project)
        run = self._app.session_runs.find(self._app.project, view.session_id) if view is not None else None
        if run is not None and (run.page is not None or run.running):
            self._app.session_runs.restore(run, view.title)
            self._finish_project_restore()
            return
        if view is not None:
            self._app.conversation = view.conversation
            if view.session_id:
                self._app._adopt_session(view.session_id)
            self._app._set_chat_title(view.title)
            self._app._attached_files = dict(view.files)
            self._app._attached_images = dict(view.images)
            self._app.total_input_tokens, self._app.total_output_tokens, self._app.cache_read_tokens, self._app.cache_write_tokens = view.usage
            self._app.last_input_tokens = view.last_input
            if getattr(view, "telemetry", None) is not None:
                self._app._session_telemetry = view.telemetry
            elif hasattr(self._app, "conversation_view"):
                self._app.conversation_view._hydrate_archived_telemetry()
            self._app.input.setPlainText(view.draft)
            self._app._set_chat_mode(bool(self._app.conversation.history))
            self._app._render_conversation()
            self._app._refresh_attachments()
            ring = getattr(self._app, "context_ring", None)
            if ring is not None:
                ring.refresh()
            if hasattr(self._app, "_refresh_speed_meter"):
                self._app._refresh_speed_meter()
            self._app._set_status("")
            self._finish_project_restore()
            return
        self._app.input.clear()
        self._app._attached_files.clear()
        self._app._attached_images.clear()
        self._app._popped_image_keys.clear()
        self._app.total_input_tokens = self._app.total_output_tokens = 0
        self._app.cache_read_tokens = self._app.cache_write_tokens = 0
        self._app.last_input_tokens = None
        from codepulse.session_telemetry import SessionTelemetry
        self._app._session_telemetry = SessionTelemetry()
        if hasattr(self._app, "_refresh_speed_meter"):
            self._app._refresh_speed_meter()
        self._app._refresh_attachments()
        session_id = self._app._settings.value(self._project_session_key(self._app.project), "")
        if isinstance(session_id, str) and session_id:
            # 走侧栏打开的同一条路径：首屏有界、超大档案交给后台线程读。
            # 项目恢复因此不再取决于它上次会话的上下文有多大。
            accepted = self._app.conversation_view._request_session_open(
                self._app.project, session_id, title=None, from_sidebar=False, announce=False,
                on_opened=self._finish_project_restore,
                on_failure=self._forget_restored_session)
            if not accepted:
                self._finish_project_restore()
        else:
            self._finish_project_restore()

    def _finish_project_restore(self):
        """Close out a project restore once its conversation is actually bound.

        The archive may still be loading in the background, so the restore
        callback calls this again when it lands; the local flag keeps the
        refresh and the SessionResume hook to exactly one run per restore.
        """
        if self._app._project_restore_done:
            return
        self._app._project_restore_done = True
        if getattr(self._app, "_skip_restore_refresh", False):
            self._app._skip_restore_refresh = False
            self._app._defer_restore_refresh = False
        elif getattr(self._app, "_defer_restore_refresh", False):
            self._app._defer_restore_refresh = False
            QTimer.singleShot(0, self._app, self._app._refresh_sessions)
        else:
            # Interactive project switches expose their session list immediately.
            self._app._refresh_sessions()
        if self._app.session_id:
            self._app._session_hooks_started = True
            self._app._spawn_hook_chain((HookEvent.SESSION_RESUME, self._app._hook_payload(HookEvent.SESSION_RESUME)))
            from codepulse.desktop.chat.desktop_clarification import show_question
            show_question(self._app)

    def _forget_restored_session(self, _error=None):
        """A remembered session that no longer loads must not be retried."""
        self._app._settings.remove(self._project_session_key(self._app.project))
        self._finish_project_restore()

    def warm_chat_surface(self):
        """启动后闲时预热一次富文本行、字体枚举与 Markdown 解析，消除首次打开会话的冷启动卡顿。"""
        if getattr(self._app, "_chat_warmed", False):
            return
        self._app._chat_warmed = True
        from codepulse.desktop.chat import desktop_clarification  # noqa: F401
        from codepulse.desktop.chat.desktop_chat import ChatMessage, ChatTranscript
        from codepulse.prompt import environment as prompt_env

        def _warm_env():
            try:
                from codepulse.desktop.shell import desktop_panels
                from codepulse.prompt import build_system_prompt

                prompt_env._system_name()
                prompt_env._available_shells()
                build_system_prompt()
                desktop_panels._default_tool_definition_map()
            except Exception:
                logging.getLogger(__name__).debug("预热运行环境探测失败", exc_info=True)

        threading.Thread(target=_warm_env, name="codepulse-env-warm", daemon=True).start()

        scratch = ChatTranscript()
        scratch.hide()
        try:
            scratch.apply_appearance(self._app._appearance_preferences)
            row = ChatMessage("assistant", "", scratch, historical=True,
                              appearance=self._app._appearance_preferences)
            row.add_activity()
            row.stream.begin_history()
            row.append(
                "`ok` `src/app.py`\n\n```python\ndef _warm(x):\n    return x\n```\n\n| A | B |\n| - | - |\n| 1 | 2 |"
            )
            row.stream.finish()
        finally:
            scratch.deleteLater()

    def _prepare_for_session_switch(self):
        """跨项目切到目标会话前，原地复位旧会话的瞬态字段，避免白建一套空对话与技能目录。"""
        self._close_settings_page()
        self._app._end_session_hooks_for_switch()
        self._app._cancel_message_edit(restore=False)
        self._app.memory_manager = MemoryManager(self._app.project)
        self._app.instruction_text = prompt_instructions(self._app.project)
        self._app.session_id = None
        self._app._session_ended = False
        self._app._session_hooks_started = False
        self._app._turn_attachment_context = ""
        self._app._turn_stage = self._app._last_error = self._app._turn_outcome = ""
        self._app._steering_segments.clear()
        self._app._steering_rows.clear()
        self._app._steering_cut.clear()
        self._app._stopped = self._app._input_locked = False
        self._app._pending_prompt_queue.clear()
        self._app._drop_pending_guidance()
        self._app.input.clear()
        self._app._attached_files.clear()
        self._app._attached_images.clear()
        self._app._popped_image_keys.clear()
        self._app._refresh_attachments()
        self._app.sessions_box.clearSelection()
        menu = getattr(self._app, "permission_menu", None)
        if menu is not None:
            QTimer.singleShot(0, menu, lambda: menu.review_pending(automatic=True))

    def _set_project(self, project: Path, *, opened: bool, silent: bool = False,
                     reveal_in_sidebar: bool = False, for_session: bool = False,
                     restore_view: bool = True):
        # `opened` 原本决定要不要在输入框里显示「当前工作文件夹」胶囊。那个胶囊已经删掉
        # （它把系统已知的项目回显进输入框，而输入框的内容是要发给 agent 的），所以这个
        # 参数现在不再影响界面；保留签名是因为调用点很多（侧栏 / 顶部菜单 / 测试）。
        project = project.resolve()
        if not project.is_dir():
            self.reconcile_projects(refresh_ui=True)
            self._app._set_status(f"项目目录不可用：{project}")
            return
        changed = project != self._app.project
        previous_model_source = self._app._model_config_path()
        config = None
        origin = ""
        if changed:
            try:
                project, config, origin = self._app.project_registry.prepare(
                    project, self._app.config, self._app.user_config_path,
                    loader=self._app._load_model_config_file, scope=self._app.model_scope)
            except (OSError, ValueError, ConfigError) as exc:
                self._app._set_status(f"无法切换项目：{exc}")
                return
            try:
                self._app._cancel_message_edit()
                # 换空间前把没开始对话的「新任务」清掉：它不该跟着进历史。
                self._discard_blank_session()
                self._remember_project_view(save=True, sync=not for_session)
            except OSError as exc:
                # 当前项目的对话落不了盘就不能切——切过去历史就丢了。
                # （PermissionError 也是 OSError，原来的语义就是在这里拦住。）
                self._app._set_status(f"无法切换项目：{exc}")
                return
            self._app._plugin_return = False
            self._app._close_auxiliary_pages()
            self._close_settings_page()
            self._app._end_session_hooks_for_switch()
            self._app.session_runs.park()
            self._app._session_hooks_started = False
        self._app.project = project
        workspace = getattr(self._app, "file_workspace", None)
        if workspace is not None:
            workspace.sync_context()
        self._app.project_registry.add(project)
        # 选中/切换项目默认不再替用户在左侧空间树里自动展开，保持侧栏原有的折叠态；
        # 只有显式传入 `reveal_in_sidebar=True` 时才展开并持久化。
        if changed and reveal_in_sidebar:
            navigation = getattr(self._app, "sidebar_navigation", None)
            if navigation is not None:
                navigation.collapsed_projects.discard(project)
                navigation.expanded.add(project)
                navigation.save_expanded()
        self._app._settings.setValue("chat/project_unselected", self._app.selected_project is None)
        self._app.goal_text = str(self._app._settings.value(self._app._goal_key(project), ""))
        if not for_session:
            if silent or not changed:
                self._refresh_projects()
        elif getattr(self._app, "sidebar_navigation", None) is None:
            if self._app.project_registry.persist(sync=False):
                QTimer.singleShot(0, self._app._settings.sync)
        self._sync_workspace_picker()
        self._app._refresh_attachments()
        if changed:
            self._app._pending_team_messages.clear()
            # 排队消息与乐观引导行属于旧项目/旧会话，换空间时一并作废。
            self._app._pending_prompt_queue.clear()
            self._app._drop_pending_guidance()
            self._app.live_provider = self._app.live_summary_provider = self._app.live_registry = self._app.live_permission = None
            # Reload config + preferences before new_chat(), because new_chat()
            # rebuilds the skill executor from self.providers[self.provider_index].
            # 沿用当前配置时这里显式传 self.config（此刻它还是旧项目的），
            # 不能传 None——那会去加载新项目的 config.yaml，又撞回"不存在"。
            # 「所有工作区统一」档下不许借用上一个工作区的清单，否则统一就成了看运气。
            self._app._model_source_override = (previous_model_source
                                           if origin == "current"
                                           and self._app.model_scope == model_scope.WORKSPACE
                                           else None)
            self._app._load_project_context(config if config is not None else self._app.config)
            if origin == "current":
                # 目标空间没有自己的清单：优先沿用"上次选的模型来自哪份文件"，
                # 而不是刚离开的那个空间——两者常常不是同一份。
                self._app._adopt_remembered_catalogue()
            self._app._rebuild_provider_menu()
            self._app._restore_preferences(refresh_ring=not for_session)
            if for_session:
                self._prepare_for_session_switch()
            else:
                self._app.new_chat(silent=silent)
            self._app._setup_worktree()
            self._app._setup_subagents()
            if not silent and restore_view:
                self._restore_project_view()
                if not getattr(self._app, "_project_restore_done", True):
                    self._refresh_projects()
            if self._app.selected_project is None:
                self._app._set_status("")

    def clear_project_selection(self, *, silent=False, reveal_in_sidebar=False, restore_view=True):
        """Leave project chats intact and switch to the separate general workspace.

        `reveal_in_sidebar=False` 给**程序性**恢复用（启动时 `project_unselected`
        的回位、非首页启动的项目回放）：那不是用户手势，不得把「默认工作区」在
        空间树里撑开——否则每次启动都会把它撑开并把记录写回，用户收起也白收
        （2026-11-19 用户录屏坐实）。显式切空间（胶囊选择器等）仍默认展开。
        """
        if self._app.selected_project is None:
            return
        try:
            self._app._general_project.mkdir(parents=True, exist_ok=True)
            if not desktop_panels.preferences_path(self._app._general_project).exists():
                desktop_panels.save_window_preferences(
                    self._app._general_project, replace(self._app.preferences), settings=self._app._settings,
                    appearance=False, changed_fields=())
        except OSError as exc:
            self._app._set_status(f"无法取消项目选择：{exc}")
            return
        self._set_project(self._app._general_project, opened=False, silent=silent,
                          reveal_in_sidebar=reveal_in_sidebar, restore_view=restore_view)

