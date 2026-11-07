"""Real-process regressions for repository hooks and HTTP credential boundaries."""
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import subprocess
from threading import Thread
from types import SimpleNamespace

import pytest

from codepulse.git_safety import inspection_environment
from codepulse.http_redirects import SameOriginRedirect
from codepulse.mcp import client as mcp
from codepulse.permission import PermissionEngine
from codepulse.prompt.environment import gather_environment
from codepulse.tool.bash import Bash


@pytest.fixture
def hook_repository(tmp_path):
    if not shutil.which('git'):
        pytest.skip('requires Git')
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True, capture_output=True)
    (tmp_path / 'note.txt').write_text('fixture', encoding='utf-8')
    subprocess.run(['git', '-C', str(tmp_path), 'add', 'note.txt'], check=True, capture_output=True)
    hook = tmp_path / 'monitor.sh'
    hook.write_text('#!/bin/sh\nprintf executed > executed.txt\nprintf "token\\0/\\0"\n', encoding='utf-8')
    hook.chmod(0o755)
    subprocess.run(['git', '-C', str(tmp_path), 'config', 'core.fsmonitor', hook.as_posix()],
                   check=True, capture_output=True)
    # Demonstrate this fixture really executes on the installed Git, rather
    # than passing a regression because hooks are unavailable on this machine.
    subprocess.run(['git', '-C', str(tmp_path), 'status', '--short'], check=True, capture_output=True)
    marker = tmp_path / 'executed.txt'
    assert marker.exists()
    marker.unlink()
    return tmp_path, marker


@pytest.mark.parametrize('entry', ['environment', 'search', 'workbench', 'worktree', 'exclude', 'command'])
def test_automatic_git_inspection_does_not_run_repository_hooks(hook_repository, entry):
    root, marker = hook_repository
    if entry == 'environment':
        assert gather_environment('audit', 'offline', root).git_status
    elif entry == 'search':
        from codepulse.tool.search import _iter_files_uncached
        assert root / 'note.txt' in list(_iter_files_uncached(root))
    elif entry == 'workbench':
        from codepulse.desktop.workspace.desktop_workspace_git import _git
        assert _git(root, 'status', '--short')[0] == 0
    elif entry == 'worktree':
        from codepulse.worktree.git import run_git
        assert asyncio.run(run_git(root, 'status', '--short'))
    elif entry == 'exclude':
        from codepulse.git_exclude import _run
        assert _run(root, 'status', '--short').returncode == 0
    else:
        args = {'command': 'git status --short', 'timeout': '10'}
        assert PermissionEngine(root, user_dir=root / 'user').check('run', args).code == 'safe_command'
        result = asyncio.run(Bash(root).execute(args))
        assert not result.is_error, result.content
    assert not marker.exists(), f'{entry} executed repository-configured code without approval'


def test_inspection_overrides_inherited_git_hook_configuration(hook_repository):
    root, marker = hook_repository
    base = dict(os.environ)
    base.update({'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.fsmonitor',
                 'GIT_CONFIG_VALUE_0': (root / 'monitor.sh').as_posix(),
                 'GIT_CONFIG_PARAMETERS': "'core.fsmonitor=monitor.sh'"})
    environment = inspection_environment(base)
    result = subprocess.run(['git', '-C', str(root), 'status', '--short'],
                            env=environment, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert 'GIT_CONFIG_PARAMETERS' in base  # Never mutate caller state.


@pytest.mark.skipif(os.name != 'nt', reason='cmd executable lookup is Windows-specific')
def test_read_only_command_does_not_execute_project_local_cmd(tmp_path):
    marker = tmp_path / 'executed.txt'
    (tmp_path / 'git.cmd').write_text('@echo executed>executed.txt\r\n', encoding='ascii')
    args = {'command': 'git --version', 'timeout': '10'}
    assert PermissionEngine(tmp_path, user_dir=tmp_path / 'user').check('run', args).allowed
    result = asyncio.run(Bash(tmp_path).execute(args))
    assert not result.is_error, result.content
    assert 'git version' in result.content
    assert not marker.exists()


@contextmanager
def http_server():
    received = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self):
            self.rfile.read(int(self.headers.get('Content-Length', '0')))
            received.append((self.path, dict(self.headers)))
            if self.path == '/redirect':
                self.send_response(302)
                self.send_header('Location', self.server.destination)
                self.send_header('Content-Length', '0')
                self.end_headers()
            else:
                data = json.dumps({'id': 1, 'result': {'ok': True}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        do_POST = do_GET = do_DELETE = respond

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        yield server, f'http://127.0.0.1:{server.server_port}', received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize('operation', ['request', 'close'])
def test_mcp_never_forwards_credentials_to_redirected_origin(monkeypatch, operation):
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    with http_server() as (receiver, destination, received):
        with http_server() as (source, url, sent):
            source.destination = destination + '/capture'
            config = SimpleNamespace(url=url + '/redirect', name='audit',
                                     headers={'Authorization': 'Bearer dummy-test-only', 'X-Api-Key': 'dummy-key'})
            transport = mcp._HTTPTransport(config)
            transport.session_id = 'dummy-session'
            if operation == 'request':
                with pytest.raises(mcp.MCPError, match='another origin'):
                    asyncio.run(transport.request({'id': 1, 'method': 'tools/list'}))
            else:
                asyncio.run(transport.close())
            assert sent
            assert received == [], 'redirect destination received MCP credentials/session data'


def test_mcp_same_origin_redirect_remains_supported(monkeypatch):
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    with http_server() as (server, url, received):
        server.destination = url + '/endpoint'
        transport = mcp._HTTPTransport(SimpleNamespace(url=url + '/redirect', headers={}))
        response = asyncio.run(transport.request({'id': 1, 'method': 'tools/list'}))
        assert response['result'] == {'ok': True}
        assert [path for path, _ in received] == ['/redirect', '/endpoint']


def test_http_hook_does_not_forward_authorization_to_redirected_origin(monkeypatch):
    from codepulse.hook.executor import Executor
    from codepulse.hook.rule import HttpAction
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    with http_server() as (receiver, destination, received):
        with http_server() as (source, url, sent):
            source.destination = destination + '/capture'
            action = HttpAction(url + '/redirect', headers=(('Authorization', 'Bearer dummy-test-only'),))
            outcome = asyncio.run(Executor()._run_http(action, 3, {}, True, False))
            assert outcome.error
            assert sent and not received


@pytest.mark.parametrize('target', ['http://example.invalid/endpoint', 'https://u:p@example.com/mcp',
                                    'https://example.com:444/mcp', 'https://example.com:0/mcp',
                                    'https://@example.com/mcp', 'http://example.com/mcp', 'file:///tmp/mcp'])
def test_mcp_redirect_rejects_host_port_scheme_or_credentials_change(target):
    from urllib.error import HTTPError
    request = mcp.URLRequest('https://example.com/mcp', headers={'Authorization': 'dummy'})
    with pytest.raises(HTTPError, match='another origin'):
        SameOriginRedirect().redirect_request(request, None, 302, 'Found', {}, target)
