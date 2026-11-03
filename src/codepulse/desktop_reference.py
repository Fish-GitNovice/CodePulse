"""Global navigation and shared top-bar wiring for the desktop workbench."""
from PySide6.QtCore import QTimer
from . import desktop_theme as theme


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
            from .desktop_aether import refresh_navigation
            refresh_navigation(navigation)
        self.sync()

    def sync(self):
        w = self.w
        settings = w._settings_dialog is not None
        embedded_settings = settings and not w._settings_dialog.isWindow()
        automation = getattr(w, '_automation_active', False)
        w.side_toggle.setChecked(w.navigation_sidebar.isHidden())
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation:
            navigation.settings_destination.setChecked(settings)
        w.conversation_header.setVisible(not (embedded_settings or automation))
        w.destination_title.setVisible(embedded_settings or automation)
        w.destination_title.setText("设置" if embedded_settings else "定时任务")
        if hasattr(w, 'schedules_button'):
            w.schedules_button.setChecked(automation)
        w.file_workspace.toggle_button.setText('')
        count = len(w.file_workspace.paths)
        w.file_workspace.toggle_button.setAccessibleDescription(f'右侧栏，已打开 {count} 个文件')
        w.file_workspace.toggle_button.setEnabled(not (embedded_settings or automation))
        # 面板打开时顶栏那枚开关让位给面板自己的标题栏按钮。
        w.file_workspace.sync_toggle_visibility()
