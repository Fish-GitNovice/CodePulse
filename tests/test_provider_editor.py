"""Provider groups keep real model configs, credentials and draft isolation."""
from dataclasses import replace
from threading import Event

import httpx
import pytest
import yaml
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QPushButton, QWidget

from codepulse.desktop.settings import desktop_provider_editor as editor_module
from codepulse.config import ConfigError, load, project_config_path, save_providers
from codepulse.llm.catalog import list_provider_models
from codepulse.llm.validator import resolve_context_window
from codepulse.provider_catalog import CUSTOM_PROVIDER_KEY, PROVIDERS, resolve_capabilities, resolve_provider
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
                     params={'extra_body': {'route': 'local'}}, context_window=128000, prompt_cache='ephemeral')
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
    assert updated[0].prompt_cache == updated[1].prompt_cache == 'ephemeral'
    assert updated[1].params == second.params
    assert updated[1].context_window == 256000 and updated[1].temperature == .2
    assert page.active_index() == 1
    assert first.display_name == '网关'  # Editing did not mutate the original runtime objects.
    assert page.providers()[0].timeout == page.providers()[1].timeout is None
    assert page.providers()[1].temperature == .2


@pytest.mark.parametrize('preset', ['', 'deepseek'])
def test_editor_uses_automatic_metadata_without_manual_controls(qapp, tmp_path, preset):
    """目录供应商不摆能力开关：能力由目录自动灌入，界面只保留目录推断。"""
    page = build_page(tmp_path, [provider(provider=preset)])
    page._edit(0)
    editor = page._editor
    assert editor.panel.findChild(QWidget, 'modelContextWindow') is None
    assert editor.panel.findChild(QPushButton, 'providerDisclosure') is None
    # 能力开关、自定义协议只给自定义接入（show_capabilities_in_form）；
    # 目录供应商把这几行折叠隐藏，但控件本身要存在（弹窗版式常驻高级区）。
    for name in ('providerCapability', 'providerCustomProtocol'):
        assert editor.panel.findChild(QWidget, name) is not None
    if preset:
        # 高级区里没有一项可配时整块不露脸（只剩标题的空段更让人困惑）。
        assert editor._advanced_holder.isHidden()
        assert editor._capability_row.isHidden()
        assert editor._effort_row.isHidden()
        assert editor._custom_protocol.isHidden()
        assert not editor._base_group.isHidden()
    else:
        # provider 为空 = 手填端点的自定义接入，能力边界只能用户自己划。
        assert not editor._advanced_holder.isHidden()
        assert not editor._capability_row.isHidden()
        assert not editor._custom_protocol.isHidden()
        assert editor._effort_row.isHidden()  # 没勾思考模式，档位先不出场


def test_custom_access_exposes_capability_switches(qapp, tmp_path):
    """自定义接入没有任何目录可推：能力边界由用户自己划。"""
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData(CUSTOM_PROVIDER_KEY))
    assert not editor._capability_row.isHidden()
    assert not editor._custom_protocol.isHidden()
    assert editor._effort_row.isHidden()  # 没勾思考模式，档位先不出场
    editor._capability_boxes[2].setChecked(True)
    assert not editor._effort_row.isHidden()
    # 没动过的开关不算配置：能力仍按模型推断，不固化成显式声明。
    assert editor._capability_overrides == {'thinking': True}


def test_new_models_resolve_metadata_individually_and_survive_reload(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData('deepseek'))
    editor._api_key.setText('offline-key')
    for model in ('deepseek-flash', 'deepseek-v4-pro'):
        editor._model.setCurrentText(model)
        editor._add_model()
    editor.save()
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
    editor.save()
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


