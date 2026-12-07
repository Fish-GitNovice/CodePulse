"""Agent preview requests must reach the embedded browser and report real results."""
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event as ThreadEvent, Thread
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_loop
from codepulse.agent import Event
from codepulse.desktop.desktop_events import EventScope, PreviewRequested
from codepulse.desktop.chat.desktop_runs import DesktopRuns
from codepulse.permission import PermissionEngine
from codepulse.prompt.capabilities import render_capabilities
from codepulse.tool import new_default_registry
from codepulse.tool.preview import OpenPreview


class ImmediateLoop:
    def call_soon_threadsafe(self, callback):
        callback()


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    config = SimpleNamespace(providers=[SimpleNamespace(name='local', model='offline')])
    monkeypatch.setattr(desktop_glass, 'load', lambda _: config)
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.user_config_path = tmp_path / 'user-config.yaml'
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.fixture
def frontend_gate():
    return ThreadEvent()


@pytest.fixture
def frontend(frontend_gate):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == '/pending':
                frontend_gate.wait(timeout=10)
            if self.path == '/redirect':
                self.send_response(302)
                self.send_header('Location', '/app')
                self.end_headers()
                return
            body = b'<title>Project frontend</title><h1>Library frontend</h1>'
            self.send_response(404 if self.path == '/missing' else 200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}'
    frontend_gate.set()
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def pump(window, condition, timeout=30):
    deadline = time.monotonic()+timeout
    while not condition() and time.monotonic() < deadline:
        window._drain()
        QTest.qWait(10)
    assert condition(), 'preview did not settle'


@pytest.mark.parametrize('path, final_path', [('/app', '/app'), ('/redirect', '/app'),
                                          ('/missing', '/missing'), ('', '/'), ('/app#books', '/app#books')])
