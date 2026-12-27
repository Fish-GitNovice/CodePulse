"""Plugin catalog, independent scheduling, and migration of the retired gate."""
from dataclasses import replace

import pytest
from PySide6.QtWidgets import QPushButton, QWidget

from codepulse.desktop.settings.desktop_plugins import installed_plugins, open_theme_configuration
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from test_desktop_redesign import app, settle, window  # noqa: F401


def test_schedules_and_plugins_are_independent_destinations(window, monkeypatch):
    from codepulse.desktop.automation import desktop_automation
    from PySide6.QtCore import QThreadPool
    monkeypatch.setattr(desktop_automation, 'call', lambda *a: {'tasks': [], 'runs': []})
    assert window.plugins_button is not window.schedules_button
    assert window.schedules_button.text() == '定时任务'
    pytest.importorskip('codepulse_transparent_theme')
    assert {plugin.key for plugin in installed_plugins()} == {'transparent-theme', 'provider-quota'}
    window.input.setPlainText('保留草稿')
    window.schedules_button.click()
    settle(window)
    assert window.main_stack.currentWidget() is window._automation_page
    assert window.destination_title.text() == '定时任务'
    assert window.schedules_button.isChecked() and not window.plugins_button.isChecked()
    window.plugins_button.click()
    settle(window)
    page = window._plugins_page
    assert window.main_stack.currentWidget() is page
    assert page.findChild(SettingsSwitch, 'pluginSwitch_schedule') is None
    assert window.plugins_button.isChecked() and not window.schedules_button.isChecked()
    window._set_chat_mode(False)
    assert window.main_stack.currentWidget() is page
    window._show_chat()
    assert window.input.toPlainText() == '保留草稿'
    QThreadPool.globalInstance().waitForDone(3000)


def test_theme_plugin_toggle_configuration_return_and_new_chat(window):
    pytest.importorskip('codepulse_transparent_theme')
    window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=False),
                           changed_fields={'wallpaper_effects_enabled'}, announce=False)
    window._open_plugins()
    page = window._plugins_page
    page.controls['transparent-theme'][0].click()
    settle(window)
    assert window.preferences.wallpaper_effects_enabled
    page.findChild(QPushButton, 'pluginConfigure_transparent-theme').click()
    config = window._settings_dialog
    assert config is not None, window.status.text()
    assert config._plugin_id == 'transparent-theme' and not config.isWindow()
    assert window.main_stack.currentWidget() is config
    assert window.destination_title.text() == '插件 / 透明主题'
    assert window.plugins_button.isChecked() and not window.schedules_button.isChecked()
    assert not window.sidebar_navigation.settings_destination.isChecked()
    config.reject()
    settle(window)
    assert window.main_stack.currentWidget() is page
    window.new_chat()
    settle(window)
    assert window.main_stack.currentWidget() is window.chat_panel
    assert not window._plugins_active and not window.plugins_button.isChecked()
    window._open_settings_now()
    assert window._settings_dialog.findChild(QWidget, 'settingsWallpaperEffects') is None
    assert window._settings_dialog.findChild(QWidget, 'settingsStartupAnimation') is None
    window._settings_dialog.reject()


def test_config_reopen_cannot_be_closed_by_previous_return_timer(window):
    pytest.importorskip('codepulse_transparent_theme')
    open_theme_configuration(window)
    window._settings_dialog.reject()
    open_theme_configuration(window)
    config = window._settings_dialog
    settle(window)
    assert window._settings_dialog is config
    window._show_chat()
    settle(window)
    assert window.main_stack.currentWidget() is window.chat_panel