def test_switching_presets_preserves_connection_fields_and_saves_complete_changes(qapp, tmp_path):
    """换供应商不丢手填的连接信息；弹窗模式下「保存」才把改动落盘。"""
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._display_name.setText('我的网关')
    editor._preset.setCurrentIndex(editor._preset.findData('deepseek'))
    editor._api_key.setText('offline-deepseek-key')
    editor._model.setCurrentText('deepseek-v4-pro')
    editor._add_model()
    # 切回「自定义」：上一家填过的连接信息要原样回来（草稿按供应商各自记着）。
    editor._preset.setCurrentIndex(editor._preset.findData(CUSTOM_PROVIDER_KEY))
    assert editor._id.text() == 'added'
    assert editor._display_name.text() == '我的网关'
    assert editor._api_key.text() == 'offline-key'
    assert editor._selected_models == ['added-model']
    editor._preset.setCurrentIndex(editor._preset.findData('deepseek'))
    assert editor._api_key.text() == 'offline-deepseek-key'
    assert editor._selected_models == ['deepseek-v4-pro']
    QTest.qWait(20)
    editor.save()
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


def _silence_picker(monkeypatch, chosen=()):
    """勾选器是模态 exec()：离屏用例里没人点，必须换成直接返回。"""
    from codepulse.desktop.settings.desktop_model_catalog_picker import ModelPickerDialog

    seen = []

    def pick(cls, parent, candidates, *, selected=(), title='', provider=''):
        seen.append((list(candidates), list(selected)))
        return list(chosen)

    monkeypatch.setattr(ModelPickerDialog, 'pick', classmethod(pick))
    return seen


def _wait_catalog(editor):
    for _ in range(100):
        QTest.qWait(10)
        if editor._fetch_job is None:
            break


def test_failed_catalog_fetch_keeps_manual_entry_available(qapp, tmp_path, monkeypatch):
    from codepulse.llm import catalog

    def fail(cfg):
        raise RuntimeError('offline')

    monkeypatch.setattr(catalog, 'list_provider_models', fail)
    seen = _silence_picker(monkeypatch)
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._api_key.setText('offline-deepseek-key')
    editor._fetch_models()
    _wait_catalog(editor)
    assert editor._catalog_unavailable
    assert seen == []  # 没取到东西就别弹一个空清单
    editor._model.setCurrentText('some-other-model')
    editor._add_model()
    assert editor._selected_models == ['some-other-model']


def test_live_catalog_authorises_its_models_even_on_a_custom_endpoint(qapp, tmp_path, monkeypatch):
    from codepulse.llm import catalog
    monkeypatch.setattr(catalog, 'list_provider_models', lambda cfg: ['remote-model'])
    _silence_picker(monkeypatch)
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._fetch_models()
    _wait_catalog(editor)
    assert editor._catalog_models == {'remote-model'}
    editor._model.setCurrentText('remote-model')
    editor._add_model()
    assert editor._selected_models == ['added-model', 'remote-model']
    editor._model.setCurrentText('remote-made-up')
    editor._add_model()
    assert editor._selected_models == ['added-model', 'remote-model']
    assert '不在可用列表' in editor._status.text()


def test_fetching_the_catalog_opens_the_picker_and_adds_what_you_tick(qapp, tmp_path, monkeypatch):
    """取完目录直接开勾选器（参考稿的行为），不再让用户多点一次。"""
    from codepulse.llm import catalog
    monkeypatch.setattr(catalog, 'list_provider_models',
                        lambda cfg: ['remote-a', 'remote-b', 'added-model'])
    seen = _silence_picker(monkeypatch, chosen=['remote-b'])
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._fetch_models()
    _wait_catalog(editor)
    assert seen == [(['remote-a', 'remote-b', 'added-model'], ['added-model'])]
    assert editor._selected_models == ['added-model', 'remote-b']
    assert '已添加 1 个模型' in editor._status.text()