def test_agent_tool_loads_only_inside_right_panel(window, frontend, path, final_path, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail('Embedded preview must not launch an independent/system browser')
    monkeypatch.setattr('codepulse.tool.automation.call', forbidden)
    monkeypatch.setattr('codepulse.desktop.workspace.desktop_workspace_browser.QDesktopServices.openUrl', forbidden)
    registry = new_default_registry(window.project)
    registry.register(OpenPreview(window.project, window.messages.bind(), sandbox=registry.sandbox))
    workspace = window.file_workspace
    workspace.set_open(False)
    with ThreadPoolExecutor(max_workers=1) as workers:
        work = workers.submit(asyncio.run, registry.execute('open_preview', {'url': frontend+path}))
        pump(window, work.done)
        result = work.result()
    assert workspace.isVisible()
    assert workspace._tab_kind(workspace.tabs.currentIndex()) == workspace.TAB_BROWSER
    assert workspace.pages.currentWidget() is workspace.browser_page
    payload = json.loads(result.content)
    assert payload['target'] == 'panel' and payload['requested_url'] == frontend+(path or '/')
    assert not workspace.browser_page._preview_timer.isActive()
    if path == '/missing':
        assert result.is_error and result.code == 'preview_load_failed'
    else:
        assert not result.is_error and payload['status'] == 'loaded'
        assert payload['title'] == 'Project frontend'
        assert payload['url'] == frontend+final_path
        assert workspace.browser_page.view.url().toString() == frontend+final_path
        assert workspace.browser_page.pages.currentWidget() is workspace.browser_page.view


def request(window, **changes):
    values = dict(url='http://localhost:5173', future=Future(), loop=ImmediateLoop(),
                  scope=EventScope.session(window.session_controller.identity))
    values.update(changes)
    return PreviewRequested(**values)


def test_stale_and_cancelled_requests_do_not_open_a_panel(window, monkeypatch):
    def forbidden(*args):
        pytest.fail('Stale preview must not touch the current browser')
    monkeypatch.setattr(window.file_workspace, 'open_preview', forbidden)
    stale = request(window, scope=EventScope(window.project, 'other-session', 'other-generation'))
    window.messages.put(stale)
    pump(window, stale.future.done)
    assert stale.future.result()['code'] == 'preview_scope_changed'
    cancelled = request(window)
    cancelled.future.cancel()
    window.messages.put(cancelled)
    window._drain()


def test_inactive_running_session_rejects_preview_instead_of_replaying_it(window):
    item = request(window)
    pending = []
    run = SimpleNamespace(controller=SimpleNamespace(identity=window.session_controller.identity), pending=pending)
    routes = DesktopRuns(window)
    routes.find = lambda *_: run
    assert routes.route(item)
    assert item.future.result()['code'] == 'preview_session_inactive'
    assert pending == []


def test_missing_component_and_timeout_never_report_success(window, monkeypatch):
    browser = window.file_workspace.browser_page
    monkeypatch.setattr(browser, '_ensure_view', lambda: False)
    unavailable = request(window)
    window.file_workspace.open_preview(unavailable)
    assert unavailable.future.result()['code'] == 'preview_unavailable'
    assert browser._preview_request is None
    timed_out = request(window)
    browser._preview_request = timed_out
    browser._preview_timer.timeout.emit()
    assert timed_out.future.result()['code'] == 'preview_timeout'
    assert browser._preview_request is None


def test_switching_project_or_closing_rejects_pending_preview(window):
    browser = window.file_workspace.browser_page
    first = request(window)
    browser._preview_request = first
    browser.sync_project(window.project)
    assert first.future.result()['code'] == 'preview_scope_changed'
    second = request(window)
    browser._preview_request = second
    browser.shutdown()
    assert second.future.result()['code'] == 'preview_closed'


def test_overlapping_requests_only_confirm_the_current_navigation(window, frontend):
    workspace = window.file_workspace
    first = request(window, url=frontend+'/app')
    second = request(window, url=frontend+'/redirect')
    workspace.open_preview(first)
    workspace.open_preview(second)
    assert first.future.result()['code'] == 'preview_superseded'
    pump(window, second.future.done)
    assert second.future.result()['status'] == 'loaded'
    assert second.future.result()['url'] == frontend+'/app'


@pytest.mark.parametrize('change', ['hide', 'session'])
def test_preview_does_not_claim_current_visible_result_after_user_navigates(window, frontend, frontend_gate, change):
    if change == 'session':
        window.session_controller.create_empty()
        window.conversation.add_user('旧会话')
        window.conversation.add_assistant('已有回复')
    item = request(window, url=frontend+'/pending')
    workspace = window.file_workspace
    workspace.open_preview(item)
    if change == 'hide':
        workspace.set_open(False)
    else:
        window.sidebar_navigation.new_chat()
    frontend_gate.set()
    pump(window, item.future.done)
    assert item.future.result()['status'] == 'error'
    assert item.future.result()['code'] in {'preview_not_visible', 'preview_scope_changed'}


@pytest.mark.parametrize('args', [{'url': 'file:///C:/secret.html'}, {'url': 'javascript:alert(1)'},
                                 {'url': 'http://user:secret@localhost:5173'}, {'url': ''},
                                 {'url': 'http://localhost:5173\n'}, {'url': 'http://localhost:5173', 'target': 'external'}])
def test_preview_rejects_invalid_arguments_before_any_ui_event(tmp_path, args):
    sink = SimpleNamespace(put=lambda _: pytest.fail('Invalid input reached UI'))
    tool = OpenPreview(tmp_path, sink)
    result = asyncio.run(tool.execute(args))
    assert result.is_error and result.code == 'invalid_arguments'


def test_preview_uses_browser_permission_boundary_and_desktop_only_capability(tmp_path):
    args = {'url': 'http://localhost:5173'}
    engine = PermissionEngine(tmp_path, mode='default')
    assert engine.check('open_preview', args).effect == 'ask'
    engine.allow_for_session('open_preview', args)
    assert engine.check('open_preview', args).effect == 'allow'
    assert engine.check('open_preview', {'url': 'http://localhost:8080'}).effect == 'ask'
    engine.set_mode('plan')
    assert engine.check('open_preview', args).effect == 'deny'
    engine.set_mode('bypassPermissions')
    assert engine.check('open_preview', args).effect == 'allow'
    assert engine.check('open_preview', {'url': 'javascript:x'}).effect == 'deny'
    assert new_default_registry(tmp_path).get('open_preview') is None
    assert 'open_preview' not in render_capabilities(['browser'])
    prompt = render_capabilities(['browser', 'open_preview'])
    assert '右侧面板' in prompt and '不得用独立 browser' in prompt


@pytest.mark.parametrize('browser_enabled', [True, False])
def test_real_turn_registers_preview_without_requiring_settings_migration(window, monkeypatch, browser_enabled):
    registries = []
    class Agent:
        def __init__(self, provider, registry, *_args, **kwargs):
            self.cwd = kwargs['cwd']
            registries.append(registry)

        async def run(self, conversation):
            conversation.add_assistant('done')
            yield Event(text='done', done=True)
    monkeypatch.setattr(desktop_loop, 'Agent', Agent)
    monkeypatch.setattr(desktop_loop, 'new_provider', lambda _: object())
    if not browser_enabled:
        window.enabled_tools = tuple(name for name in window.enabled_tools if name != 'browser')
    window._begin_turn('预览项目')
    pump(window, lambda: bool(registries) and not window.busy)
    assert (registries[0].get('open_preview') is not None) == browser_enabled
