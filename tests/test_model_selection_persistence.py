"""A model selection survives restarts and changing workspace catalogues."""
from dataclasses import replace

import pytest
import yaml
from PySide6.QtCore import QEvent, QSettings, Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.config import ProviderConfig, project_config_path
from codepulse.desktop.chat.desktop_model_selection import model_key
from codepulse.preferences import Preferences, save_preferences


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    app.setQuitOnLastWindowClosed(False)
    return app


def catalogue(project, models):
    from codepulse import config_trust

    path = project_config_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({'providers': [
        {'name': name, 'model': model, 'protocol': 'openai-compat',
         'api_key': 'test-key', 'base_url': 'https://example.test/v1'}
        for name, model in models
    ]}), encoding='utf-8')
    config_trust.remember_sections(None, project, {}, yaml.safe_load(path.read_text(encoding="utf-8")), {"providers"})


@pytest.fixture
def clients(qapp, tmp_path):
    opened = []

    def create(project):
        client = desktop_glass.SilverDesktopApp(project)
        client.user_config_path = tmp_path / 'unused-global.yaml'
        client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        client.show()
        qapp.processEvents()
        opened.append(client)
        return client

    yield create
    for client in opened:
        client.close()
        client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def selected(client):
    assert client.provider_menu.currentIndex() == client.provider_index
    assert client.skill_executor.config.model == client.providers[client.provider_index].model
    return client.providers[client.provider_index].model


@pytest.mark.parametrize('after', [
    [('a', 'model-a'), ('b', 'model-b'), ('c', 'model-c')],
    [('b', 'model-b'), ('c', 'model-c'), ('a', 'model-a')],
    [('b', 'model-b')],
])
def test_last_choice_is_flushed_immediately_and_restored_by_identity(clients, tmp_path, after):
    project = tmp_path / 'project'
    catalogue(project, [('a', 'model-a'), ('b', 'model-b'), ('c', 'model-c')])
    first = clients(project)
    first.provider_menu.setCurrentIndex(1)
    fresh = QSettings(first._settings.fileName(), first._settings.format())
    assert fresh.value('preferences/provider_key') == model_key(first.providers[1])
    first.close()
    catalogue(project, after)
    reopened = clients(project)
    assert selected(reopened) == 'model-b'


def test_temporary_catalogue_fallback_does_not_replace_the_last_choice(clients, tmp_path):
    original, temporary = tmp_path / 'original', tmp_path / 'temporary'
    catalogue(original, [('a', 'model-a'), ('b', 'model-b'), ('c', 'model-c')])
    catalogue(temporary, [('only', 'temporary-model')])
    first = clients(original)
    first.provider_menu.setCurrentIndex(2)
    remembered = first.preferences.provider_key
    first._set_project(temporary, opened=False, silent=True)
    assert selected(first) == 'temporary-model'
    first._persist_preferences(permission_mode='acceptEdits')
    first._apply_settings(replace(first.preferences, chat_font_size=18),
                          changed_fields={'chat_font_size'}, announce=False)
    assert first._settings.value('preferences/provider_key') == remembered
    first.close()
    reopened = clients(original)
    assert selected(reopened) == 'model-c'
    assert reopened.preferences.chat_font_size == 18


def test_later_explicit_choice_replaces_unavailable_model(clients, tmp_path):
    original, other = tmp_path / 'original', tmp_path / 'other'
    catalogue(original, [('a', 'model-a'), ('b', 'model-b')])
    catalogue(other, [('c', 'model-c'), ('d', 'model-d')])
    first = clients(original)
    first.provider_menu.setCurrentIndex(1)
    first._set_project(other, opened=False, silent=True)
    first.provider_menu.setCurrentIndex(1)
    first.close()
    assert selected(clients(other)) == 'model-d'


def test_confirming_already_displayed_fallback_remembers_it(clients, tmp_path, qapp):
    original, other = tmp_path / 'original', tmp_path / 'other'
    catalogue(original, [('a', 'model-a'), ('b', 'model-b')])
    catalogue(other, [('only', 'model-c')])
    first = clients(original)
    first.provider_menu.setCurrentIndex(1)
    first._set_project(other, opened=False, silent=True)
    assert selected(first) == 'model-c'
    assert first.preferences.provider_key != model_key(first.providers[0])
    first.provider_menu.showPopup()
    root = first.provider_menu.popup
    qapp.processEvents()
    root.choice_page.choose(0)
    assert first.preferences.provider_key == model_key(first.providers[0])
    first.close()
    assert selected(clients(other)) == 'model-c'