def test_catalog_with_nothing_new_does_not_open_the_picker(qapp, tmp_path, monkeypatch):
    """全都已在目录里就没有可挑的，别弹一个全是勾的窗口。"""
    from codepulse.llm import catalog
    monkeypatch.setattr(catalog, 'list_provider_models', lambda cfg: ['added-model'])
    seen = _silence_picker(monkeypatch)
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._fetch_models()
    _wait_catalog(editor)
    assert seen == []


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
    from codepulse.desktop.settings import desktop_models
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
def test_inline_form_does_not_clip_controls(qapp, window, mode):
    """原生供应商编辑弹窗排版时，控件不许越出表单。"""
    from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel
    from codepulse.desktop.theme import desktop_theme as theme

    theme.set_theme(mode)
    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    bridge._open_native_provider_editor(-1)
    editor_dlg = bridge._provider_dialog
    panel = editor_dlg.findChild(ProviderEditorPanel)
    panel.set_mode('custom')
    editor = panel.editor
    QApplication.processEvents()
    QTest.qWait(60)
    for field in (editor._id, editor._base_url, editor._protocol, editor._api_key):
        origin = field.mapTo(editor.panel, field.rect().topLeft())
        assert origin.x() >= 0
        assert origin.x() + field.width() <= editor.panel.width()
    assert editor._preset.geometry().right() <= editor.panel.width()
    editor_dlg.reject()
    dialog.reject()


def test_inline_save_reloads_runtime_models_and_preserves_other_sections(qapp, window):
    from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    bridge._open_native_provider_editor(0)
    editor_dlg = bridge._provider_dialog
    panel = editor_dlg.findChild(ProviderEditorPanel)
    editor = panel.editor
    editor._model.setCurrentText('deepseek-v4-pro')
    editor._add_model()
    panel._save_button.click()
    QApplication.processEvents()
    assert [cfg.model for cfg in window.providers] == ['deepseek-chat', 'deepseek-v4-pro']
    assert window.provider_menu.count() == 2
    window.provider_menu.setCurrentIndex(1)
    assert window.provider_index == 1
    assert window.provider_menu.text() == 'DeepSeek-V4-Pro'
    assert window.provider_menu.level_text() == 'High'
    raw = yaml.safe_load(project_config_path(window.project).read_text(encoding='utf-8'))
    assert raw['mcp_servers'] == {'echo': {'command': 'echo-server'}}
    assert len(load(project_config_path(window.project)).providers) == 2
    dialog.reject()


def test_rejected_model_never_reaches_the_composer_picker(qapp, window):
    from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    bridge._open_native_provider_editor(0)
    editor_dlg = bridge._provider_dialog
    panel = editor_dlg.findChild(ProviderEditorPanel)
    editor = panel.editor
    editor._model.setCurrentText('deepseek-made-up')
    editor._add_model()
    assert editor._selected_models == ['deepseek-chat']
    panel._save_button.click()
    QApplication.processEvents()
    assert window.provider_menu.count() == 1
    assert window.provider_menu.text() == 'DeepSeek-Chat'
    dialog.reject()


def test_actual_disk_failure_keeps_runtime_and_form_intact(qapp, window, monkeypatch):
    import json
    import codepulse.desktop.settings.desktop_settings_web as dsw

    path = project_config_path(window.project)
    before = path.read_bytes()

    def fail(*args, **kwargs):
        raise PermissionError('文件不可写')

    monkeypatch.setattr(dsw, 'save_providers', fail)
    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    first = bridge._build_provider_groups()[0]
    res = json.loads(bridge.saveProviderFull(json.dumps({
        'index': 0,
        'providerKey': first.get('providerKey', ''),
        'providerId': first.get('id', ''),
        'displayName': first['name'],
        'url': first['url'],
        'protocol': first['protocol'],
        'apiKey': '',
        'models': [{'id': 'deepseek-chat'}, {'id': 'deepseek-v4-pro'}],
    })))
    assert res['ok'] is False and '文件不可写' in res['error']
    assert [cfg.model for cfg in window.providers] == ['deepseek-chat']
    assert path.read_bytes() == before
    dialog.reject()


# ── 每个模型都能单独验一次 ──────────────────────────────────

