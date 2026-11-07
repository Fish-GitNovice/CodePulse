import base64
import io
import threading
from dataclasses import replace

import httpx
import pytest
from PIL import Image
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.account import AccountStore, AuthAccount, AuthSession, AuthTokens
from codepulse.account.protocol import ExternalLinkAuthProvider
from codepulse.desktop.settings.desktop_avatar import prepare_avatar, avatar_pixmap
from codepulse.desktop.settings.desktop_profile_page import ProfileCard, ProfileEditor
from codepulse.desktop.theme import desktop_theme as theme


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def test_profile_request_persists_server_identity_and_keeps_tokens_and_directory(tmp_path):
    account = AuthAccount(uid="profile-user", nickname="Old", username="old", email="a@example.com")
    session = AuthSession(account, AuthTokens(access_token="access", refresh_token="refresh"),
                          accounts=[account], all_accounts=[account])
    store = AccountStore(tmp_path)
    store.storage.save(session)
    requests = []
    def respond(request):
        assert request.headers['Authorization'] == 'Bearer access'
        requests.append(request)
        return httpx.Response(200, json={"code": 0, "data": replace(account, nickname="New", username="new").to_dict()})
    store.auth._client = httpx.Client(transport=httpx.MockTransport(respond))
    seen = []
    store.auth.add_listener(seen.append)
    home = store.home_for(account)
    try:
        changed = store.auth.profile({"username": "new"})
        assert requests[0].url.path == '/v2/plugin/profile/update'
        assert changed.username == 'new'
        assert store.current().display_name == 'New'
        assert store.storage.load().account.username == 'new'
        assert store.storage.load().auth.access_token == 'access'
        assert home == store.home_for(changed) and len(seen) == 1
        wrong = replace(account, uid='another-user')
        store.auth._client.close()
        store.auth._client = httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={'code': 0, 'data': wrong.to_dict()})))
        with pytest.raises(Exception, match='不匹配'):
            store.auth.profile()
        assert store.current().uid == account.uid
    finally:
        store.close()


def wait_until(predicate):
    for _ in range(200):
        QTest.qWait(10)
        if predicate():
            return
    assert predicate()


def test_editor_saves_avatar_username_and_reopens_server_profile(app, tmp_path):
    account = AuthAccount(uid='test', nickname='fish', username='fish', email='example@example.com')
    state = {'account': account}
    class Manager:
        def profile(self, changes=None):
            if changes:
                if changes.get('username') == 'taken':
                    raise ValueError('该用户名已被使用，请换一个。')
                state['account'] = replace(state['account'], nickname=changes.get('username', 'fish'), **changes)
            return state['account']
    class Store:
        auth = Manager()
    path = tmp_path / 'avatar.png'
    Image.new('RGB', (480, 300), '#1db7a4').save(path)
    prepared = prepare_avatar(str(path))
    assert not avatar_pixmap(prepared).isNull()
    with Image.open(io.BytesIO(base64.b64decode(prepared.split(',')[1]))) as image:
        assert image.size == (512, 512)
    card = ProfileCard(account, Store(), None)
    card.resize(640, 80)
    card.show()
    card.more.click()
    editor = card.editor
    wait_until(lambda: editor._loaded)
    editor.username.setText('taken')
    editor.save_button.click()
    wait_until(lambda: not editor.requests.busy)
    assert '已被使用' in editor.status.text() and editor.isVisible()
    editor.username.setText('new_fish')
    editor.pending_avatar = prepared
    editor.save_button.click()
    wait_until(lambda: not editor.requests.busy)
    assert not editor.isVisible()
    assert card.title.text() == 'new_fish' and card.avatar.value == prepared
    card.more.click()
    wait_until(lambda: card.editor._loaded)
    assert card.editor.username.text() == 'new_fish'
    assert card.editor.pending_avatar == prepared
    # 没有「恢复默认头像」入口，重开编辑器不会把已保存的头像清空。
    assert card.editor.avatar.value == prepared
    assert card.avatar.value == prepared
    card.editor.reject()
    card.close()


def test_editor_connection_failure_can_retry_and_cancel(app):
    account = AuthAccount(uid='test', username='fish')
    class Manager:
        failed = True
        def profile(self, changes=None):
            if self.failed:
                raise ValueError('连接失败')
            return account
    class Store:
        auth = Manager()
    editor = ProfileEditor(Store(), account)
    editor.show()
    wait_until(lambda: not editor.requests.busy and editor.save_button.text() == '重新连接')
    assert not editor.username.isEnabled()
    Store.auth.failed = False
    editor.save_button.click()
    wait_until(lambda: editor._loaded)
    assert editor.username.isEnabled()
    editor.reject()


@pytest.mark.parametrize('mode', ['dark', 'light'])
@pytest.mark.parametrize('delayed', [False, True], ids=['fast-sync', 'slow-sync'])
def test_editor_keeps_geometry_through_sync_and_save_error(app, mode, delayed):
    account = AuthAccount(uid='test', username='fish', email='example@example.com')
    sync_ready = threading.Event()
    save_ready = threading.Event()
    if not delayed:
        sync_ready.set()

    class Manager:
        def profile(self, changes=None):
            if changes:
                assert save_ready.wait(3)
                raise ValueError('该用户名已被使用，请换一个。')
            assert sync_ready.wait(3)
            return account

    class Store:
        auth = Manager()

    old_theme = theme.current()
    theme.set_theme(mode, app=app)
    editor = ProfileEditor(Store(), account)
    try:
        editor.show()
        geometry = editor.geometry()
        fields = [editor.username_field, editor.email_card, editor.save_button]
        positions = [item.geometry() for item in fields]
        if delayed:
            wait_until(lambda: editor.requests.busy)
            QTest.qWait(30)
            assert not editor._loaded
        sync_ready.set()
        wait_until(lambda: editor._loaded)
        QTest.qWait(30)  # 包括提示清空后排队的 adjustSize。
        assert editor.geometry() == geometry
        assert [item.geometry() for item in fields] == positions
        editor.username.setText('taken')
        editor.save_button.click()
        QTest.qWait(30)
        assert editor.geometry() == geometry
        assert [item.geometry() for item in fields] == positions
        save_ready.set()
        wait_until(lambda: not editor.requests.busy)
        QTest.qWait(30)
        assert '已被使用' in editor.status.text()
        assert editor.geometry() == geometry
        assert [item.geometry() for item in fields] == positions
    finally:
        sync_ready.set()
        save_ready.set()
        wait_until(lambda: not editor.requests.busy)
        editor.reject()
        editor.deleteLater()
        theme.set_theme(old_theme, app=app)
