"""Built-in plugin management and navigation; no third-party code loading."""
from dataclasses import dataclass, replace

from PySide6.QtCore import QSignalBlocker, QTimer
from PySide6.QtWidgets import QVBoxLayout, QWidget

from codepulse.desktop.settings.desktop_plugin_catalog import PluginCatalog
from codepulse.desktop.theme.desktop_scaling import hold_typography, mark_deferred_typography, sync_deferred_typography_on_show


@dataclass(frozen=True)
class BuiltinPlugin:
    key: str
    title: str
    description: str
    action: str


BUILTIN_PLUGINS = (
    BuiltinPlugin('transparent-theme', '透明主题',
                  '动态壁纸、玻璃质感与启动动画。', '配置主题'),
)


class PluginsPage(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.host = window
        self.setObjectName('pluginsPage')
        self._skip_next_show_refresh = True
        with hold_typography(self, fonts=False):
            outer = QVBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)
            self.catalog = PluginCatalog(BUILTIN_PLUGINS, self.configure, self.toggle, self)
            outer.addWidget(self.catalog)
            self.controls = self.catalog.controls
            self.error = self.catalog.error
            self.timer = QTimer(self)
            self.timer.setInterval(1000)
            self.timer.timeout.connect(self.refresh)
            self.refresh()
        mark_deferred_typography(self)

    def showEvent(self, event):
        super().showEvent(event)
        sync_deferred_typography_on_show(self)
        if self._skip_next_show_refresh:
            self._skip_next_show_refresh = False
        else:
            self.refresh()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        self._skip_next_show_refresh = False
        super().hideEvent(event)

    def refresh(self):
        states = {}
        for key, (switch, status, action) in self.controls.items():
            enabled = self.host.preferences.wallpaper_effects_enabled
            with QSignalBlocker(switch):
                switch.setChecked(enabled)
            states[key] = enabled
            status.setText('已启用' if enabled else '已关闭')
        self.catalog.sync(states)

    def toggle(self, key, enabled):
        self.error.hide()
        if key == 'transparent-theme':
            self.host._apply_settings(replace(self.host.preferences, wallpaper_effects_enabled=enabled),
                                      changed_fields={'wallpaper_effects_enabled'}, announce=False)
            self.refresh()
            if self.host.preferences.wallpaper_effects_enabled != enabled:
                self.error.setText(self.host.status.text())
                self.error.show()
            return

    def configure(self, key):
        if key == 'transparent-theme':
            open_theme_configuration(self.host)


def close_plugins(window):
    window._plugins_active = False
    if window.main_stack.currentWidget() is getattr(window, '_plugins_page', None):
        window.main_stack.setCurrentWidget(window.chat_panel)


def open_plugins(window):
    window._plugin_return = False
    window._close_settings_page()
    from codepulse.desktop.automation.desktop_automation import close_automation
    close_automation(window)
    page = getattr(window, '_plugins_page', None)
    newly_created = page is None
    if newly_created:
        with hold_typography():
            page = PluginsPage(window)
            window._plugins_page = page
            window.main_stack.addWidget(page)
    window._plugins_active = True
    window.main_stack.setCurrentWidget(page)
    if not newly_created:
        page.refresh()
    window.file_workspace.sync_visibility()
    window.reference_chrome.sync()


def open_theme_configuration(window):
    window._plugin_return = False
    window._close_settings_page()
    close_plugins(window)
    window._pending_plugin_config = 'transparent-theme'
    window._open_settings_now()