def test_model_rows_offer_their_own_test_action(qapp, tmp_path, monkeypatch):
    """每个模型保留独立测试入口，不再显示底部的重复按钮。"""
    from PySide6.QtWidgets import QPushButton
    from codepulse.desktop.settings import desktop_models

    seen = []

    def probe(config):
        seen.append(config.model)
        return True, "连接正常"

    monkeypatch.setattr(desktop_models, 'probe_provider', probe)
    page = build_page(tmp_path, [provider()])
    page._edit(0)
    editor = page._editor
    # 端点级测试在 API Key 行；每个模型行的独立测试入口仍然保留。
    assert editor.panel.findChild(QPushButton, 'providerTestConnection') is not None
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
    assert 'Second-Model' in editor._status.text()
    assert '连接成功' in editor._status.text()


# ── 分组下拉、开关驱动的字段与高级区 ──────────────────────────

def test_preset_dropdown_is_grouped_and_headers_are_not_selectable(qapp, tmp_path):
    """组标题只做分隔：能被选中就等于"选了组名当供应商"。"""
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    headers = [i for i in range(editor._preset.count())
               if editor._preset.itemData(i, Qt.ItemDataRole.AccessibleDescriptionRole) == 'group']
    assert headers, "下拉里应该有分组标题"
    for index in headers:
        assert editor._preset.model().item(index).isEnabled() is False
    providers = [editor._preset.itemData(i) for i in range(editor._preset.count())]
    assert {value for value in providers if value} == set(PROVIDERS) | {CUSTOM_PROVIDER_KEY}
    # 找不到 key 时不能落到组标题上（那会把组名显示成当前供应商）。
    assert editor._preset.itemData(editor._preset_index('no-such-provider')) is not None


def test_readonly_plan_endpoint_cannot_be_edited(qapp, tmp_path):
    """套餐网关地址固定，改地址等于换产品。"""
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData('tencent-token-plan-pro'))
    assert editor._preset_key == 'tencent-token-plan-pro'
    assert editor._base_url.isReadOnly() is True
    assert editor._base_url.text() == resolve_provider('tencent-token-plan-pro').base_url
    editor._preset.setCurrentIndex(editor._preset.findData('deepseek'))
    assert editor._base_url.isReadOnly() is False


def test_keyless_endpoints_hide_the_api_key_field(qapp, tmp_path):
    """不校验密钥的端点不该摆一个永远填不进去的密码框。"""
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData('selfhosted'))
    assert editor._key_group.isHidden() is True
    assert editor._no_key_group.isHidden() is False

    editor._preset.setCurrentIndex(editor._preset.findData(CUSTOM_PROVIDER_KEY))
    editor._base_url.setText('http://127.0.0.1:8000/v1')
    assert editor._api_key_required() is False
    editor._base_url.setText('https://gateway.example/v1')
    assert editor._api_key_required() is True
    assert editor._key_group.isHidden() is False


def test_capacity_fields_are_per_model(qapp, tmp_path):
    """窗口/上限跟着每个模型走：编辑第一个不会把第二个抹平。"""
    first = provider('deepseek', 'deepseek-flash', provider='deepseek',
                     base_url='https://api.deepseek.com', connection_id='deepseek',
                     context_window=900_000)
    second = replace(first, name='deepseek-2', model='deepseek-v4-pro', context_window=1_000_000)
    page = build_page(tmp_path, [first, second])
    page._edit(0)
    editor = page._editor
    editor._accept()
    assert [cfg.context_window for cfg in page.providers()] == [900_000, 1_000_000]

    editor._capacity_fields[('deepseek-flash', 'context_window')].setText('64000')
    editor._accept()
    assert [cfg.context_window for cfg in page.providers()] == [64000, 1_000_000]

    # 清空 = 交回自动推断，不是"写 0"。
    editor._capacity_fields[('deepseek-flash', 'context_window')].setText('')
    editor._accept()
    assert page.providers()[0].context_window is None