def test_stale_window_closing_or_saving_appearance_cannot_restore_its_model(clients, tmp_path):
    project = tmp_path / 'project'
    catalogue(project, [('a', 'model-a'), ('b', 'model-b')])
    stale, current = clients(project), clients(project)
    current.provider_menu.setCurrentIndex(1)
    stale._persist_preferences(permission_mode='acceptEdits')
    stale._apply_settings(replace(stale.preferences, chat_font_size=17),
                          changed_fields={'chat_font_size'}, announce=False)
    current.close()
    stale.close()
    assert selected(clients(project)) == 'model-b'


def test_explicitly_reconfirming_old_window_model_is_a_new_selection(clients, tmp_path, qapp):
    project = tmp_path / 'project'
    catalogue(project, [('a', 'model-a'), ('b', 'model-b')])
    old, current = clients(project), clients(project)
    current.provider_menu.setCurrentIndex(1)
    old.provider_menu.showPopup()
    root = old.provider_menu.popup
    qapp.processEvents()
    root.choice_page.choose(0)
    assert old._settings.value('preferences/provider_key') == model_key(old.providers[0])
    current.close()
    old.close()
    assert selected(clients(project)) == 'model-a'


def test_legacy_index_is_upgraded_once_and_survives_subsequent_sorting(clients, tmp_path):
    project = tmp_path / 'project'
    catalogue(project, [('a', 'model-a'), ('b', 'model-b')])
    save_preferences(desktop_panels.preferences_path(project), Preferences(provider_index=1))
    first = clients(project)
    assert selected(first) == 'model-b' and first.preferences.provider_key
    first.close()
    catalogue(project, [('b', 'model-b'), ('a', 'model-a')])
    assert selected(clients(project)) == 'model-b'


def test_default_workspace_restart_retains_borrowed_model_catalogue(clients, tmp_path):
    startup, project = tmp_path / 'startup', tmp_path / 'project'
    catalogue(startup, [('a', 'startup-model')])
    catalogue(project, [('b', 'model-b'), ('c', 'model-c')])
    first = clients(startup)
    first._set_project(project, opened=False, silent=True)
    first.provider_menu.setCurrentIndex(1)
    first.clear_project_selection(silent=True)
    assert first.selected_project is None and selected(first) == 'model-c'
    first.close()
    reopened = clients(startup)
    assert reopened.selected_project is None and selected(reopened) == 'model-c'
    assert reopened._model_config_path() == project_config_path(project)
    startup_contents = project_config_path(startup).read_bytes()
    import json
    reopened._open_settings_now()
    bridge = reopened._settings_dialog.web_bridge
    groups = bridge._build_provider_groups()
    idx = next(i for i, g in enumerate(groups) if 'model-c' in g['models'])
    target = groups[idx]
    res = json.loads(bridge.saveProviderFull(json.dumps({
        'index': idx,
        'providerKey': target.get('providerKey', ''),
        'providerId': target.get('id', ''),
        'displayName': target['name'],
        'url': target['url'] or 'https://example.test/v1',
        'protocol': target['protocol'],
        'apiKey': '',
        'models': [{'id': 'edited-model-c'}],
    })))
    assert res['ok'] is True, res
    assert selected(reopened) == 'edited-model-c'
    assert project_config_path(startup).read_bytes() == startup_contents
    assert yaml.safe_load(project_config_path(project).read_text(encoding='utf-8'))['providers'][1]['model'] == 'edited-model-c'
    reopened._settings_dialog.reject()
    reopened.close()
    assert selected(clients(startup)) == 'edited-model-c'


def test_model_identity_distinguishes_connections_and_ignores_cosmetic_changes():
    first = ProviderConfig('first', 'openai-compat', 'secret', 'same-model',
                           base_url='https://example.test/v1', connection_id='connection')
    assert model_key(first) == model_key(replace(first, name='renamed', display_name='新名字', api_key='rotated'))
    assert model_key(first) != model_key(replace(first, connection_id='another-connection'))
    assert model_key(first) != model_key(replace(first, base_url='https://other.test/v1'))
    assert model_key(first) != model_key(replace(first, model='another-model'))
