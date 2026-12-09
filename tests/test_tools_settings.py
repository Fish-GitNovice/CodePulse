"""工具页的分层展示与分组开关必须落到同一份真实偏好配置。"""
from dataclasses import replace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QLineEdit, QListWidget, QPushButton

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.config import project_config_path
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.desktop.settings.desktop_settings_widgets import SettingRow
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS
from codepulse.desktop.settings.desktop_tools_settings import CAPABILITIES
from codepulse.preferences import preferences_from_mapping
from test_desktop_model_settings import qapp, window  # noqa: F401


def open_tools(window):
    window._open_settings_now()
    page = window._settings_dialog
    page.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('tools'))
    QTest.qWait(20)
    return page, window._settings_builder._builtin_tools_section


def test_tools_page_starts_with_capabilities_above_collapsed_advanced(window):
    page, tools = open_tools(window)
    assert set(tools.capabilities) == {key for key, *_ in CAPABILITIES}
    assert all(box.isVisible() for box in tools.capabilities.values())
    assert set(tools.boxes) == set(BUILTIN_TOOLS)
    assert not tools.body.isVisible()
    assert not any(box.isVisible() for box in tools.boxes.values())
    assert not tools.summary.isVisible()
    assert tools.capabilities['git'].mapTo(page, QPoint()).y() < tools.toggle.mapTo(page, QPoint()).y()
    assert page.findChild(QPushButton, 'mcpAddToggle') is None
    titles = [label.text() for label in page.findChildren(QLabel)]
    assert '创建与写入文件' in titles and '修改文件内容' in titles


def test_capability_changes_save_once_and_survive_reopening_without_changing_permissions(window):
    page, tools = open_tools(window)
    permission = window.preferences.permission_mode
    before = set(window.enabled_tools)
    calls = []
    original = page.commit_preferences
    page.commit_preferences = lambda: (calls.append(True), original())[1]
    QTest.mouseClick(tools.capabilities['web'], Qt.MouseButton.LeftButton)
    names = {'web_search', 'web_fetch', 'get_weather'}
    assert len(calls) == 1
    assert set(window.enabled_tools) == before - names
    assert window.preferences.permission_mode == permission
    assert all(not tools.boxes[name].isChecked() for name in names)
    page.reject()
    page, tools = open_tools(window)
    assert tools.capabilities['web'].checkState() == Qt.CheckState.Unchecked
    assert set(window.enabled_tools) == before - names


def test_existing_partial_group_is_preserved_and_can_be_enabled_or_disabled_as_one(window):
    initial = ('read', 'web_search')
    window._apply_settings(replace(window.preferences, enabled_tools=initial))
    page, tools = open_tools(window)
    web = tools.capabilities['web']
    assert web.checkState() == Qt.CheckState.PartiallyChecked
    assert set(window.enabled_tools) == set(initial)
    QTest.mouseClick(web, Qt.MouseButton.LeftButton)
    assert {'web_search', 'web_fetch', 'get_weather'} <= window.enabled_tools
    assert web.checkState() == Qt.CheckState.Checked
    QTest.mouseClick(web, Qt.MouseButton.LeftButton)
    assert window.enabled_tools == {'read'}
    assert tools.boxes['read'].isChecked() and not tools.boxes['read'].isEnabled()
    # 即使程序尝试取消最后一项，也不能保存成空工具集。
    tools.boxes['read'].setChecked(False)
    assert tools.boxes['read'].isChecked() and window.enabled_tools == {'read'}


def test_advanced_changes_sync_capability_switch_and_preserve_other_settings(window):
    """细项开关即时落盘：能力开关同步中间态，其他设置与项目配置原样不动。

    「恢复默认」卡已按用户要求移除（2026-11-03），工具集想回到推荐配置就
    逐项把开关拨回去；这条测试守住的是改动路径本身不越界写别的设置。
    """
    page, tools = open_tools(window)
    config_path = project_config_path(window.project)
    configuration = config_path.read_bytes()
    permission = window.preferences.permission_mode
    QTest.mouseClick(tools.toggle, Qt.MouseButton.LeftButton)
    assert tools.body.isVisible()
    tools.boxes['web_fetch'].setChecked(False)
    assert tools.capabilities['web'].checkState() == Qt.CheckState.PartiallyChecked
    assert 'web_fetch' not in window.enabled_tools
    tools.boxes['start_preview'].setChecked(True)
    assert 'start_preview' in window.enabled_tools
    assert 'start_preview' in preferences_from_mapping(
        {'enabled_tools': list(window.preferences.enabled_tools)}, 1).enabled_tools
    assert window.preferences.permission_mode == permission
    assert config_path.read_bytes() == configuration


def test_failed_group_save_restores_both_views(window, monkeypatch):
    page, tools = open_tools(window)
    before = dict(tools.states)
    monkeypatch.setattr(page, 'commit_preferences', lambda: False)
    QTest.mouseClick(tools.capabilities['web'], Qt.MouseButton.LeftButton)
    assert tools.states == before
    assert tools.capabilities['web'].checkState() == Qt.CheckState.Checked
    assert all(tools.boxes[name].isChecked() for name in ('web_search', 'web_fetch', 'get_weather'))
    assert set(window.enabled_tools) == {name for name, checked in before.items() if checked}


def test_search_reveals_advanced_results_and_restores_the_users_expansion_choice(window):
    page, tools = open_tools(window)
    search = page.findChild(QLineEdit, 'settingsSearch')
    search.setText('run')
    assert tools.body.isVisible()
    visible = [row for row in page.findChildren(SettingRow) if row.isVisible()]
    assert len(visible) == 1 and visible[0].control.objectName() == 'settingsTool_run'
    search.clear()
    assert not tools.body.isVisible()
    tools.toggle.click()
    search.setText('web_fetch')
    assert tools.body.isVisible() and tools.boxes['web_fetch'].isVisible()
    search.clear()
    assert tools.body.isVisible()
    search.setText('no-such-tools-setting')
    assert not any(row.isVisible() for row in page.findChildren(SettingRow))
    search.clear()
    assert tools.toggle.isVisible() and tools.body.isVisible()


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
def test_tools_controls_fit_narrow_settings_and_mcp_refresh_keeps_page_order(window, mode):
    window.apply_theme(mode)
    window.resize(940, 640)
    page, tools = open_tools(window)
    tools.toggle.click()
    QTest.qWait(30)
    for row in page.findChildren(SettingRow):
        if row.isVisible():
            assert row.control.geometry().right() <= row.width()
    page.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('mcp'))
    QTest.qWait(20)
    mcp = window._settings_builder._mcp_tools_section
    mcp.refresh()
    QTest.qWait(20)
    add = page.findChild(QPushButton, 'mcpAddToggle')
    assert add is not None and add.isVisible()
    page.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('tools'))
    QTest.qWait(20)
    assert tools.body.isVisible()
    search = page.findChild(QLineEdit, 'settingsSearch')
    search.setText('run')
    mcp.refresh()
    visible = [row for row in page.findChildren(SettingRow) if row.isVisible()]
    assert len(visible) == 1 and visible[0].control.objectName() == 'settingsTool_run'