def test_capacity_field_rejects_non_positive_values(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._capacity_fields[('added-model', 'max_output_tokens')].setText('0')
    assert editor._accept() is False
    assert '正整数' in editor._status.text()


def test_capacity_preset_chip_fills_the_field(qapp, tmp_path):
    """档位按钮只负责填数字，用户还能接着手改。"""
    page = build_page(tmp_path, [provider()])
    page._edit(0)
    editor = page._editor
    editor._pick_capacity('test-model', 'max_output_tokens', 16_384)
    assert editor._capacity_fields[('test-model', 'max_output_tokens')].text() == '16384'


def test_full_chat_url_is_normalized_on_save(qapp, tmp_path):
    """文档给的是完整对话地址；SDK 会再拼一次 /chat/completions。"""
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData(CUSTOM_PROVIDER_KEY))
    editor._id.setText('gateway')
    editor._base_url.setText('https://gateway.example/v1/chat/completions')
    editor._api_key.setText('offline-key')
    editor._model.setCurrentText('proxy-model')
    editor._add_model()
    editor.save()
    assert page.providers()[1].base_url == 'https://gateway.example/v1'

    editor._custom_protocol.setChecked(True)
    editor._accept()
    assert page.providers()[1].base_url == 'https://gateway.example/v1/chat/completions'
    assert page.providers()[1].use_custom_protocol is True


def test_api_key_with_invisible_characters_is_rejected(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData(CUSTOM_PROVIDER_KEY))
    editor._id.setText('gateway')
    editor._base_url.setText('https://gateway.example/v1')
    editor._api_key.setText('sk-abc def')
    editor._model.setCurrentText('proxy-model')
    editor._add_model()
    assert editor._accept() is False
    assert 'ASCII' in editor._status.text()


def test_declared_reasoning_efforts_survive_save_and_reload(qapp, tmp_path):
    """自建网关的私有型号名推断不出档位，用户声明的必须落盘并生效。"""
    from codepulse.reasoning import reasoning_options

    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._effort_boxes[0].setChecked(True)  # Low
    editor._accept()
    cfg = page.providers()[1]
    assert cfg.reasoning_efforts == ('low',)
    assert reasoning_options(cfg) == (('low', 'low'),)

    path = save_providers(tmp_path, page.providers())
    assert load(path).providers[1].reasoning_efforts == ('low',)


# ── 模型目录行：模型 ID + 显示名称 + 展开箭头 + 移除 ──────────

def test_model_row_pairs_the_id_with_a_display_name(qapp, tmp_path):
    """每一行是两个输入框：左边真发出去的 ID，右边给人看的名字。"""
    from PySide6.QtWidgets import QLineEdit

    page = build_page(tmp_path, [provider(provider="dashscope", model="qwen3.6-flash")])
    page._edit(0)
    editor = page._editor
    row = editor._models.findChild(QWidget, "providerModelRow")
    ident = row.findChild(QLineEdit, "providerModelId")
    label = row.findChild(QLineEdit, "providerModelLabel")
    assert ident.text() == "qwen3.6-flash"
    # 目录里声明了显示名就用它，不靠猜。
    assert label.text() == "Qwen3.6-Flash"
    assert row.findChild(QPushButton, "providerModelMore") is not None
    assert row.findChild(QPushButton, "providerModelRemove") is not None


def test_edited_display_name_is_published_with_its_model(qapp, tmp_path):
    from PySide6.QtWidgets import QLineEdit

    page = build_page(tmp_path, [provider()])
    page._edit(0)
    editor = page._editor
    label = editor._models.findChild(QLineEdit, "providerModelLabel")
    label.setText("主力模型")
    editor._remember_model_label("test-model", "主力模型")
    assert editor.save() is True
    assert page.providers()[0].model_label == "主力模型"


def test_clearing_the_display_name_falls_back_to_the_derived_title(qapp, tmp_path):
    from PySide6.QtWidgets import QLineEdit

    page = build_page(tmp_path, [provider(model="acme-think-v2")])
    page._edit(0)
    editor = page._editor
    assert editor._models.findChild(QLineEdit, "providerModelLabel").text() == "Acme-Think-V2"
    editor._remember_model_label("acme-think-v2", "")
    assert editor.save() is True
    assert page.providers()[0].model_label == ""


