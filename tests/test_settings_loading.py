"""Settings open without hidden work; lazy pages retain normal save semantics."""
from pathlib import Path
from dataclasses import replace
from unittest.mock import Mock

import pytest
import yaml
from PySide6.QtWidgets import QListWidget, QWidget

from codepulse.media import image_generation as images
from codepulse.config import ConfigError, project_config_path
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from test_desktop_model_settings import qapp, window  # noqa: F401


def test_open_and_general_edits_do_not_read_workflows_or_construct_hidden_pages(window, monkeypatch):
    reads = Mock(side_effect=AssertionError('Opening general settings must not read media configuration'))
    monkeypatch.setattr(images, 'read_mapping', reads)
    before = set(window.enabled_tools)
    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None and window._settings_builder._models_page is None
    assert dialog.findChild(QWidget, 'comfyuiImageSettings') is None
    assert dialog.findChild(QWidget, 'settingsTool_read') is None
    switch = dialog.findChild(SettingsSwitch, 'settingsUsage')
    switch.setChecked(not switch.isChecked())
    assert set(window.enabled_tools) == before
    reads.assert_not_called()
    dialog.reject()
    window._open_settings_now()
    reads.assert_not_called()


def test_models_share_one_parse_and_revisits_reuse_the_existing_widgets(window, monkeypatch):
    path = project_config_path(window.project)
    raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    workflow = {'1': {'class_type': 'ExampleNode', 'inputs': {'text': 'sample'}}}
    raw['image_generation'] = {'backend': 'comfyui', 'comfyui': {'workflow': workflow}}
    raw['video_generation'] = {'workflow': workflow}
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    reads = Mock(wraps=images.read_mapping)
    monkeypatch.setattr(images, 'read_mapping', reads)
    window._open_settings_now()
    dialog = window._settings_dialog
    nav = dialog.findChild(QListWidget, 'settingsCategories')
    nav.setCurrentRow(category_row('models'))
    page = window._settings_builder._models_page
    assert page is not None
    assert sum(Path(call.args[0]) == path for call in reads.call_args_list) == 1
    count = reads.call_count
    nav.setCurrentRow(category_row('general'))
    nav.setCurrentRow(category_row('tools'))
    nav.setCurrentRow(category_row('models'))
    assert window._settings_builder._models_page is page
    assert reads.call_count == count


def test_unvisited_tool_state_is_preserved_and_later_materialized(window):
    window._apply_settings(replace(window.preferences, enabled_tools=('read',)))
    window._open_settings_now()
    dialog = window._settings_dialog
    usage = dialog.findChild(SettingsSwitch, 'settingsUsage')
    usage.setChecked(not usage.isChecked())
    assert window.enabled_tools == {'read'}
    dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('tools'))
    read = dialog.findChild(SettingsSwitch, 'settingsTool_read')
    run = dialog.findChild(SettingsSwitch, 'settingsTool_run')
    assert read.isChecked() and not read.isEnabled() and not run.isChecked()
    run.setChecked(True)
    assert window.enabled_tools == {'read', 'run'}


def test_model_reload_never_reuses_the_construction_snapshot(window):
    window._open_settings_now()
    window._settings_dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('models'))
    page = window._settings_builder._models_page
    path = project_config_path(window.project)
    original = yaml.safe_load(path.read_text(encoding='utf-8'))
    for name in ('external-image-first', 'external-image-second'):
        raw = dict(original)
        raw['providers'] = [*original['providers'], {
            'name': name, 'protocol': 'openai-compat', 'model': 'image-model',
            'api_key': 'test-key', 'purpose': 'image',
        }]
        path.write_text(yaml.safe_dump(raw), encoding='utf-8')
        page.replace_from_disk(window.providers, window.provider_index, path)
        assert [cfg.name for cfg in page.providers() if cfg.purpose == 'image'] == [name]


