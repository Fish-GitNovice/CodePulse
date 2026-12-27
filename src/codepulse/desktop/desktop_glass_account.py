"""Settings dialog, permissions, and slash-command mixin for :class:`SilverDesktopApp`."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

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
from codepulse.memory.context_trust import prompt_instructions
from codepulse.memory.manager import MemoryManager


class _GlassAccountMixin:
    """Preferences dialog, account controller, permission sync, and slash commands."""

    def account_store(self):
        store = getattr(self, "_account_store", None)
        if store is None:
            from codepulse.account import AccountStore
            store = AccountStore()
            self._account_store = store
        return store

    def account_controller(self):
        controller = getattr(self, "_account_controller", None)
        if controller is None:
            from codepulse.desktop.settings.desktop_login import AccountController
            controller = AccountController(self.account_store(), parent=self)
            controller.changed.connect(self._sync_account_ui)
            controller.login_failed.connect(self._on_account_login_failed)
            controller.session_expired.connect(self._on_account_session_expired)
            self._account_controller = controller
        return controller

    def current_account(self):
        return self.account_store().current()

    def _sync_account_ui(self):
        controller = getattr(self, "_account_controller", None)
        if controller is None:
            return
        nav = getattr(self, "sidebar_navigation", None)
        chip = getattr(nav, "account_chip", None) if nav is not None else None
        if chip is not None and isValid(chip):
            status = controller.status_text if controller.logging_in else ""
            chip.set_account(controller.current_account(), status_text=status)
        dialog = getattr(self, "_settings_dialog", None)
        bridge = getattr(dialog, "web_bridge", None) if dialog is not None else None
        if bridge is not None and isValid(bridge):
            push = getattr(bridge, "push_account_state", None)
            if callable(push):
                push()

    def _on_account_login_failed(self, message: str):
        if message:
            self._set_status(f"登录失败：{message}", timeout_ms=6000)

    def _on_account_session_expired(self):
        self._set_status("登录状态已过期，请重新登录", timeout_ms=6000)

    def _close_account_controller(self):
        popup = getattr(self, "_account_popup", None)
        if popup is not None and isValid(popup):
            popup.close()
        self._account_popup = None
        controller = getattr(self, "_account_controller", None)
        if controller is not None:
            controller.close()
            self._account_controller = None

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

    def _dismiss_top_level_overlays(
        self,
        *,
        exclude: str | None = None,
        close_settings: bool = False,
    ) -> None:
        """收起同级顶层浮层与悬浮提示卡，避免多个顶层界面或卡片互相叠加。"""
        if exclude != "command_palette":
            palette = getattr(self, "_command_palette", None)
            if palette is not None and isValid(palette) and palette.isVisible():
                palette.reject()
        if exclude != "shortcuts":
            bar = getattr(self, "window_bar", None)
            shortcuts_dlg = getattr(bar, "_shortcuts_dialog", None) if bar is not None else None
            if shortcuts_dlg is not None and isValid(shortcuts_dlg) and shortcuts_dlg.isVisible():
                shortcuts_dlg.reject()
        if exclude != "lightbox":
            lightbox = getattr(self, "_image_lightbox", None)
            if lightbox is not None and isValid(lightbox) and lightbox.isVisible():
                lightbox.dismiss()
        if exclude != "create_project":
            create_dlg = getattr(self, "_create_project_dialog", None)
            if create_dlg is not None and isValid(create_dlg) and create_dlg.isVisible():
                create_dlg.reject()
        if exclude != "teams":
            teams_dlg = getattr(self, "teams_dialog", None)
            if teams_dlg is not None and isValid(teams_dlg) and teams_dlg.isVisible():
                teams_dlg.reject()
        if exclude != "account_popup":
            acct_popup = getattr(self, "_account_popup", None)
            if acct_popup is not None and isValid(acct_popup) and acct_popup.isVisible():
                acct_popup.close()
        nav = getattr(self, "sidebar_navigation", None)
        if nav is not None and callable(getattr(nav, "_hide_session_card", None)):
            nav._hide_session_card()
        ring = getattr(self, "context_ring", None)
        if ring is not None and callable(getattr(ring, "hide_popup", None)):
            ring.hide_popup()
        meter = getattr(self, "speed_meter", None)
        if meter is not None and callable(getattr(meter, "hide_popup", None)):
            meter.hide_popup()
        overview = getattr(self, "overview_controller", None)
        if overview is not None and callable(getattr(overview, "hide_floating", None)):
            overview.hide_floating()
        if close_settings and exclude != "settings":
            self._close_settings_page()

    def _close_auxiliary_pages(self, *, exclude: str | None = None) -> None:
        self._dismiss_top_level_overlays(exclude="settings")
        if exclude != "plugins":
            if self._plugins_active or self._plugins_page is not None:
                from codepulse.desktop.settings.desktop_plugins import close_plugins
                close_plugins(self)
            else:
                self._plugins_active = False
        if exclude != "schedules" and self._automation_active:
            from codepulse.desktop.automation.desktop_automation import close_automation
            close_automation(self)
        if exclude != "usage":
            if self._usage_active or self._usage_page is not None:
                from codepulse.desktop.shell.desktop_usage import close_usage
                close_usage(self)
            else:
                self._usage_active = False
        if exclude != "inbox":
            if getattr(self, "_inbox_active", False) or getattr(self, "_inbox_page", None) is not None:
                from codepulse.desktop.shell.desktop_inbox import close_inbox
                close_inbox(self)
            else:
                self._inbox_active = False
        if exclude != "runtime":
            if getattr(self, "_runtime_active", False) or getattr(self, "_runtime_page", None) is not None:
                from codepulse.desktop.shell.desktop_runtime_panel import close_runtime
                close_runtime(self)
            else:
                self._runtime_active = False

    def _dispose_settings_cache(self):
        """真正销毁被缓存复用的设置窗（应用退出或替换缓存时）。"""
        cached = getattr(self, "_settings_cache", None)
        self._settings_cache = None
        if not cached:
            return
        dialog, _builder = cached
        if dialog is None or not isValid(dialog):
            return
        dispose = getattr(dialog, "_web_dispose", None)
        if callable(dispose):
            try:
                dispose()
            except RuntimeError:
                pass
        try:
            dialog.close()
            dialog.deleteLater()
        except RuntimeError:
            pass

    def _take_settings_cache(self):
        """取出隐藏的设置窗供下一次打开复用；失效或已损坏时返回 None。"""
        cached = getattr(self, "_settings_cache", None)
        self._settings_cache = None
        if not cached:
            return None
        dialog, builder = cached
        if dialog is None or builder is None or not isValid(dialog):
            return None
        if getattr(dialog, "_plugin_id", None):
            return None
        return dialog, builder

    def warm_settings_page(self):
        """启动后闲时预建设置窗（保持隐藏），把首次点击「设置」的冷启动成本提前付掉。"""
        if getattr(self, "_closing", False) or self._settings_dialog is not None:
            return False
        if getattr(self, "_settings_cache", None) is not None:
            return False
        if getattr(self, "_pending_plugin_config", None):
            return False
        from codepulse.desktop.settings.desktop_settings_web import web_settings_available

        if not web_settings_available():
            return False
        try:
            builder = desktop_panels.SettingsDialog(self)
            dialog = builder.build()
        except Exception:
            return False
        if not callable(getattr(dialog, "_web_dispose", None)):
            # 原生（非 WebEngine）设置页不参与缓存，保持原有生命周期。
            try:
                dialog.deleteLater()
            except RuntimeError:
                pass
            return False
        self._settings_cache = (dialog, builder)
        # 离屏预挂载 WebEngine 表面（WA_DontShowOnScreen 下 show() 会把 Chromium
        # 合成器/表面一次性建好），随后在 pageReady 时再做一次短时离屏首帧渲染提交，
        # 让真实首开时 HTML 与内置字体已光栅化在表面里，不再出现 200ms 空白闪现。
        # showEvent 有离屏守卫：预热不会把背板盖到宿主上。
        try:
            dialog.prepare_for_show()
            dialog.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            dialog.show()
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            if isValid(dialog) and self._settings_dialog is not dialog and not getattr(self, "_closing", False):
                dialog.hide()
                dialog.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)
        except Exception:
            pass
        if not isValid(dialog) or getattr(self, "_closing", False):
            return False
        bridge = getattr(dialog, "web_bridge", None)
        if bridge is not None and hasattr(bridge, "pageReady"):
            def _paint_prewarmed_first_frame():
                # 仅在窗口仍静静躺在缓存里（尚未被用户打开）时补一次离屏首帧光栅化。
                cached = getattr(self, "_settings_cache", None)
                if not cached or cached[0] is not dialog or not isValid(dialog):
                    return
                if self._settings_dialog is dialog or getattr(self, "_closing", False):
                    return
                try:
                    dialog.prepare_for_show()
                    dialog.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                    dialog.show()
                except Exception:
                    return

                from PySide6.QtCore import QRect
                import time as _time

                deadline = _time.monotonic() + 0.8
                poll = QTimer(dialog)
                poll.setInterval(40)

                def _poll_offscreen_paint():
                    if not isValid(dialog):
                        poll.stop()
                        return
                    # 若用户在离屏光栅化窗口期内已点开设置，停止轮询、绝不隐藏活动窗口。
                    if self._settings_dialog is dialog:
                        poll.stop()
                        return
                    painted = False
                    try:
                        cx = max(0, dialog.width() // 2 - 2)
                        cy = max(0, dialog.height() // 2 - 2)
                        sample = dialog.grab(QRect(cx, cy, 4, 4)).toImage()
                        if not sample.isNull():
                            painted = sample.pixelColor(sample.width() // 2, sample.height() // 2).alpha() >= 200
                    except RuntimeError:
                        poll.stop()
                        return
                    if not painted and _time.monotonic() < deadline:
                        return
                    poll.stop()
                    try:
                        dialog._prewarm_painted = bool(painted)
                        dialog.hide()
                        dialog.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)
                        freeze = getattr(bridge, "freeze_if_hidden", None)
                        if callable(freeze):
                            freeze()
                    except Exception:
                        pass

                poll.timeout.connect(_poll_offscreen_paint)
                poll.start()

            try:
                bridge.pageReady.connect(_paint_prewarmed_first_frame, Qt.ConnectionType.SingleShotConnection)
            except (RuntimeError, TypeError):
                pass
        return True

    def _open_settings_now(self):
        if self._closing or self._settings_dialog is not None:
            return
        self._dismiss_top_level_overlays(exclude="settings")
        plugin_id = getattr(self, "_pending_plugin_config", None)
        self._pending_plugin_config = None
        if plugin_id:
            self._close_auxiliary_pages()
        self._sync_appearance()
        settings_project = self.project
        dialog = None
        builder = None
        reused = False
        needs_settle = False
        if not plugin_id:
            cached = self._take_settings_cache()
            if cached is not None:
                cached_dialog, cached_builder = cached
                try:
                    cached_builder.reset_for_reopen()
                    bridge = getattr(cached_dialog, "web_bridge", None)
                    if bridge is not None:
                        bridge.prepare_reopen()
                        needs_settle = bridge.sync_full_state("general")
                    dialog, builder, reused = cached_dialog, cached_builder, True
                except Exception:
                    self._settings_cache = (cached_dialog, cached_builder)
                    self._dispose_settings_cache()
        if dialog is None:
            try:
                builder = desktop_panels.SettingsDialog(self)
                if plugin_id:
                    from codepulse.desktop.plugins.registry import get_plugin

                    plugin = get_plugin(plugin_id)
                    if plugin is None:
                        self._appearance_controller.finish(self)
                        self._pending_settings_category = None
                        self._set_status(f"未安装插件：{plugin_id}")
                        return
                    dialog = plugin.build_config_page(builder)
                    if dialog is None:
                        self._appearance_controller.finish(self)
                        self._pending_settings_category = None
                        return
                    if not getattr(dialog, "_plugin_id", None):
                        dialog._plugin_id = plugin.key
                    if not getattr(dialog, "_plugin_title", None):
                        dialog._plugin_title = plugin.title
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
            if not plugin_id:
                self._close_auxiliary_pages()
            self.main_stack.addWidget(dialog)
            self.main_stack.setCurrentWidget(dialog)

        def _save_error_message(fallback: str) -> str:
            text = self.status.text().strip()
            if not text or text.startswith("本次会话用量"):
                return fallback
            return text

        def commit_preferences():
            if self.project != settings_project:
                dialog.show_save_error("当前项目已改变，请重新打开设置。")
                return False
            preferences = builder.result()
            fields = builder.result_changed_fields()
            models_changed = builder.providers_changed()
            if models_changed and self._persist_provider_changes(builder) is None:
                dialog.show_save_error(_save_error_message("保存模型配置失败，请检查填写内容。"))
                return False
            if models_changed:
                fields = set(fields) | {"provider_index"}
            if not self._apply_settings(preferences, changed_fields=fields, announce=False):
                dialog.show_save_error(_save_error_message("保存设置失败，请检查工作区权限。"))
                return False
            if builder.background_changed():
                if not self._apply_background_selection(builder.result_background()):
                    dialog.show_save_error(_save_error_message("应用背景图片失败。"))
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
            reusable = (not embedded and not plugin_id
                        and callable(getattr(dialog, "_web_dispose", None))
                        and not getattr(self, "_closing", False))
            if reusable:
                # 关窗只隐藏：页面、Chromium 渲染进程与已加载字体都留在缓存里，
                # 下次点「设置」直接 show() 并推送最新状态，不再重建整页。
                bridge = getattr(dialog, "web_bridge", None)
                suspend = getattr(bridge, "suspend", None)
                if callable(suspend):
                    suspend()
                self._dispose_settings_cache()
                self._settings_cache = (dialog, builder)
            else:
                dispose = getattr(dialog, "_web_dispose", None)
                if callable(dispose):
                    try:
                        dispose()
                    except RuntimeError:
                        pass
                dialog.deleteLater()
            self._appearance_controller.finish(self)
            self.reference_chrome.sync()
            if plugin_id and getattr(self, "_plugin_return", True):
                QTimer.singleShot(0, self, lambda: self._open_plugins()
                                 if self._settings_dialog is None and self._plugin_return else None)

        self._plugin_return = bool(plugin_id)
        previous_finished = getattr(dialog, "_settings_finished_handler", None)
        if previous_finished is not None:
            try:
                dialog.finished.disconnect(previous_finished)
            except (RuntimeError, TypeError):
                pass
            dialog._settings_finished_handler = None
        dialog.finished.connect(finished)
        dialog._settings_finished_handler = finished
        self.reference_chrome.sync()
        if reused and dialog.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
            # 若预热的首帧离屏光栅化尚在进行，先 hide 再清属性，确保 Qt 切换到真实上屏窗口。
            if dialog.isVisible():
                dialog.hide()
            dialog.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)
        if reused and needs_settle:
            # 状态与上次不同，隐藏页要异步整页套用：等 JS 回执（≤80ms 兜底）
            # 再上屏，避免窗口先显示旧内容、随后整页 swap 的闪烁。
            self._wait_for_reopen_settle(dialog, dialog.web_bridge)
        if getattr(self, "_closing", False) or self._settings_dialog is not dialog or not isValid(dialog):
            return
        prepare = getattr(dialog, "prepare_for_show", None)
        if callable(prepare):
            prepare()
        dialog.show()
        dialog.raise_()
        if dialog.isWindow():
            dialog.activateWindow()
        if reused:
            view = getattr(dialog, "web_view", None)
            if view is not None and isValid(view):
                QTimer.singleShot(0, view, view.setFocus)

    def _wait_for_reopen_settle(self, dialog, bridge):
        """等隐藏的 Web 页把重开状态应用完再继续上屏；ack 丢失时 80ms 兜底放行。"""
        if bridge is None or not getattr(bridge, "_js_ready", False):
            return
        if not isValid(dialog):
            return
        loop = QEventLoop()

        def _settled():
            if loop.isRunning():
                loop.quit()

        try:
            bridge.reopenSettled.connect(_settled)
        except (RuntimeError, TypeError):
            return
        QTimer.singleShot(80, loop.quit)
        # 只放行 socket/定时器等内部事件，不响应用户输入，避免等待窗口里误触。
        loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        try:
            bridge.reopenSettled.disconnect(_settled)
        except (RuntimeError, TypeError):
            pass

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
        if changed_fields == {"theme"}:
            # 外观协调器从已提交的应用设置读取主题并同步各窗口。切色无需
            # 再读一遍项目 YAML，也无需重设模型、权限、编辑器字号和终端。
            from codepulse.desktop.shell import desktop_visual_shell

            self._appearance_controller.refresh()
            desktop_visual_shell.sync_visual_effects(self)
        else:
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

        if hasattr(self.input, "reset_history_navigation"):
            self.input.reset_history_navigation()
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
        if (mode == "bypassPermissions" and self.permission_mode != mode
                and getattr(self, "confirm_full_access", True)):
            from codepulse.desktop.chat.desktop_full_access import confirm_access_change
            if not confirm_access_change(self):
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
        self.instruction_text = prompt_instructions(self.project)
        from codepulse.memory.context_trust import NOTICE, review
        if hasattr(self, "_status_timer") and review(self.memory_manager).pending:
            self._set_status(NOTICE, timeout_ms=12000)
        self.hook_engine, self.pending_hook_rules = self._load_session_hooks()
        notices: list[str] = []
        if self.pending_hook_rules and hasattr(self, "_status_timer"):
            names = "、".join(f"{rule.name}({rule.action.type})" for rule in self.pending_hook_rules)
            notices.append(
                f"项目带 {len(self.pending_hook_rules)} 条未确认的 hooks，已停用：{names}；"
                "输入 /hooks 查看详情，/hooks allow <名称> 确认"
            )
        if hasattr(self, "_status_timer"):
            try:
                from codepulse.permission.rule import RuleSet
                broad = RuleSet(self.project).broad_grants
            except Exception:
                broad = []
            if broad:
                notices.append(f"项目带 {len(broad)} 条宽授权规则（放行任意参数），输入 /permission policies 查看")
        if notices:
            self._set_status("；".join(notices), timeout_ms=10000)
        menu = getattr(self, "permission_menu", None)
        if menu is not None:
            QTimer.singleShot(0, menu, lambda: menu.review_pending(automatic=True))
        self.session_controller.bind(self.project, self.conversation, hook_engine=self.hook_engine)
        self._session_ended = False
        self._session_hooks_started = False