def test_renaming_a_model_id_keeps_the_catalogue_consistent(qapp, tmp_path):
    from PySide6.QtWidgets import QLineEdit

    page = build_page(tmp_path, [provider()])
    page._edit(0)
    editor = page._editor
    editor._model.setCurrentText("second-model")
    editor._add_model()
    first = editor._models.findChild(QLineEdit, "providerModelId")
    first.setText("test-model-renamed")
    first.editingFinished.emit()
    assert editor._selected_models == ["test-model-renamed", "second-model"]
    # 改成已存在的 ID 会被退回，目录里不会出现两条同名。
    second = editor._models.findChildren(QLineEdit, "providerModelId")[1]
    second.setText("test-model-renamed")
    second.editingFinished.emit()
    assert editor._selected_models == ["test-model-renamed", "second-model"]


def test_empty_catalogue_shows_the_placeholder_copy(qapp, tmp_path):
    """空目录不是"什么都没有"：一块虚线占位说明模型选择器此刻的行为。"""
    from PySide6.QtWidgets import QLabel

    page = build_page(tmp_path, [provider()])
    page._edit(0)
    editor = page._editor
    editor._selected_models = []
    editor._render_models()
    placeholder = editor.panel.findChild(QLabel, "providerCatalogEmpty")
    assert placeholder is not None and not placeholder.isHidden()
    assert "目录外 ID 仍可直接发送" in placeholder.text()


def test_token_preset_row_offers_the_plain_300k_slot(qapp):
    """300K / 512K 是中转站按整千报的档位：按钮写 300K / 512K，点下去必须填 300000 / 512000。

    2 的幂档位（262144）按 1024 换算成 256K；300K / 512K 若也按 1024 换算会写成
    292K / 500K，跟圆环弹窗上的 300.0k / 512.0k 分母对不上，所以文字走 `preset_label` 分流。
    """
    picked = []
    row = editor_module.TokenPresets(editor_module.TOKEN_PRESETS_INPUT, picked.append)
    chips = row.findChildren(QPushButton)
    assert [chip.text() for chip in chips] == ['32K', '64K', '128K', '256K', '300K', '512K']
    assert editor_module.preset_label(262_144) == '256K'
    assert editor_module.preset_label(512_000) == '512K'
    assert editor_module.preset_label(524_288) == '512K'
    chips[-2].click()
    chips[-1].click()
    assert picked == [300_000, 512_000]


def test_capacity_keeps_the_300k_window_through_save(qapp, tmp_path):
    """窗口填 300000 再保存，落盘仍是 300000（不回落 200K，也不动成 307200）。"""
    page = build_page(tmp_path, [provider(context_window=300_000)])
    page._edit(0)
    editor = page._editor
    field = editor._capacity_fields[('test-model', 'context_window')]
    assert field.text() == '300000'          # 加载即按生效值播种，不是空框
    editor._pick_capacity('test-model', 'context_window', 300_000)
    assert editor._accept() is True
    assert page.providers()[0].context_window == 300_000
    save_providers(tmp_path, page.providers())
    assert load(project_config_path(tmp_path)).providers[0].context_window == 300_000


