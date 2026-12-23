"""Real config edits must update an open desktop without disturbing its turn."""
import time
from unittest.mock import Mock

import pytest
import yaml
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from codepulse import config_trust
from codepulse.desktop import desktop_glass
from codepulse.config import project_config_path
from codepulse.desktop.chat.desktop_model_selection import model_key


def row(name='local', model='gpt-4o', **extra):
    return dict(name=name, model=model, protocol='openai-compat', api_key='test-key',
                base_url='https://example.test/v1', **extra)


def write(path, providers):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({'providers': providers}), encoding='utf-8')


def write_reviewed(path, providers):
    config_trust.remember_sections(None, path.parent.parent, {}, {"providers": providers}, {"providers"})
    write(path, providers)


def wait_for(condition):
    deadline = time.monotonic()+5
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert condition()


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def client(qapp, tmp_path):
    project = tmp_path/'project'
    write_reviewed(project_config_path(project), [row()])
    window = desktop_glass.SilverDesktopApp(project)
    window.user_config_path = tmp_path/'global.yaml'
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    qapp.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def test_change_to_unreviewed_host_removes_active_connection(client):
    updated = row()
    updated["base_url"] = "https://other.invalid/v1"
    write(project_config_path(client.project), [updated])
    wait_for(lambda: not client.providers)
    assert client.config.providers[0].untrusted
    assert not client.config.providers[0].api_key
    assert client.skill_executor.config is None


def test_default_trust_file_revocation_and_review_refresh_live_catalogue(client):
    path = project_config_path(client.project)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert client.providers
    config_trust.forget_project(None, client.project)
    client._model_config_watch.check_now()
    assert not client.providers and client.skill_executor.config is None
    config_trust.remember_sections(None, client.project, {}, data, {"providers"})
    client._model_config_watch.check_now()
    assert client.providers[0].model == "gpt-4o"
    assert client.skill_executor.config.api_key == "test-key"


def test_atomic_replacement_same_size_and_timestamp_invalidates_model_cache(client):
    import os

    path = project_config_path(client.project)
    original = path.stat()
    temp = path.with_suffix(".new")
    temp.write_bytes(path.read_bytes().replace(b"gpt-4o", b"test-2"))
    os.utime(temp, ns=(original.st_atime_ns, original.st_mtime_ns))
    temp.replace(path)
    client._model_config_watch.check_now()
    assert client.providers[0].model == "test-2"


def test_external_edit_updates_runtime_and_ring_without_resetting_chat(client):
    assert client.context_window == 128_000
    client.conversation.add_user('保留这段对话')
    conversation = client.conversation
    client.input.setPlainText('尚未发送的草稿')
    client.total_input_tokens = 9000
    client.context_ring.refresh()
    used = client.context_ring.used
    client.context_ring.show_popup()
    assert '128K' in client.context_ring.popup._fraction.text()
    updated = row(context_window=200_000, max_output_tokens=8192)
    updated['api_key'] = 'rotated-key'
    write(project_config_path(client.project), [updated])
    wait_for(lambda: client.context_ring.window_tokens == 200_000)
    assert client.context_window == 200_000
    assert client.skill_executor.config.context_window == 200_000
    assert client.skill_executor.config.api_key == 'rotated-key'
    assert client.skill_executor.config.max_output_tokens == 8192
    assert client.provider_menu.currentIndex() == client.provider_index
    assert client.context_ring.used == used
    assert '200K' in client.context_ring.popup._fraction.text()
    assert client.conversation is conversation and len(conversation.history) == 1
    assert client.input.toPlainText() == '尚未发送的草稿'
    assert client.total_input_tokens == 9000


def test_submit_checks_disk_before_the_debounce_timer_fires(client, monkeypatch):
    picked = []
    monkeypatch.setattr(client, '_prompt_gate_events', lambda: ())
    monkeypatch.setattr(client, '_begin_turn', lambda _prompt, **_kwargs: picked.append(client.skill_executor.config))
    write(project_config_path(client.project), [row(context_window=200_000)])
    client._submit('测试新配置')
    assert picked[0].context_window == 200_000
    assert client.context_ring.window_tokens == 200_000


@pytest.mark.parametrize('gate', ['busy', '_input_locked'])
def test_pending_changes_wait_for_the_turn_or_skill_and_use_latest_revision(client, gate):
    setattr(client, gate, True)
    write(project_config_path(client.project), [row(context_window=200_000)])
    QTest.qWait(300)
    write(project_config_path(client.project), [row(context_window=240_000)])
    QTest.qWait(300)
    assert client.context_window == client.context_ring.window_tokens == 128_000
    setattr(client, gate, False)
    wait_for(lambda: client.context_window == 240_000)
    assert client.context_ring.window_tokens == 240_000


def test_atomic_replacements_rearm_the_native_file_watch(client):
    monitor = client._model_config_watch
    monitor.poll.stop()  # Exercise native file/directory notifications themselves.
    path = project_config_path(client.project)
    for budget in (200_000, 240_000):
        temporary = path.with_suffix('.new')
        write(temporary, [row(context_window=budget)])
        temporary.replace(path)
        wait_for(lambda: client.context_window == budget)
        assert str(path.resolve()) in monitor.watcher.files()


@pytest.mark.parametrize('invalid', [b'providers: [\napi_key: private-secret', b'\xff\xfe\xff'])
def test_invalid_edit_retains_last_good_config_reports_once_and_recovers(client, monkeypatch, invalid):
    path = project_config_path(client.project)
    previous = client.config
    report = Mock()
    monkeypatch.setattr(client, '_set_status', report)
    path.write_bytes(invalid)
    wait_for(lambda: report.call_count == 1)
    assert client.config is previous
    assert client.context_window == 128_000
    assert 'private-secret' not in str(report.call_args)
    client._model_config_watch.check_now()
    client._model_config_watch.check_now()
    assert report.call_count == 1
    write(path, [row(context_window=200_000)])
    wait_for(lambda: client.context_window == 200_000)


