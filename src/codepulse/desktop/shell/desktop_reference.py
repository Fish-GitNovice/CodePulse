"""Global navigation and shared top-bar wiring for the desktop workbench."""
from PySide6.QtCore import QTimer
from codepulse.desktop.theme import desktop_theme as theme


class ReferenceChrome:
    def __init__(self, window):
        self.w = window
        self.active = theme.is_dark()
        layout = window.topbar.layout()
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
        settings = w._settings_dialog is not None
        embedded_settings = settings and not w._settings_dialog.isWindow()
        automation = getattr(w, '_automation_active', False)
        plugins = getattr(w, '_plugins_active', False)
        plugin_config = settings and bool(getattr(w._settings_dialog, '_plugin_id', None))
        w.side_toggle.setChecked(w.navigation_sidebar.isHidden())
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation:
            navigation.settings_destination.setChecked(settings and not plugin_config)
        w.conversation_header.setVisible(not (embedded_settings or automation or plugins))
        w.destination_title.setVisible(embedded_settings or automation or plugins)
        w.destination_title.setText("插件 / 透明主题" if plugin_config else
                                   "设置" if embedded_settings else
                                   "定时任务" if automation else "插件")
        if hasattr(w, 'schedules_button'):
            w.schedules_button.setChecked(automation)
        if hasattr(w, 'plugins_button'):
            w.plugins_button.setChecked(plugins or plugin_config)
        w.file_workspace.toggle_button.setText('')
        count = len(w.file_workspace.paths)
        w.file_workspace.toggle_button.setAccessibleDescription(f'右侧栏，已打开 {count} 个文件')
        w.file_workspace.toggle_button.setEnabled(not (embedded_settings or automation or plugins))
        # 面板打开时顶栏那枚开关让位给面板自己的标题栏按钮。
        w.file_workspace.sync_toggle_visibility()