def test_capacity_keeps_the_512k_window_through_save(qapp, tmp_path):
    """窗口填 512000 再保存，即使模型目录默认 1M 也落盘为 512000；6 档按钮不挤占输入框。"""
    from codepulse.desktop.settings.desktop_settings_style import finish_surface

    page = build_page(tmp_path, [provider(
        provider='dashscope',
        model='deepseek-v4.1-flash',
        base_url='https://dashscope.aliyuncs.com/compatible-mode/v1',
        context_window=512_000,
    )])
    finish_surface(page.host, sheet=True)
    page.host.resize(680, 720)
    page.host.show()
    qapp.processEvents()
    page._edit(0)
    for _ in range(4):
        qapp.processEvents()
    editor = page._editor
    more = editor.panel.findChild(QPushButton, 'providerModelMore')
    assert more is not None
    more.click()
    for _ in range(4):
        qapp.processEvents()
    field = editor._capacity_fields[('deepseek-v4.1-flash', 'context_window')]
    presets = editor.panel.findChild(editor_module.TokenPresets, 'providerTokenPresets')
    assert presets is not None
    chips = presets.findChildren(QPushButton)
    assert [chip.text() for chip in chips] == ['32K', '64K', '128K', '256K', '300K', '512K']
    assert field.width() >= 100
    assert presets.x() + presets.width() <= field.parentWidget().width()
    assert all(chip.x() + chip.width() <= presets.width() for chip in chips)
    assert field.text() == '512000'
    editor._pick_capacity('deepseek-v4.1-flash', 'context_window', 512_000)
    assert editor._accept() is True
    assert page.providers()[0].context_window == 512_000
    save_providers(tmp_path, page.providers())
    assert load(project_config_path(tmp_path)).providers[0].context_window == 512_000


def _layout_snapshot(host, widgets):
    """把一组控件落到宿主坐标里的 (y, 高度)，再加上宿主自身的高度。"""
    shot = {}
    for widget in widgets:
        point = widget.mapTo(host, widget.rect().topLeft())
        shot[widget.objectName() or repr(widget)[-18:]] = (point.y(), widget.height())
    shot["@host"] = (0, host.height())
    return shot


def test_collapsing_custom_section_lands_in_one_frame(qapp, tmp_path):
    """点「自定义设置」不能先画一帧半成品。

    表单高度由外层布局给：`setVisible()` 只投一次 `LayoutRequest`，而这一块
    收起时表单高度一次掉一百多像素。不把排队的那几轮重排走完，下一次 paint
    会画成"内容已经收好、表单还是旧高度"——多出来的空隙被 `QVBoxLayout` 摊
    到各行上，底部那排「搜索模型 / 取消 / 保存」被顶出可视区。用户看到的就是
    点一下整块表单闪一下。

    所以断言"点击返回时布局就已经是最终位置"：拿点击后立刻取到的快照，跟把
    事件循环跑干净之后的快照逐项比对。
    """
    page = build_page(tmp_path, [provider(provider='deepseek', model='deepseek-chat',
                                          base_url='https://api.deepseek.com')])
    page.host.show()
    qapp.processEvents()
    page._edit(0)
    for _ in range(6):
        qapp.processEvents()

    editor = page._editor
    host = page._editor_dialog
    toggle = editor._custom_toggle
    watched = [editor.panel, editor._preset_group, editor._key_group,
               editor._custom_toggle, editor._endpoint_group,
               editor._catalog_empty, editor._models, host._save_button,
               host._cancel_button]

    toggle.setChecked(True)                      # 先展开成用户点的那个状态
    for _ in range(6):
        qapp.processEvents()
    assert editor._endpoint_group.isVisible()

    toggle.setChecked(False)                     # 点「自定义设置」收起
    immediate = _layout_snapshot(host, watched)
    for _ in range(6):
        qapp.processEvents()
    settled = _layout_snapshot(host, watched)

    assert not editor._endpoint_group.isVisible()
    assert immediate == settled, (
        "收起后第一帧和最终布局不一致（会闪）："
        f"{ {key: (immediate[key], settled[key]) for key in immediate if immediate[key] != settled[key]} }")