def test_project_creation_deletion_and_inactive_global_edits_follow_precedence(client):
    path = project_config_path(client.project)
    write(client.user_config_path, [row(model='global-model', context_window=80_000)])
    QTest.qWait(300)
    assert client.context_window == 128_000
    path.unlink()
    wait_for(lambda: client.context_window == 80_000)
    assert client.providers[0].model == 'global-model'
    write(path, [row(context_window=200_000)])
    wait_for(lambda: client.context_window == 200_000)
    assert client.providers[0].model == 'gpt-4o'


def test_project_switch_rebinds_the_watch(client, tmp_path):
    old = project_config_path(client.project)
    project = tmp_path/'other'
    path = project_config_path(project)
    write_reviewed(path, [row(model='other-model', context_window=64_000)])
    client._set_project(project, opened=False, silent=True)
    assert client.context_window == 64_000
    write(old, [row(context_window=300_000)])
    QTest.qWait(300)
    assert client.context_window == 64_000
    write(path, [row(model='other-model', context_window=200_000)])
    wait_for(lambda: client.context_window == 200_000)
    assert str(old.resolve()) not in client._model_config_watch.watcher.files()


def test_borrowed_catalogue_still_reloads_in_the_general_workspace(client):
    path = project_config_path(client.project)
    client.clear_project_selection(silent=True)
    assert client._model_config_path() == path
    write(path, [row(context_window=200_000)])
    wait_for(lambda: client.context_window == 200_000)


def test_model_reordering_and_temporary_removal_preserve_the_remembered_choice(client):
    path = project_config_path(client.project)
    first, second = row(), row('second', 'qwen3.6-flash')
    write_reviewed(path, [first, second])
    wait_for(lambda: len(client.providers) == 2)
    client.provider_menu.setCurrentIndex(1)
    remembered = client.preferences.provider_key
    assert client.context_window == 1_000_000
    second['context_window'] = 200_000
    write_reviewed(path, [second, first])
    wait_for(lambda: client.provider_index == 0 and client.context_window == 200_000)
    assert client.providers[0].name == 'second'
    assert client.preferences.provider_key == remembered
    write_reviewed(path, [first])
    wait_for(lambda: len(client.providers) == 1)
    assert client.context_window == 128_000
    write_reviewed(path, [first, second])
    wait_for(lambda: client.provider_index == 1 and client.context_window == 200_000)
    assert client.preferences.provider_key == remembered


def test_editing_selected_connection_keeps_it_selected_and_remembered(client):
    path = project_config_path(client.project)
    first, second = row(), row('second', 'old-model')
    write_reviewed(path, [first, second])
    wait_for(lambda: len(client.providers) == 2)
    client.provider_menu.setCurrentIndex(1)
    second.update(model='new-model', context_window=240_000)
    write(path, [first, second])
    wait_for(lambda: client.context_window == 240_000)
    assert client.provider_index == client.provider_menu.currentIndex() == 1
    assert client.providers[1].model == 'new-model'
    assert client.preferences.provider_key == model_key(client.providers[1])
    assert client._settings.value('preferences/provider_key') == client.preferences.provider_key


@pytest.mark.parametrize('draft', [False, True])
def test_open_settings_refreshes_clean_pages_but_preserves_model_drafts(client, draft):
    client._open_settings_now()
    QApplication.processEvents()
    bridge = client._settings_dialog.web_bridge
    path = project_config_path(client.project)
    write(path, [row(context_window=200_000)])
    wait_for(lambda: client.context_window == 200_000)
    groups = bridge._build_provider_groups()
    assert groups and groups[0]["modelDetails"][0]["contextWindow"] == "200000"
    client._settings_dialog.done(QDialog.DialogCode.Rejected)


def test_internal_settings_save_does_not_trigger_a_second_reload(client, monkeypatch):
    import json

    client._open_settings_now()
    QApplication.processEvents()
    bridge = client._settings_dialog.web_bridge
    first = bridge._build_provider_groups()[0]
    reload_calls = []
    original_reload = client._reload_model_config

    def tracked_reload(*args, **kwargs):
        reload_calls.append(True)
        return original_reload(*args, **kwargs)

    monkeypatch.setattr(client, '_reload_model_config', tracked_reload)
    res = json.loads(bridge.saveProviderFull(json.dumps({
        'index': 0,
        'providerKey': first.get('providerKey', ''),
        'providerId': first.get('id', ''),
        'displayName': first['name'],
        'url': first['url'] or 'https://example.test/v1',
        'protocol': first['protocol'],
        'apiKey': '',
        'models': [{
            'id': first['models'][0],
            'contextWindow': '200000',
            'contextWindowModified': True,
        }],
    })))
    assert res['ok'] is True
    assert client.context_window == 200_000
    after_save_count = len(reload_calls)
    QTest.qWait(300)
    assert len(reload_calls) == after_save_count
    client._settings_dialog.done(QDialog.DialogCode.Rejected)


def test_closing_stops_config_reload(client):
    monitor = client._model_config_watch
    client.close()
    write(project_config_path(client.project), [row(context_window=200_000)])
    monitor.check_now()
    assert client.context_window == 128_000
    assert not monitor.poll.isActive() and not monitor.debounce.isActive()
    assert monitor.watcher.files() == monitor.watcher.directories() == []
