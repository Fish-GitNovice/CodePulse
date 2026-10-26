"""Provider groups keep real model configs, credentials and draft isolation."""
from dataclasses import replace
from threading import Event

import httpx
import pytest
import yaml
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QPushButton, QWidget

from codepulse import desktop_provider_editor as editor_module
from codepulse.config import ConfigError, load, project_config_path, save_providers
from codepulse.llm.catalog import list_provider_models
from codepulse.llm.validator import resolve_context_window
from codepulse.provider_catalog import resolve_capabilities
from test_desktop_models import qapp, build_page, fill_custom_editor, provider  # noqa: F401
from test_desktop_model_settings import window  # noqa: F401


def test_multiple_models_share_one_card_and_survive_save_reload(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._display_name.setText('我的网关')
    editor._model.setCurrentText('second-model')
    editor._add_model()
    editor._accept()
    entries = page.providers()
    assert [cfg.model for cfg in entries] == ['test-model', 'added-model', 'second-model']
    assert entries[1].connection_id == entries[2].connection_id == 'added'
    assert entries[1].display_name == entries[2].display_name == '我的网关'
    assert len({cfg.name for cfg in entries}) == 3
    assert page._list_layout.count() == 2
    path = save_providers(tmp_path, entries)
    reloaded = load(path).providers
    reopened = build_page(tmp_path, reloaded)
    assert reopened._list_layout.count() == 2
    reopened._edit(2)
    assert reopened._editor._selected_models == ['added-model', 'second-model']
    assert reopened._editor._display_name.text() == '我的网关'


def test_edit_preserves_unexposed_and_per_model_options(qapp, tmp_path):
    first = provider('gateway', 'one', connection_id='gateway', display_name='网关',
                     top_p=.8, max_retries=4, headers={'X-Route': 'team'},
                     params={'extra_body': {'route': 'local'}}, context_window=128000)
    second = replace(first, name='gateway-2', model='two', context_window=256000,
                     temperature=.2, params={'extra_body': {'route': 'other'}})
    page = build_page(tmp_path, [first, second])
    page.active_combo.setCurrentIndex(1)
    page._edit(0)
    page._editor._display_name.setText('新名称')
    page._editor._accept()
    updated = page.providers()
    assert updated[0].top_p == .8 and updated[0].max_retries == 4
    assert updated[0].headers == first.headers and updated[0].params == first.params
    assert updated[1].params == second.params
    assert updated[1].context_window == 256000 and updated[1].temperature == .2
    assert page.active_index() == 1
    assert first.display_name == '网关'  # Editing did not mutate the original runtime objects.
    assert page.providers()[0].timeout == page.providers()[1].timeout is None
    assert page.providers()[1].temperature == .2


@pytest.mark.parametrize('preset', ['', 'deepseek'])
def test_editor_uses_automatic_metadata_without_manual_controls(qapp, tmp_path, preset):
    page = build_page(tmp_path, [provider(provider=preset)])
    page._edit(0)
    editor = page._editor
    assert editor.panel.findChild(QWidget, 'modelContextWindow') is None
    assert not editor.panel.findChildren(QCheckBox)
    assert editor.panel.findChild(QPushButton, 'providerDisclosure') is None
    assert not editor._base_group.isHidden()


def test_new_models_resolve_metadata_individually_and_survive_reload(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData('deepseek'))
    editor._api_key.setText('offline-key')
    for model in ('deepseek-flash', 'deepseek-v4-pro'):
        editor._model.setCurrentText(model)
        editor._add_model()
    configs = page.providers()[1:]
    assert [cfg.model for cfg in configs] == ['deepseek-flash', 'deepseek-v4-pro']
    for cfg in configs:
        assert not cfg.capabilities_explicit
        assert cfg.context_window == 1_000_000
        assert cfg.capabilities == resolve_capabilities(cfg.protocol, provider=cfg.provider, model=cfg.model)
        assert resolve_context_window(cfg.context_window, cfg.model, cfg.protocol) == 1_000_000
    assert 'vision' in configs[0].capabilities
    assert 'vision' not in configs[1].capabilities
    path = save_providers(tmp_path, page.providers())
    raw = yaml.safe_load(path.read_text(encoding='utf-8'))['providers'][1:]
    assert all('context_window' not in item and 'capabilities' not in item for item in raw)
    loaded = load(path).providers[1:]
    assert [cfg.capabilities for cfg in loaded] == [cfg.capabilities for cfg in configs]
    assert all(not cfg.capabilities_explicit and cfg.context_window == 1_000_000 for cfg in loaded)


def test_added_model_does_not_inherit_existing_metadata_overrides(qapp, tmp_path):
    original = provider('gateway', 'old-model', connection_id='gateway',
                        context_window=32000, capabilities_explicit=True,
                        capabilities=frozenset({'vision'}))
    page = build_page(tmp_path, [original])
    page._edit(0)
    editor = page._editor
    editor._model.setCurrentText('gpt-4.1-mini')
    editor._add_model()
    old, new = page.providers()
    assert old.context_window == 32000 and old.capabilities_explicit
    assert new.model == 'gpt-4.1-mini' and new.context_window is None
    assert not new.capabilities_explicit
    assert new.capabilities == resolve_capabilities(new.protocol, model=new.model)
    assert resolve_context_window(None, new.model, new.protocol) == 1_000_000


def test_failed_save_keeps_editor_contents_and_previous_model_list(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._notify = lambda: False
    page._add()
    editor = fill_custom_editor(page)
    editor._accept()
    assert page._editor is editor
    assert editor._selected_models == ['added-model']
    assert '保存失败' in editor._status.text()
    assert [cfg.name for cfg in page.providers()] == ['local']
    assert page.active_index() == 0 and not page.providers_changed()


def test_switching_modes_preserves_connection_fields_and_saves_complete_changes(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._display_name.setText('我的网关')
    editor._mode.button(0).click()
    editor._preset.setCurrentIndex(editor._preset.findData('deepseek'))
    editor._api_key.setText('offline-deepseek-key')
    editor._model.setCurrentText('deepseek-v4-pro')
    editor._add_model()
    editor._mode.button(1).click()
    assert editor._id.text() == 'added'
    assert editor._display_name.text() == '我的网关'
    assert editor._api_key.text() == 'offline-key'
    assert editor._selected_models == ['added-model']
    editor._mode.button(0).click()
    assert editor._api_key.text() == 'offline-deepseek-key'
    assert editor._selected_models == ['deepseek-v4-pro']
    QTest.qWait(20)
    assert len(page.providers()) == 2
    assert page.providers()[1].model == 'deepseek-v4-pro'


def test_missing_environment_key_cannot_be_saved(qapp, tmp_path, monkeypatch):
    monkeypatch.delenv('CODEPULSE_MISSING_EDITOR_KEY', raising=False)
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    before = page.providers()
    editor._api_key.setText('${CODEPULSE_MISSING_EDITOR_KEY}')
    editor._accept()
    assert page._editor is editor
    assert page.providers() == before
    assert '未设置' in editor._status.text()


def test_environment_reference_is_not_replaced_by_plaintext_during_edit(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv('CODEPULSE_EDITOR_KEY', 'offline-secret')
    path = project_config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({'providers': [{
        'name': 'gateway', 'protocol': 'openai-compat',
        'api_key': '${CODEPULSE_EDITOR_KEY}', 'model': 'one',
        'base_url': 'https://example.test/v1'}]}), encoding='utf-8')
    page = build_page(tmp_path, load(path).providers)
    page._edit(0)
    assert page._editor._api_key.text() == '${CODEPULSE_EDITOR_KEY}'
    assert page._editor._api_key.echoMode() == page._editor._api_key.EchoMode.Password
    page._editor._display_name.setText('新名称')
    page._editor._accept()
    save_providers(tmp_path, page.providers())
    raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    assert raw['providers'][0]['api_key'] == '${CODEPULSE_EDITOR_KEY}'


def test_key_visibility_toggle_preserves_the_draft_and_cursor(qapp, tmp_path):
    from PySide6.QtWidgets import QLineEdit

    key = 'sk-offline-' + 'x' * 64
    page = build_page(tmp_path, [provider(api_key=key)])
    page._edit(0)
    editor = page._editor
    field, button = editor._api_key, editor._reveal_key
    field.setCursorPosition(12)
    assert field.echoMode() == QLineEdit.EchoMode.Password
    assert field.displayText() != key

    button.click()
    assert field.echoMode() == QLineEdit.EchoMode.Normal
    assert field.displayText() == key and field.text() == key
    assert field.cursorPosition() == 12
    assert button.text() == '隐藏' and button.accessibleName() == '隐藏 API 密钥'
    assert '明文显示' in field.toolTip()

    button.click()
    assert field.echoMode() == QLineEdit.EchoMode.Password
    assert field.text() == key and field.displayText() != key
    assert field.cursorPosition() == 12
    assert button.text() == '显示' and button.accessibleName() == '显示 API 密钥'
    assert '已隐藏' in field.toolTip()
    editor._accept()
    assert page.providers()[0].api_key == key


def test_invalid_replacement_never_overwrites_a_working_config(tmp_path, monkeypatch):
    path = save_providers(tmp_path, [provider()])
    before = path.read_bytes()
    monkeypatch.delenv('CODEPULSE_UNDEFINED_KEY', raising=False)
    with pytest.raises(ConfigError):
        save_providers(tmp_path, [provider(api_key='${CODEPULSE_UNDEFINED_KEY}')])
    assert path.read_bytes() == before


def test_saving_loaded_config_preserves_environment_header_references(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEPULSE_HEADER_TOKEN', 'offline-header-token')
    path = save_providers(tmp_path, [provider(headers={'Authorization': 'Bearer ${CODEPULSE_HEADER_TOKEN}'})])
    configs = load(path).providers
    configs[0].display_name = '新名称'
    save_providers(tmp_path, configs)
    raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    assert raw['providers'][0]['headers']['Authorization'] == 'Bearer ${CODEPULSE_HEADER_TOKEN}'


@pytest.mark.parametrize('identity, endpoint', [
    ('Bad ID', 'https://example.test/v1'), ('gateway', 'sk-this-is-not-a-url')])
def test_custom_validation_rejects_invalid_id_or_endpoint(qapp, tmp_path, identity, endpoint):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page, name=identity)
    before = page.providers()
    editor._base_url.setText(endpoint)
    with pytest.raises(ConfigError):
        editor.collect_all()
    assert page.providers() == before


def test_unknown_model_is_rejected_for_a_catalogued_provider(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._api_key.setText('offline-deepseek-key')
    editor._model.setCurrentText('deepseek-made-up')
    editor._add_model()
    assert editor._selected_models == []
    assert '不在可用列表' in editor._status.text()
    assert editor._model.findText('deepseek-made-up') == -1


def test_model_search_opens_while_typing_and_keeps_complete_query(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._edit(0)
    editor = page._editor
    editor._model.clear()
    editor._model.addItems(['qwen3.8-flash', 'qwen3.10-flash', 'other'])
    editor._model.setCurrentIndex(-1)
    page.host.resize(850, 850)
    page.host.show()
    qapp.processEvents()
    editor._model.lineEdit().setFocus()
    QTest.keyClicks(editor._model.lineEdit(), 'qwen')
    popup = editor._model._choice_popup
    assert popup is not None and popup.isVisible()
    assert editor._model.currentText() == 'qwen'
    assert not editor._model.lineEdit().hasSelectedText()
    assert popup._proxy.query() == 'qwen'
    assert popup.view.model().rowCount() == 2
    assert popup.view.currentIndex().data() == 'qwen3.10-flash'
    QTest.keyClick(editor._model.lineEdit(), Qt.Key.Key_Escape)
    assert editor._model._choice_popup is None
    assert editor._model.currentText() == ''
    page.host.close()


def test_enter_does_not_add_typed_text_to_the_candidate_list(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._api_key.setText('offline-deepseek-key')
    editor._model.setEditText('deepseek-made-up')
    QTest.keyClick(editor._model.lineEdit(), Qt.Key.Key_Return)
    assert editor._selected_models == []
    assert editor._model.findText('deepseek-made-up') == -1
    assert '不在可用列表' in editor._status.text()


def test_saved_model_can_be_restored_after_removal(qapp, tmp_path):
    page = build_page(tmp_path, [provider(provider='deepseek', model='deepseek-chat',
                                          base_url='https://api.deepseek.com'), provider('other')])
    page._edit(0)
    editor = page._editor
    editor._remove_model('deepseek-chat')
    assert editor._selected_models == []
    editor._model.setCurrentText('deepseek-chat')
    editor._add_model()
    assert editor._selected_models == ['deepseek-chat']


def test_preset_pointed_at_a_proxy_still_allows_manual_model_ids(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._base_url.setText('https://gateway.example/v1')
    editor._api_key.setText('offline-gateway-key')
    editor._model.setCurrentText('proxy-model')
    editor._add_model()
    assert editor._selected_models == ['proxy-model']


def test_failed_catalog_fetch_keeps_manual_entry_available(qapp, tmp_path, monkeypatch):
    from codepulse.llm import catalog

    def fail(cfg):
        raise RuntimeError('offline')

    monkeypatch.setattr(catalog, 'list_provider_models', fail)
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._api_key.setText('offline-deepseek-key')
    editor._fetch_models()
    for _ in range(100):
        QTest.qWait(10)
        if editor._fetch_job is None:
            break
    assert editor._catalog_unavailable
    editor._model.setCurrentText('some-other-model')
    editor._add_model()
    assert editor._selected_models == ['some-other-model']


def test_live_catalog_authorises_its_models_even_on_a_custom_endpoint(qapp, tmp_path, monkeypatch):
    from codepulse.llm import catalog
    monkeypatch.setattr(catalog, 'list_provider_models', lambda cfg: ['remote-model'])
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._fetch_models()
    for _ in range(100):
        QTest.qWait(10)
        if editor._fetch_job is None:
            break
    assert editor._catalog_models == {'remote-model'}
    editor._model.setCurrentText('remote-model')
    editor._add_model()
    assert editor._selected_models == ['added-model', 'remote-model']
    editor._model.setCurrentText('remote-made-up')
    editor._add_model()
    assert editor._selected_models == ['added-model', 'remote-model']
    assert '不在可用列表' in editor._status.text()


def test_empty_model_directory_and_duplicate_ids_are_rejected(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page, name='local')
    with pytest.raises(ConfigError, match='已存在'):
        editor.collect_all()
    editor._id.setText('other')
    editor._remove_model('added-model')
    assert editor._models.isHidden()
    with pytest.raises(ConfigError, match='至少'):
        editor.collect_all()


def test_last_group_cannot_be_deleted_and_removing_active_model_keeps_group(qapp, tmp_path):
    entries = [provider('gateway', 'one', connection_id='gateway'),
               provider('gateway-2', 'two', connection_id='gateway')]
    page = build_page(tmp_path, entries)
    hints = []
    page._status_hint = hints.append
    page._delete(0)
    assert len(page.providers()) == 2 and hints
    page.active_combo.setCurrentIndex(1)
    page._edit(0)
    page._editor._remove_model('two')
    page._editor._accept()
    assert page.providers()[page.active_index()].model == 'one'


@pytest.mark.parametrize('protocol, expected_path', [('openai-compat', '/v1/models'),
                                                     ('anthropic', '/v1/models')])
def test_catalog_discovery_uses_real_sdk_list_protocol(monkeypatch, protocol, expected_path):
    import openai
    import anthropic
    if protocol == 'anthropic':
        from anthropic import _base_client
        transport = getattr(_base_client, 'httpx2', httpx)
    else:
        transport = httpx
    requests = []
    def respond(request):
        requests.append(request)
        data = [{'id': 'model-b', 'object': 'model', 'type': 'model', 'display_name': 'B',
                 'created_at': '2025-01-01T00:00:00Z', 'created': 1, 'owned_by': 'local'},
                {'id': 'model-a', 'object': 'model', 'type': 'model', 'display_name': 'A',
                 'created_at': '2025-01-01T00:00:00Z', 'created': 1, 'owned_by': 'local'}]
        return transport.Response(200, json={'object': 'list', 'data': data, 'has_more': False})
    module, name = (anthropic, 'Anthropic') if protocol == 'anthropic' else (openai, 'OpenAI')
    original = getattr(module, name)
    monkeypatch.setattr(module, name, lambda **kwargs: original(
        **kwargs, http_client=transport.Client(transport=transport.MockTransport(respond))))
    cfg = provider(protocol=protocol, headers={'X-Route': 'team'},
                   base_url='https://example.test' if protocol == 'anthropic' else 'https://example.test/v1')
    assert list_provider_models(cfg) == ['model-a', 'model-b']
    assert len(requests) == 1 and requests[0].url.path == expected_path
    assert requests[0].headers['X-Route'] == 'team'
    assert '/messages' not in requests[0].url.path and '/completions' not in requests[0].url.path


def test_fetch_is_async_and_ignores_results_for_changed_connection(qapp, tmp_path, monkeypatch):
    from codepulse.llm import catalog
    entered, released = Event(), Event()
    def fetch(cfg):
        entered.set()
        released.wait(2)
        return ['remote-model']
    monkeypatch.setattr(catalog, 'list_provider_models', fetch)
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._fetch_models()
    job = editor._fetch_job
    try:
        for _ in range(50):
            QTest.qWait(10)
            if entered.is_set():
                break
        assert entered.is_set() and not editor._fetch.isEnabled()
        editor._base_url.setText('https://different.test/v1')
        released.set()
        for _ in range(50):
            QTest.qWait(10)
            if editor._fetch_job is None:
                break
        assert '已改变' in editor._catalog_hint.text()
        assert editor._model.findText('remote-model') == -1
        assert editor._selected_models == ['added-model']
    finally:
        released.set()
        if editor._fetch_job is not None:
            editor._fetch_job.wait(3000)


def test_probe_uses_saved_headers_and_masks_secrets_in_feedback(qapp, tmp_path, monkeypatch):
    from codepulse import desktop_models
    seen = []
    def probe(config):
        seen.append(config)
        return False, '上游认证失败：' + config.api_key
    monkeypatch.setattr(desktop_models, 'probe_provider', probe)
    original = provider(api_key='offline-sensitive-token', headers={'X-Route': 'team'},
                        params={'extra_body': {'route': 'private'}})
    page = build_page(tmp_path, [original])
    page._edit(0)
    editor = page._editor
    editor._probe_model(original.model)
    for _ in range(100):
        QTest.qWait(10)
        if editor._probe is None:
            break
    assert seen and seen[0].headers == original.headers
    assert seen[0].params == original.params
    assert '认证失败' in editor._status.text()
    assert original.api_key not in editor._status.text()
    assert editor._models.findChild(QPushButton, 'providerModelTest').isEnabled()
    assert not page.providers_changed()


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_inline_editor_does_not_clip_controls_in_narrow_settings(qapp, tmp_path, mode):
    from codepulse import desktop_theme as theme
    from codepulse.desktop_settings_style import finish_surface
    theme.set_theme(mode)
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    finish_surface(page.host, sheet=True)
    page.host.setFixedWidth(400)
    page.host.show()
    QApplication.processEvents()
    test_button = editor._models.findChild(QPushButton, 'providerModelTest')
    for field in (editor._id, editor._base_url, editor._protocol, editor._api_key, test_button):
        origin = field.mapTo(editor.panel, field.rect().topLeft())
        assert origin.x() >= 0
        assert origin.x()+field.width() <= editor.panel.width()
    assert editor._mode.button(1).geometry().top() >= editor._mode.button(0).geometry().bottom()
    page.host.close()


def test_inline_save_reloads_runtime_models_and_preserves_other_sections(qapp, window):
    from test_desktop_model_settings import open_models_page
    _, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    editor._model.setCurrentText('deepseek-v4-pro')
    editor._add_model()
    assert page._editor is editor
    assert [cfg.model for cfg in window.providers] == ['deepseek-chat', 'deepseek-v4-pro']
    assert window.provider_menu.count() == 2
    assert page._list_layout.count() == 1
    page.active_combo.setCurrentIndex(1)
    assert window.provider_index == 1
    assert window.provider_menu.text() == 'deepseek-v4-pro'
    assert window.provider_menu.level_text() == 'High'
    raw = yaml.safe_load(project_config_path(window.project).read_text(encoding='utf-8'))
    assert raw['mcp_servers'] == {'echo': {'command': 'echo-server'}}
    assert len(load(project_config_path(window.project)).providers) == 2


def test_rejected_model_never_reaches_the_composer_picker(qapp, window):
    from test_desktop_model_settings import open_models_page
    _, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    editor._model.setCurrentText('deepseek-made-up')
    editor._add_model()
    assert editor._selected_models == ['deepseek-chat']
    editor._accept()
    assert window.provider_menu.count() == 1
    assert window.provider_menu.text() == 'deepseek-chat'


def test_actual_disk_failure_keeps_runtime_and_form_intact(qapp, window, monkeypatch):
    from codepulse import desktop_glass
    path = project_config_path(window.project)
    before = path.read_bytes()
    def fail(*args, **kwargs):
        raise PermissionError('文件不可写')
    monkeypatch.setattr(desktop_glass, 'save_providers', fail)
    from test_desktop_model_settings import open_models_page
    _, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    editor._model.setCurrentText('deepseek-v4-pro')
    editor._add_model()
    editor._accept()
    assert page._editor is editor and '保存失败' in editor._status.text()
    assert editor._selected_models == ['deepseek-chat', 'deepseek-v4-pro']
    assert [cfg.model for cfg in window.providers] == ['deepseek-chat']
    assert page.providers_changed() is False
    assert path.read_bytes() == before


# ── 每个模型都能单独验一次 ──────────────────────────────────

def test_model_rows_offer_their_own_test_action(qapp, tmp_path, monkeypatch):
    """每个模型保留独立测试入口，不再显示底部的重复按钮。"""
    from PySide6.QtWidgets import QPushButton
    from codepulse import desktop_models

    seen = []

    def probe(config):
        seen.append(config.model)
        return True, "连接正常"

    monkeypatch.setattr(desktop_models, 'probe_provider', probe)
    page = build_page(tmp_path, [provider()])
    page._edit(0)
    editor = page._editor
    assert not any(button.text() == '测试连接' for button in editor.panel.findChildren(QPushButton))
    editor._model.setCurrentText('second-model')
    editor._add_model()
    # 重渲染是"先藏旧行、再 deleteLater"，不冲一遍队列会数到上一批的按钮。
    from PySide6.QtCore import QEvent
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    buttons = editor._models.findChildren(QPushButton, 'providerModelTest')
    assert len(buttons) == 2
    buttons[1].click()
    for _ in range(100):
        QTest.qWait(10)
        if editor._probe is None:
            break
    assert seen == ['second-model']
    assert 'second-model' in editor._status.text()
    assert '连接成功' in editor._status.text()