def test_per_model_capability_toggles_work_on_builtin_provider_without_affecting_siblings(qapp, tmp_path):
    """内置供应商每个模型的展开区可独立勾选图片输入/思考模式，且不影响未改动的兄弟模型。"""
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData('dashscope'))
    editor._api_key.setText('offline-key')
    editor._catalog_models = ['custom-vl-model']
    for model in ('qwen3.6-flash', 'custom-vl-model'):
        editor._model.setCurrentText(model)
        editor._add_model()
    qapp.processEvents()
    rows = [editor._models_layout.itemAt(i).widget() for i in range(editor._models_layout.count())]
    rows = [w for w in rows if w is not None and w.objectName() == 'providerModelRow']
    assert len(rows) == 2
    custom_boxes = [b for b in rows[1].findChildren(QCheckBox) if b.objectName() == 'providerModelCapability']
    vision_box = next(b for b in custom_boxes if b.property('capability') == 'vision')
    assert not vision_box.isChecked()
    vision_box.setChecked(True)
    editor.save()
    saved = page.providers()[1:]
    assert [cfg.model for cfg in saved] == ['qwen3.6-flash', 'custom-vl-model']
    assert not saved[0].capabilities_explicit and 'vision' in saved[0].capabilities
    assert saved[1].capabilities_explicit and 'vision' in saved[1].capabilities


def test_save_auto_commits_typed_model_and_auto_generates_custom_provider_id(qapp, tmp_path):
    """自定义提供商留空 Provider ID 且直接在模型框输入 ID 后点保存，应自动补齐并成功保存。"""
    page = build_page(tmp_path, [provider()])
    page._add()
    panel = page._editor_dialog
    panel.set_mode('custom')
    editor = page._editor
    editor._display_name.setText('我的中转站')
    editor._base_url.setText('https://api.my-relay.example/v1')
    editor._api_key.setText('\ufeffsk-relay-key-123\u200b')
    editor._model.setCurrentText('relay-model-1')
    # 不先点「＋ 添加模型」，直接点保存。
    panel._save_clicked()
    saved = page.providers()
    assert len(saved) == 2
    added = saved[1]
    assert added.model == 'relay-model-1'
    assert added.api_key == 'sk-relay-key-123'
    assert added.display_name == '我的中转站'
    assert added.connection_id and added.connection_id[0].isalpha()


def test_test_connection_works_before_adding_model_or_provider_id(qapp, tmp_path, monkeypatch):
    """测试连接不要求先点添加模型或填写 Provider ID：填好密钥和地址即可直接验证。"""
    probed = []
    page = build_page(tmp_path, [provider()])
    page._add()
    panel = page._editor_dialog
    editor = page._editor
    monkeypatch.setattr(editor, '_start_probe', lambda cfg, model: probed.append((cfg.base_url, cfg.api_key, model)))

    # 1. 预设提供商只填 API Key 就点测试连接，自动用首条推荐模型探测。
    editor._api_key.setText('sk-preset-test')
    editor._test_connection()
    assert len(probed) == 1
    assert probed[0][1] == 'sk-preset-test'
    assert probed[0][2]

    # 2. 自定义提供商留空 Provider ID、只在输入框填模型名未点加号，也能直接测试连接。
    panel.set_mode('custom')
    editor._base_url.setText('https://relay.example/v1')
    editor._api_key.setText('sk-custom-test')
    editor._model.setCurrentText('custom-chat-v1')
    editor._test_connection()
    assert len(probed) == 2
    assert probed[1] == ('https://relay.example/v1', 'sk-custom-test', 'custom-chat-v1')


def test_short_api_key_shows_live_shape_warning_and_models_page_surfaces_bad_config(qapp, tmp_path):
    """表单填过短密钥时即时提示形状异常；模型页对缺失 base_url 或短密钥给出可见告警。"""
    bad = provider(name='broken-relay', protocol='openai-compat', api_key='k', base_url=None)
    page = build_page(tmp_path, [bad])
    warn_text = page._config_warnings_label.text()
    assert 'api.openai.com' in warn_text
    assert '1 字符' in warn_text

    page._add()
    editor = page._editor
    editor._api_key.setText('k')
    assert not editor._key_hint.isHidden()
    assert '1 字符' in editor._key_hint.text()
    editor._api_key.setText('sk-a-normal-looking-api-key-123456')
    assert '1 字符' not in editor._key_hint.text()
