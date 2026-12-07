"""Account lifecycle, settings dialog, permissions, and slash-command mixin for :class:`SilverDesktopApp`."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from codepulse import history as prompt_history
from codepulse.desktop.chat.desktop_commands import completion_candidates, run_command
from codepulse.desktop.chat.desktop_model_selection import model_key
from codepulse.desktop.chat.desktop_permissions import (
    PERMISSION_CHOICES,
    PERMISSION_SHORT_TITLES,
    desktop_permission_mode,
    legacy_permission_notice,
)
from codepulse.desktop.shell import desktop_panels
from codepulse.memory.instructions import load_instructions
from codepulse.memory.manager import MemoryManager


class _GlassAccountMixin:
    """Account session switching, preferences dialog, permission sync, and slash commands."""

    def account_store(self):
        return self._account_store

    def current_account(self):
        if getattr(self, "_account_reauth_required", False):
            return None
        store = self._account_store
        return store.current() if store is not None else None

    def sign_in(self):
        store = self._account_store
        if store is None:
            self._set_status("当前没有账号层，无法登录", timeout_ms=2600)
            return
        from codepulse.desktop.settings.desktop_login import BrowserLogin

        login = self._browser_login
        if login is None:
            login = BrowserLogin(store, self)
            login.status.connect(lambda text: self._set_status(text, timeout_ms=5200))
            login.failed.connect(lambda text: self._set_status(text, timeout_ms=8000))
            login.changed.connect(self._sync_browser_login)
            login.succeeded.connect(self._finish_browser_login)
            self._browser_login = login
        login.start()

    def _sync_browser_login(self):
        login = self._browser_login
        self.sidebar_navigation.account_chip.set_login_pending(login is not None and login.running)

    def _on_account_session_changed(self, session):
        self._account_reauth_required = False
        self.sidebar_navigation.account_chip.set_state(session.account if session is not None else None)

    def _on_account_session_expired(self):
        self._account_reauth_required = True
        self._pending_login_account = None
        timer = self._login_switch_timer
        if timer is not None:
            timer.stop()
        popup = self.sidebar_navigation.account_chip.popup
        if popup is not None:
            popup.close()
        self.sidebar_navigation.account_chip.set_state(None)
        self._set_status("登录状态已过期，请从账号菜单重新登录。", timeout_ms=8000)

    def _finish_browser_login(self, account):
        self._account_reauth_required = False
        self._pending_login_account = account
        if self._login_switch_is_safe():
            self._apply_pending_login()
            return
        self.sidebar_navigation.account_chip.set_state(account)
        self._set_status("登录成功，当前任务结束后会自动切换账号。", timeout_ms=8000)
        timer = self._login_switch_timer
        if timer is None:
            timer = QTimer(self)
            timer.setInterval(750)
            timer.timeout.connect(self._apply_pending_login)
            self._login_switch_timer = timer
        timer.start()

    def _login_switch_is_safe(self):
        from codepulse.background import background_hub
        return (not self.busy and not any(run.running for run in self.session_runs.runs.values())
                and not background_hub().has_active_tasks()
                and not any(backend.background_active() for backend in self._project_backends.values()))

    def _apply_pending_login(self):
        account = getattr(self, "_pending_login_account", None)
        if account is None or not self._login_switch_is_safe():
            return
        timer = self._login_switch_timer
        if timer is not None:
            timer.stop()
        self._pending_login_account = None
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._relaunch(account)

    def switch_account(self, target):
        store = self._account_store
        if store is None or target is None:
            self._set_status("当前没有账号层，无法切换账号", timeout_ms=2600)
            return
        from codepulse.account import AuthError, describe_error

        try:
            session = store.auth.switch_account(target)
        except AuthError as exc:
            self._set_status(describe_error(exc), timeout_ms=3600)
            return
        self._relaunch(session.account)

    def sign_out(self):
        from codepulse.account import deactivate
        store = self._account_store
        if store is None:
            self._set_status("当前没有账号层，无法退出登录", timeout_ms=2600)
            return
        self._pending_login_account = None
        timer = self._login_switch_timer
        if timer is not None:
            timer.stop()
        store.sign_out()
        deactivate(store.root)
        self._relaunch(None)

    def _relaunch(self, account):
        from codepulse.account import activate, deactivate, seed_guest_config
        from codepulse.desktop import PROJECT_ROOT, desktop_glass

        store = self._account_store
        if store is None:
            self._set_status("当前没有账号层，无法切换账号", timeout_ms=2600)
            return
        app = QApplication.instance()
        previous = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        try:
            self.close()
            if account is None:
                deactivate(store.root)
                seed_guest_config(store.root)
            else:
                activate(account, root=store.root)
            window = desktop_glass.SilverDesktopApp(
                getattr(desktop_glass, "PROJECT_ROOT", PROJECT_ROOT),
                start_on_home=True,
                account_store=store,
            )
            window.show()
            persistence_error = store.auth.persistence_error
            if persistence_error:
                window._set_status(persistence_error, timeout_ms=10000)
        finally:
            app.setQuitOnLastWindowClosed(previous)
        self.deleteLater()

    def open_settings(self, category=None):
        if category is not None:
            if getattr(self._settings_dialog, '_plugin_id', None):
                self._plugin_return = False
                self._close_settings_page()
            if self._settings_dialog is not None:
                self._show_settings_category(category)
                self._settings_dialog.showNormal()
                self._settings_dialog.raise_()
                self._settings_dialog.activateWindow()
                return
            self._pending_settings_category = category
            QTimer.singleShot(0, self, self._open_settings_now)
            return
        if self._settings_dialog is not None:
            self._settings_dialog.close()
            return
        QTimer.singleShot(0, self, self._open_settings_now)

    def _show_settings_category(self, category):
        builder = self._settings_builder
        if builder is None:
            return False
        show = (getattr(builder, "show_named_category", None) if isinstance(category, str)
                else getattr(builder, "show_category", None))
        return bool(show(category)) if callable(show) else False

    def _resume_automation_if_configured(self) -> None:
        if self._closing:
            return
        from codepulse.desktop.automation.desktop_automation import resume_service_if_configured
        resume_service_if_configured(self)

    def _close_auxiliary_pages(self) -> None:
        if self._plugins_active or self._plugins_page is not None:
            from codepulse.desktop.settings.desktop_plugins import close_plugins
            close_plugins(self)
        else:
            self._plugins_active = False
        if self._automation_active:
            from codepulse.desktop.automation.desktop_automation import close_automation
            close_automation(self)

    def _open_settings_now(self):
        if self._closing or self._settings_dialog is not None:
            return
        plugin_id = getattr(self, "_pending_plugin_config", None)
        self._pending_plugin_config = None
        if plugin_id:
            self._close_auxiliary_pages()
        self._sync_appearance()
        settings_project = self.project
        try:
            builder = desktop_panels.SettingsDialog(self)
            if plugin_id == "transparent-theme":
                from codepulse.desktop.settings.desktop_transparent_plugin import build_transparent_page
                dialog = build_transparent_page(builder)
            else:
                dialog = builder.build()
        except Exception as exc:
            self._appearance_controller.finish(self)
            self._pending_settings_category = None
            self._set_status(f"打开设置失败：{type(exc).__name__}: {exc}")
            return
        self._settings_dialog = dialog
        self._settings_builder = builder
        pending = getattr(self, "_pending_settings_category", None)
        self._pending_settings_category = None
        if pending is not None:
            self._show_settings_category(pending)
        self.sidebar_navigation.settings_destination.setChecked(not bool(plugin_id))
        embedded = not dialog.isWindow()
        if embedded:
            self.main_stack.addWidget(dialog)
            self.main_stack.setCurrentWidget(dialog)

        def commit_preferences():
            if self.project != settings_project:
                dialog.show_save_error("当前项目已改变，请重新打开设置。")
                return False
            preferences = builder.result()
            fields = builder.result_changed_fields()
            models_changed = builder.providers_changed()
            if models_changed and self._persist_provider_changes(builder) is None:
                dialog.show_save_error(self.status.text())
                return False
            if models_changed:
                fields = set(fields) | {"provider_index"}
            if not self._apply_settings(preferences, changed_fields=fields, announce=False):
                dialog.show_save_error(self.status.text())
                return False
            if builder.background_changed():
                if not self._apply_background_selection(builder.result_background()):
                    dialog.show_save_error(self.status.text())
                    return False
                self._apply_background_layout(*builder.result_background_layout())
            elif builder.background_layout_changed():
                self._apply_background_layout(*builder.result_background_layout())
            builder.mark_committed(self.preferences)
            return True
        dialog.commit_preferences = commit_preferences

        def finished(result):
            if self._settings_dialog is not dialog:
                return
            stop_preview = getattr(builder, "_stop_preview", None)
            if callable(stop_preview):
                stop_preview()
            self._settings_dialog = None
            self._settings_builder = None
            self.sidebar_navigation.settings_destination.setChecked(False)
            if embedded:
                self.main_stack.setCurrentWidget(self.chat_panel)
                self.main_stack.removeWidget(dialog)
                QTimer.singleShot(0, self, self._layout_stage)
            dialog.deleteLater()
            self._appearance_controller.finish(self)
            self.reference_chrome.sync()
            if plugin_id and getattr(self, "_plugin_return", True):
                QTimer.singleShot(0, self, lambda: self._open_plugins()
                                 if self._settings_dialog is None and self._plugin_return else None)

        self._plugin_return = bool(plugin_id)
        dialog.finished.connect(finished)
        self.reference_chrome.sync()
        dialog.show()
        dialog.raise_()
        if dialog.isWindow():
            dialog.activateWindow()

    def _apply_settings(self, preferences, *, changed_fields=None, announce=True):
        if self.providers and (changed_fields is None or "provider_index" in changed_fields):
            index = min(max(preferences.provider_index, 0), len(self.providers) - 1)
            preferences = replace(preferences, provider_index=index,
                                  provider_key=model_key(self.providers[index]),
                                  provider_source=str(self._model_config_path()))
            if changed_fields is not None:
                changed_fields = set(changed_fields) | {"provider_key", "provider_source"}
        try:
            desktop_panels.save_window_preferences(
                self.project, preferences, settings=self._settings, changed_fields=changed_fields)
        except OSError as exc:
            self._set_status(f"保存设置失败：{exc}")
            return False
        self.preferences = desktop_panels.load_window_preferences(
            self.project, len(self.providers), settings=self._settings, persist=False)
        self._appearance_controller.refresh()
        self._restore_preferences(changed_fields=changed_fields, refresh_appearance=False)
        self._set_status("设置已保存" if announce else "", timeout_ms=3000 if announce else 0)
        return True

    def _permission_changed(self, index):
        mode = self.permission_menu.itemData(index)
        if not mode:
            return
        self.permission_mode = mode
        self._persist_preferences(permission_mode=self.permission_mode)
        if self.busy:
            self._sync_running_permission_mode(mode)
            title = PERMISSION_SHORT_TITLES.get(mode, mode)
            self._set_status(f"已切换到{title}，后续工具调用立即生效", timeout_ms=3200)

    def _sync_running_permission_mode(self, mode):
        if self.plan_mode:
            return
        run = self.session_runs.current()
        if run is not None and run.running:
            runner = run.runner
            if getattr(runner, "plan_mode", False):
                return
            runner.permission_mode = mode
            live = getattr(runner, "live_permission", None)
            if live is not None:
                loop = getattr(runner, "loop", None)
                if loop is not None and loop.is_running() and not loop.is_closed():
                    loop.call_soon_threadsafe(live.set_mode, mode)
                else:
                    live.set_mode(mode)
            return
        live = self.live_permission
        if live is not None and getattr(live, "mode", None) != "plan":
            live.set_mode(mode)

    def _dispatch_command(self, text: str):
        from codepulse.desktop import desktop_glass

        self.prompt_history, changed = prompt_history.append_memory(self.prompt_history, text)
        self.input.history = self.prompt_history
        if changed:
            self._enqueue_persist(prompt_history.save, self.project / ".codepulse", list(self.prompt_history))
        desktop_glass.threading.Thread(
            target=run_command,
            args=(text, self.command_registry, self.command_ui),
            daemon=True,
        ).start()

    def _command_output(self, text, is_error=False, *, suppress_footer=False):
        if not text:
            return
        if not getattr(self, "showing_chat", True):
            self._set_chat_mode(True)
        active = self.transcript.current if self.busy else None
        self.transcript.start_message("assistant", literal=True, suppress_footer=suppress_footer)
        self.transcript.current.append(text.rstrip() + "\n", "error" if is_error else "command")
        if active is not None and not active.literal:
            self.transcript.current = active
        self.transcript.set_busy(self.busy)
        self._schedule_status_reset()

    def _notice(self, text, error=False):
        if not text:
            return
        if error:
            self._command_output(text, is_error=True)
            return
        reply = self.transcript.current
        if reply is not None and reply.role == 'assistant' and not reply.literal:
            reply.add_activity().add_notice(text)
        else:
            self._set_status(text, timeout_ms=6000)

    def _schedule_status_reset(self):
        if not self.busy:
            self._refresh_usage()

    def _command_completions(self, text):
        if self.busy:
            return []
        return completion_candidates(self.command_registry, text)

    def _apply_permission_mode(self, mode):
        notice = legacy_permission_notice(mode)
        if notice:
            self._notice(notice, error=True)
            return False
        mode = desktop_permission_mode(mode)
        if mode == "plan":
            if not self.plan_mode:
                self._toggle_plan_mode()
            return True
        titles = {value: title for title, value, _description, _icon in PERMISSION_CHOICES}
        if mode not in titles:
            return False
        if self.plan_mode:
            self._toggle_plan_mode()
        for index in range(self.permission_menu.count()):
            if self.permission_menu.itemData(index) == mode:
                self.permission_menu.setCurrentIndex(index)
                break
        self.permission_mode = mode
        self._set_status(f"权限模式：{titles[mode]}", timeout_ms=2800)
        return True

    def _resume_from_command(self, arguments):
        return self.conversation_view._resume_from_command(arguments)

    def _reset_session_resources(self):
        self._flush_persistence()
        self.memory_manager = MemoryManager(self.project)
        self.instruction_text = load_instructions(self.project)
        self.hook_engine, self.pending_hook_rules = self._load_session_hooks()
        if self.pending_hook_rules and hasattr(self, "_status_timer"):
            names = "、".join(f"{rule.name}({rule.action.type})" for rule in self.pending_hook_rules)
            self._set_status(
                f"项目带 {len(self.pending_hook_rules)} 条未确认的 hooks，已停用：{names}；"
                "输入 /hooks 查看详情，/hooks allow <名称> 确认", timeout_ms=10000)
        menu = getattr(self, "permission_menu", None)
        if menu is not None:
            QTimer.singleShot(0, menu, lambda: menu.review_pending(automatic=True))
        self.session_controller.bind(self.project, self.conversation, hook_engine=self.hook_engine)
        self._session_ended = False
        self._session_hooks_started = False