def test_catalog_search_enabled_filter_and_responsive_reflow(window):
    pytest.importorskip('codepulse_transparent_theme')
    window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=False),
                           changed_fields={'wallpaper_effects_enabled'}, announce=False)
    window._open_plugins()
    window.resize(1440, 900)
    settle(window)
    page = window._plugins_page
    catalog = page.catalog
    card = catalog.cards['transparent-theme']
    assert card.isVisible() and catalog._layout_key[1] == 2
    catalog.search.setText('不存在的插件')
    settle(window)
    assert catalog.empty.isVisible() and catalog.count.text() == '0 个插件'
    assert not card.isVisible()
    catalog.findChild(QPushButton, 'pluginReset').click()
    settle(window)
    assert card.isVisible()
    catalog.enabled_tab.click()
    settle(window)
    assert catalog.empty.isVisible() and not card.isVisible()
    # An enabled plugin appears in the active filter without rebuilding the page.
    window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=True),
                           changed_fields={'wallpaper_effects_enabled'}, announce=False)
    page.refresh()
    settle(window)
    assert card.isVisible() and catalog.enabled_tab.text() == '已启用 1'
    from PySide6.QtCore import QPoint, QRect

    window.resize(940, 640)
    settle(window)
    assert catalog._layout_key[1] == 1
    search_rect = QRect(catalog.search.mapTo(catalog.content, QPoint()), catalog.search.size())
    tabs_rect = QRect(catalog.seg_track.mapTo(catalog.content, QPoint()), catalog.seg_track.size())
    assert not search_rect.intersects(tabs_rect)
    assert catalog.scroll.horizontalScrollBar().maximum() == 0
    assert card.width() <= catalog.scroll.viewport().width()


def test_theme_switch_failed_save_restores_committed_state(window, monkeypatch):
    pytest.importorskip('codepulse_transparent_theme')
    window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=False),
                           changed_fields={'wallpaper_effects_enabled'}, announce=False)
    window._open_plugins()
    page = window._plugins_page
    def fail(*a, **k):
        window._set_status('无法保存主题')
        return False
    monkeypatch.setattr(window, '_apply_settings', fail)
    page.controls['transparent-theme'][0].click()
    settle(window)
    assert not page.controls['transparent-theme'][0].isChecked()
    assert page.error.isVisible() and '无法保存主题' in page.error.text()


def test_scheduler_migrates_old_gate_and_preserves_per_task_pause(tmp_path):
    from apscheduler.schedulers.base import STATE_RUNNING
    from codepulse.automation.server import AutomationService
    service = AutomationService(tmp_path)
    service.start()
    try:
        task = service.dispatch('schedule', tmp_path, {
            'action': 'create', 'name': 'Keep me', 'kind': 'reminder', 'prompt': 'Reminder',
            'trigger': 'interval', 'seconds': 3600, 'timezone': 'Asia/Shanghai'})['task']
        service.dispatch('schedule', tmp_path, {'action': 'pause', 'task_id': task['id']})
    finally:
        service.close()
    marker = tmp_path / 'schedule.disabled'
    marker.touch()
    service = AutomationService(tmp_path)
    service.start()
    try:
        assert service.scheduler.state == STATE_RUNNING and not marker.exists()
        assert service.store.get(task['id'])['state'] == 'paused'
        service.dispatch('schedule', tmp_path, {'action': 'resume', 'task_id': task['id']})
        assert service.store.get(task['id'])['state'] == 'active'
    finally:
        service.close()


@pytest.mark.parametrize('failure', ['', 'unknown', 'timeout'])
def test_legacy_running_service_migration_never_restarts_or_retries(monkeypatch, tmp_path, failure):
    from codepulse.automation import client
    from codepulse.automation.errors import AutomationError
    marker = tmp_path / 'schedule.disabled'
    marker.touch()
    operations = []
    def request(method, *a, **kw):
        operations.append(method)
        if method == 'schedule_plugin':
            assert a[1] == {'enabled': True}
            if failure == 'unknown':
                raise AutomationError('未知自动化操作')
            if failure == 'timeout':
                raise client.AutomationUnavailable('timeout')
        return {'status': 'ok'}
    monkeypatch.setattr(client, 'request', request)
    if failure == 'timeout':
        with pytest.raises(client.AutomationUnavailable):
            client.ensure_service(home=tmp_path)
        assert marker.exists()
    else:
        client.ensure_service(home=tmp_path)
        assert not marker.exists()
    assert operations == ['health', 'schedule_plugin']
