"""Completed provider edits persist to disk and runtime without a Save action."""
from dataclasses import replace

import yaml
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from codepulse.config import load, project_config_path, save_providers
from test_desktop_models import build_page, fill_custom_editor, provider
from test_desktop_model_settings import qapp, window, open_models_page  # noqa: F401


def test_opening_and_browsing_editor_does_not_write_config(qapp, window):
    path = project_config_path(window.project)
    before = path.read_bytes(), path.stat().st_mtime_ns
    _, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    buttons = {button.text() for button in editor.panel.findChildren(QPushButton)}
    assert not buttons.intersection({'保存', '取消', '创建提供商'})
    editor._reveal_key.click()
    editor._toggle_advanced()
    editor._model.setCurrentText('deepseek-reasoner')
    QTest.qWait(650)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert not page.providers_changed()


def test_text_edit_saves_after_pause_and_focus_completion(qapp, window):
    _, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    path = project_config_path(window.project)
    before = path.read_bytes()
    editor._api_key.selectAll()
    QTest.keyClicks(editor._api_key, 'new-offline-key')
    assert path.read_bytes() == before
    QTest.qWait(650)
    assert load(path).providers[0].api_key == 'new-offline-key'
    assert window.providers[0].api_key == 'new-offline-key'
    assert page._editor is editor
    editor._api_key.setText('another-offline-key')
    editor._api_key.editingFinished.emit()
    assert load(path).providers[0].api_key == 'another-offline-key'
    written = path.stat().st_mtime_ns
    QTest.qWait(650)
    assert path.stat().st_mtime_ns == written


def test_add_remove_and_readd_persist_without_duplicates(qapp, window):
    _, page = open_models_page(window)
    page._add()
    editor = fill_custom_editor(page)
    path = project_config_path(window.project)
    identity = page.providers()[1].name
    for model in ('second', 'third'):
        editor._model.setCurrentText(model)
        editor._add_model()
    assert [cfg.model for cfg in load(path).providers] == [
        'deepseek-chat', 'added-model', 'second', 'third']
    editor._remove_model('added-model')
    editor._remove_model('second')
    assert [cfg.model for cfg in window.providers] == ['deepseek-chat', 'third']
    editor._remove_model('third')
    assert [cfg.model for cfg in load(path).providers] == ['deepseek-chat']
    assert page._editor is editor
    editor._model.setCurrentText('added-model')
    editor._add_model()
    assert [cfg.model for cfg in window.providers] == ['deepseek-chat', 'added-model']
    assert page.providers()[1].name == identity
    assert len({cfg.name for cfg in load(path).providers}) == 2
    assert window.provider_menu.count() == 2


def test_advanced_changes_preserve_per_model_values_and_environment_key(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv('CODEPULSE_AUTO_KEY', 'offline-secret')
    first = provider('gateway', 'deepseek-flash', connection_id='gateway',
                     provider='deepseek', base_url='https://api.deepseek.com',
                     api_key='${CODEPULSE_AUTO_KEY}', context_window=128000,
                     headers={'X-Route': 'team'}, params={'extra_body': {'route': 'a'}})
    second = replace(first, name='gateway-2', model='deepseek-v4-pro', context_window=256000,
                     params={'extra_body': {'route': 'b'}})
    path = save_providers(tmp_path, [first, second])
    page = build_page(tmp_path, load(path).providers)
    writes = []
    def persist():
        writes.append(save_providers(tmp_path, page.providers()))
        page.mark_saved()
        return True
    page._notify = persist
    page._edit(0)
    editor = page._editor
    editor._thinking.setCurrentIndex(1)
    QTest.qWait(20)
    editor._timeout.setValue(90)
    QTest.qWait(20)
    editor._auto_capabilities.setChecked(False)
    editor._capability_boxes['vision'].setChecked(True)
    QTest.qWait(20)
    configs = load(path).providers
    assert [cfg.context_window for cfg in configs] == [128000, 256000]
    assert [cfg.params for cfg in configs] == [first.params, second.params]
    assert all(cfg.timeout == 90 and cfg.thinking is True for cfg in configs)
    assert all(cfg.capabilities_explicit and 'vision' in cfg.capabilities for cfg in configs)
    assert all(raw['api_key'] == '${CODEPULSE_AUTO_KEY}'
               for raw in yaml.safe_load(path.read_text(encoding='utf-8'))['providers'])
    assert len(writes) == 3 and not page.providers_changed()


def test_invalid_edit_keeps_disk_and_runtime_then_corrected_edit_saves(qapp, window):
    _, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    path = project_config_path(window.project)
    before = path.read_bytes()
    editor._base_url.setText('invalid-url')
    editor._base_url.editingFinished.emit()
    assert path.read_bytes() == before
    assert window.providers[0].base_url == 'https://api.deepseek.com'
    assert '尚未保存' in editor._status.text()
    editor._base_url.setText('https://proxy.example/v1')
    editor._base_url.editingFinished.emit()
    assert load(path).providers[0].base_url == 'https://proxy.example/v1'
    assert window.providers[0].base_url == 'https://proxy.example/v1'
    assert editor._status.text() == ''


def test_closing_settings_flushes_pending_text_without_waiting(qapp, window):
    dialog, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    editor._api_key.setText('close-before-timer-key')
    dialog.reject()
    assert window._settings_dialog is None
    assert load(project_config_path(window.project)).providers[0].api_key == 'close-before-timer-key'
    assert not editor._autosave.isActive()


def test_failed_autosave_preserves_input_and_retries_on_return(qapp, window, monkeypatch):
    from codepulse import desktop_glass
    dialog, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    path = project_config_path(window.project)
    before = path.read_bytes()
    real_save = desktop_glass.save_providers
    def fail(*args, **kwargs):
        raise PermissionError('file is read-only')
    monkeypatch.setattr(desktop_glass, 'save_providers', fail)
    editor._api_key.setText('retry-offline-key')
    editor._api_key.editingFinished.emit()
    dialog.reject()
    assert window._settings_dialog is dialog and page._editor is editor
    assert editor._api_key.text() == 'retry-offline-key'
    assert path.read_bytes() == before
    assert '保存失败' in editor._status.text()
    monkeypatch.setattr(desktop_glass, 'save_providers', real_save)
    editor._on_cancel()
    assert page._editor is None
    assert load(path).providers[0].api_key == 'retry-offline-key'
    assert window.providers[0].api_key == 'retry-offline-key'


def test_last_model_cannot_be_removed(qapp, window):
    _, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    path = project_config_path(window.project)
    before = path.read_bytes()
    editor._remove_model('deepseek-chat')
    assert editor._selected_models == ['deepseek-chat']
    assert path.read_bytes() == before
    assert '至少' in editor._status.text()