def test_failing_lazy_page_leaves_general_settings_usable_and_can_retry(window, monkeypatch):
    window._open_settings_now()
    dialog = window._settings_dialog
    nav = dialog.findChild(QListWidget, 'settingsCategories')
    original = images.read_mapping
    monkeypatch.setattr(images, 'read_mapping', Mock(side_effect=ConfigError('bad yaml')))
    nav.setCurrentRow(category_row('models'))
    # 模型页建失败要退回「通用设置」，用户仍能改偏好。
    assert window._settings_dialog is dialog and nav.currentRow() == category_row('general')
    assert window._settings_builder._models_page is None
    monkeypatch.setattr(images, 'read_mapping', original)
    nav.setCurrentRow(category_row('models'))
    assert window._settings_builder._models_page is not None
    assert len(dialog.findChildren(QWidget, 'comfyuiImageSettings')) == 1


def test_unchanged_config_notification_does_not_rebuild_models_or_clear_feedback(window, monkeypatch):
    window._open_settings_now()
    window._settings_dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('models'))
    page = window._settings_builder._models_page
    page.comfyui_settings.status.setText('保留连接结果')
    reload_page = Mock(wraps=page.replace_from_disk)
    monkeypatch.setattr(page, 'replace_from_disk', reload_page)
    window._reload_model_config()
    reload_page.assert_not_called()
    assert page.comfyui_settings.status.text() == '保留连接结果'


def test_model_save_can_enable_generation_before_tools_have_been_built(window):
    window._apply_settings(replace(window.preferences, enabled_tools=('read',)))
    window._open_settings_now()
    dialog = window._settings_dialog
    nav = dialog.findChild(QListWidget, 'settingsCategories')
    nav.setCurrentRow(category_row('models'))
    page = window._settings_builder._models_page
    # A successful model save automatically enables its generation tool.
    page._draft[0] = replace(page._draft[0], display_name='Renamed connection')
    assert page._notify() is True
    assert 'generate_image' in window.enabled_tools
    assert dialog.findChild(QWidget, 'settingsTool_generate_image') is None
    nav.setCurrentRow(category_row('tools'))
    assert dialog.findChild(SettingsSwitch, 'settingsTool_generate_image').isChecked()


def test_new_snapshot_observes_external_file_changes_and_mapping_reads_are_safe(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    path.write_text('value: old\n', encoding='utf-8')
    snapshot = images.MappingSnapshot()
    assert snapshot(path) == {'value': 'old'}
    path.write_text('value: new\n', encoding='utf-8')
    assert images.read_mapping(path) == images.MappingSnapshot()(path) == {'value': 'new'}
    snapshot.clear()
    assert snapshot(path) == {'value': 'new'}
    path.write_text('danger: !!python/object/apply:builtins.print [not allowed]\n', encoding='utf-8')
    with pytest.raises(ConfigError):
        images.read_mapping(path)
    monkeypatch.delattr(yaml, 'CSafeLoader', raising=False)
    with pytest.raises(ConfigError):
        images.read_mapping(path)


def test_model_reload_refreshes_video_settings_too(window):
    """整页重载必须连视频段一起刷新。

    以前 `replace_from_disk` 只重载图片段：文件被别的写入者改过之后，视频面板
    还停在旧地址与旧工作流上，用户看到"配置改了但面板没变"，保存时再把旧值
    写回去。
    """
    window._open_settings_now()
    window._settings_dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('models'))
    page = window._settings_builder._models_page
    path = project_config_path(window.project)
    original = yaml.safe_load(path.read_text(encoding='utf-8'))
    for text, address in (('first', 'http://video-a.invalid'), ('second', 'http://video-b.invalid')):
        workflow = {'1': {'class_type': 'ExampleNode', 'inputs': {'text': text}}}
        raw = dict(original)
        raw['video_generation'] = {'workflow': workflow, 'base_url': address}
        path.write_text(yaml.safe_dump(raw), encoding='utf-8')
        page.replace_from_disk(window.providers, window.provider_index, path)
        assert page.video_defaults['workflow'] == workflow
        assert page.video_settings.server.text() == address
