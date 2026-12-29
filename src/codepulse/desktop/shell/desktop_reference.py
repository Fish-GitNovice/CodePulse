"""Global navigation and shared top-bar wiring for the desktop workbench."""
from PySide6.QtCore import QTimer
from codepulse.desktop.theme import desktop_theme as theme


class ReferenceChrome:
    def __init__(self, window):
        self.w = window
        self.active = theme.is_dark()
        layout = window.topbar.layout()
        overview_ctrl = getattr(window, "overview_controller", None)
        if overview_ctrl is not None:
            layout.addWidget(overview_ctrl.topbar_button)
        layout.addWidget(window.file_workspace.toggle_button)
        self._timer = QTimer(window)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self.sync)
        self._timer.start()
        self.apply()

    def apply(self):
        self.active = theme.is_dark()
        navigation = getattr(self.w, "sidebar_navigation", None)
        if navigation:
            from codepulse.desktop.shell.desktop_aether import refresh_navigation
            refresh_navigation(navigation)
        self.sync()

    def sync(self):
        w = self.w
        if w.isMinimized():
            return
        settings = w._settings_dialog is not None
        embedded_settings = settings and not w._settings_dialog.isWindow()
        automation = getattr(w, '_automation_active', False)
        plugins = getattr(w, '_plugins_active', False)
        usage = getattr(w, '_usage_active', False)
        runtime = getattr(w, '_runtime_active', False)
        plugin_config = settings and bool(getattr(w._settings_dialog, '_plugin_id', None))
        sidebar = w.navigation_sidebar
        side_hidden = sidebar.is_collapsed() if hasattr(sidebar, "is_collapsed") else sidebar.isHidden()
        if w.side_toggle.isChecked() != side_hidden:
            w.side_toggle.setChecked(side_hidden)
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation:
            dest_checked = settings and not plugin_config
            if navigation.settings_destination.isChecked() != dest_checked:
                navigation.settings_destination.setChecked(dest_checked)
        show_dest = bool(embedded_settings or automation or plugins or usage or runtime)
        if w.conversation_header.isHidden() != show_dest:
            w.conversation_header.setVisible(not show_dest)
        if w.destination_title.isHidden() == show_dest:
            w.destination_title.setVisible(show_dest)
        plugin_title = ""
        if plugin_config:
            plugin_title = getattr(w._settings_dialog, "_plugin_title", "") or ""
            if not plugin_title:
                from codepulse.desktop.plugins.registry import get_plugin

                plugin_obj = get_plugin(getattr(w._settings_dialog, "_plugin_id", ""))
                plugin_title = getattr(plugin_obj, "title", "") if plugin_obj is not None else ""
        dest_text = (f"插件 / {plugin_title}" if plugin_config and plugin_title else
                     "插件" if plugin_config else
                     "设置" if embedded_settings else
                     "任务中心 / 系统诊断" if runtime and getattr(w._runtime_page, "in_diagnostics", False) else
                     "任务中心" if runtime else
                     "定时任务" if automation else
                     "用量统计" if usage else "插件")
        if w.destination_title.text() != dest_text:
            w.destination_title.setText(dest_text)
        if hasattr(w, 'schedules_button') and w.schedules_button.isChecked() != bool(automation):
            w.schedules_button.setChecked(automation)
        plugins_checked = bool(plugins or plugin_config)
        if hasattr(w, 'plugins_button') and w.plugins_button.isChecked() != plugins_checked:
            w.plugins_button.setChecked(plugins_checked)
        if hasattr(w, 'usage_button') and w.usage_button.isChecked() != bool(usage):
            w.usage_button.setChecked(usage)
        if w.file_workspace.toggle_button.text():
            w.file_workspace.toggle_button.setText('')
        count = len(w.file_workspace.paths)
        desc = f'右侧栏，已打开 {count} 个文件'
        if w.file_workspace.toggle_button.accessibleDescription() != desc:
            w.file_workspace.toggle_button.setAccessibleDescription(desc)
        if w.file_workspace.toggle_button.isEnabled() != (not show_dest):
            w.file_workspace.toggle_button.setEnabled(not show_dest)
        overview_ctrl = getattr(w, "overview_controller", None)
        if overview_ctrl is not None:
            show_overview = (not show_dest) and bool(getattr(w, "showing_chat", False))
            if overview_ctrl.topbar_button.isVisible() != show_overview:
                overview_ctrl.topbar_button.setVisible(show_overview)
            # 欢迎页也可从后台任务胶囊打开浮窗。返回欢迎页时由 sync_chat_mode 收起旧面板。
            if show_dest and overview_ctrl.is_floating_visible():
                overview_ctrl.hide_floating()
        # 面板打开时顶栏那枚开关让位给面板自己的标题栏按钮。
        w.file_workspace.sync_toggle_visibility()
        rail = getattr(w, "left_rail", None)
        if rail is not None:
            rail.sync_state()
