"""Browser lifecycle recovery must not replay uncertain website actions."""
import asyncio
from concurrent.futures import Future, TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent
from codepulse.automation.browser import BrowserWorker
from codepulse.automation.client import AutomationError, AutomationUnavailable, request, ensure_service
from codepulse.automation.errors import AutomationPreconditionError
from codepulse.execution import ExecutionJournal, RecoveryBlocked, mutation_uncertain
from codepulse.llm import ToolCallComplete
from codepulse.tool import new_default_registry


def context(connected=True):
    return SimpleNamespace(browser=SimpleNamespace(is_connected=lambda: connected), pages=[])


def install(worker, project, ctx, headless=True):
    worker.contexts[project] = ctx
    worker.pages[project] = {}
    worker.current[project] = 'old-page'
    worker.headless[project] = headless


def test_browser_discards_disconnected_context_before_checking_display_mode(tmp_path):
    worker = BrowserWorker(tmp_path)
    project = str(tmp_path)
    try:
        install(worker, project, context(False))
        worker._call(project, 'browser', {'action': 'close'})
        assert not any(project in mapping for mapping in
                       (worker.contexts, worker.pages, worker.current, worker.headless))
        assert worker._call(project, 'browser', {'action': 'close'})['closed']
    finally:
        worker.executor.shutdown(wait=False)


@pytest.mark.parametrize('disconnected', [False, True])
def test_browser_close_only_succeeds_after_confirming_disconnection(tmp_path, disconnected):
    worker = BrowserWorker(tmp_path)
    project = str(tmp_path)
    ctx = context()
    def close():
        ctx.browser.is_connected = lambda: not disconnected
        raise RuntimeError('close failed')
    ctx.close = close
    install(worker, project, ctx)
    try:
        if disconnected:
            assert worker._call(project, 'browser', {'action': 'close'})['closed']
            assert project not in worker.contexts
        else:
            with pytest.raises(RuntimeError, match='close failed'):
                worker._call(project, 'browser', {'action': 'close'})
            assert worker.contexts[project] is ctx
    finally:
        worker.executor.shutdown(wait=False)


class TargetClosedError(Exception):
    """Stands in for Playwright's error when the browser vanished under us."""


def _raise(error):
    def fail(*_args, **_kwargs):
        raise error
    return fail


def test_vanished_browser_reports_an_actionable_precondition(tmp_path):
    worker = BrowserWorker(tmp_path)
    project = str(tmp_path)
    ctx = context()
    ctx.new_page = _raise(TargetClosedError('Target page, context or browser has been closed'))
    worker._start = lambda *a, **k: ctx
    install(worker, project, ctx)
    try:
        with pytest.raises(AutomationPreconditionError, match='浏览器已被关闭'):
            worker._call(project, 'browser', {'action': 'open', 'url': 'http://localhost/'})
        assert project not in worker.contexts
    finally:
        worker.executor.shutdown(wait=False)


def test_close_after_the_browser_vanished_counts_as_closed(tmp_path):
    worker = BrowserWorker(tmp_path)
    project = str(tmp_path)
    ctx = context()
    ctx.close = _raise(TargetClosedError('already closed'))
    install(worker, project, ctx)
    try:
        assert worker._call(project, 'browser', {'action': 'close'})['closed']
        assert project not in worker.contexts
    finally:
        worker.executor.shutdown(wait=False)


@pytest.mark.parametrize('already_closed', [False, True])
def test_closing_vanished_tab_keeps_other_browser_pages(tmp_path, already_closed):
    worker = BrowserWorker(tmp_path)
    project = str(tmp_path)
    target = SimpleNamespace(is_closed=lambda: already_closed,
                             close=_raise(TargetClosedError('already closed')))
    remaining = SimpleNamespace(is_closed=lambda: False)
    ctx = context()
    ctx.pages = [target, remaining]
    install(worker, project, ctx)
    worker.pages[project] = {'target': target, 'remaining': remaining}
    try:
        result = worker._call(project, 'browser', {'action': 'close', 'page_id': 'target'})
        assert result == {'status': 'ok', 'closed': True}
        assert worker.contexts[project] is ctx
        assert worker.pages[project]['remaining'] is remaining
        if already_closed:
            assert 'target' not in worker.pages[project]
    finally:
        worker.executor.shutdown(wait=False)


def test_mutation_after_the_browser_vanished_is_not_replayed(tmp_path):
    worker = BrowserWorker(tmp_path)
    project = str(tmp_path)
    page = SimpleNamespace(get_by_text=lambda *a, **k: SimpleNamespace(
        count=_raise(TargetClosedError('gone'))))
    worker._page = lambda *a: ('page', page)
    try:
        with pytest.raises(AutomationError) as failure:
            worker._call(project, 'browser',
                         {'action': 'click', 'locator': {'by': 'text', 'value': 'Submit'}})
        assert '不要直接重放' in str(failure.value)
    finally:
        worker.executor.shutdown(wait=False)


def test_delayed_close_event_cannot_forget_a_new_context(tmp_path):
    worker = BrowserWorker(tmp_path)
    old, new = context(), context()
    try:
        install(worker, 'project', new)
        worker._forget('project', old)
        assert worker.contexts['project'] is new
        worker._forget('project', new)
        assert not worker.headless
    finally:
        worker.executor.shutdown(wait=False)


def test_timed_out_browser_action_keeps_worker_busy_until_it_finishes(tmp_path, monkeypatch):
    worker = BrowserWorker(tmp_path)
    future = Future()
    future.set_running_or_notify_cancel()
    def timed_out(**_):
        raise TimeoutError()
    monkeypatch.setattr(future, 'result', timed_out)
    monkeypatch.setattr(worker.executor, 'submit', lambda *a: future)
    try:
        from codepulse.automation.errors import AutomationError
        with pytest.raises(AutomationError, match='超时'):
            worker.call('project', 'browser', {'action': 'close'})
        with pytest.raises(AutomationPreconditionError, match='正在执行'):
            worker.call('project', 'browser', {'action': 'close'})
        future.set_result({'closed': True})
        assert not worker.call_lock.locked()
    finally:
        worker.executor.shutdown(wait=False)


def test_page_closing_after_click_is_not_a_retryable_precondition(tmp_path, monkeypatch):
    worker = BrowserWorker(tmp_path)
    clicked = []
    worker._page = lambda *a: ('page', object())
    worker._locator = lambda *a: SimpleNamespace(click=lambda: clicked.append(True))
    def snapshot(*a):
        raise AutomationPreconditionError('当前工作区尚未打开浏览器')
    worker._snapshot = snapshot
    monkeypatch.setattr('codepulse.tool.automation.call', lambda tool, project, args: worker._call(project, tool, args))
    agent, _ = agent_for(tmp_path)
    args = {'action': 'click', 'locator': {'by': 'text', 'value': 'Submit'}}
    try:
        result = execute(agent, 1, args)
        assert result.code == 'automation_error' and mutation_uncertain(result)
        assert execute(agent, 2, args).code == 'recovery_required'
        assert clicked == [True]
    finally:
        worker.executor.shutdown(wait=False)


def test_rpc_preserves_browser_precondition_code(tmp_path):
    home = tmp_path / 'rpc'
    try:
        ensure_service(home=home)
        with pytest.raises(AutomationError) as failure:
            request('browser_snapshot', tmp_path, home=home)
        assert failure.value.code == 'automation_precondition'
        assert '尚未打开' in str(failure.value)
    finally:
        request('shutdown', tmp_path, home=home)


def test_real_browser_recovery_survives_a_service_process_restart(tmp_path):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).exists():
            pytest.skip('Chromium is not installed')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(b'<title>Restart recovery</title><button>Start</button>')

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = tmp_path / 'rpc'
    args = {'action': 'open', 'url': f'http://127.0.0.1:{server.server_port}', 'headless': True}
    try:
        before = ensure_service(home=home)['pid']
        assert request('browser', tmp_path, args, home=home)['title'] == 'Restart recovery'
        with pytest.raises(AutomationError) as conflict:
            request('browser', tmp_path, {**args, 'headless': False}, home=home)
        assert conflict.value.code == 'automation_precondition'
        request('browser', tmp_path, {'action': 'close'}, home=home)
        request('shutdown', tmp_path, home=home)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                request('health', tmp_path, home=home, timeout=1)
            except AutomationUnavailable:
                break
            time.sleep(.05)
        else:
            pytest.fail('Browser service failed to stop')
        assert ensure_service(home=home)['pid'] != before
        with pytest.raises(AutomationError) as missing:
            request('browser_snapshot', tmp_path, home=home)
        assert missing.value.code == 'automation_precondition'
        assert request('browser', tmp_path, args, home=home)['title'] == 'Restart recovery'
        request('browser', tmp_path, {'action': 'close'}, home=home)
        assert request('browser', tmp_path, args, home=home)['title'] == 'Restart recovery'
    finally:
        try:
            request('shutdown', tmp_path, home=home, timeout=3)
        except AutomationUnavailable:
            pass
        server.shutdown()
        server.server_close()


def agent_for(root):
    agent = Agent(SimpleNamespace(name='offline', model='offline', context_window=200_000),
                  new_default_registry(root), 'offline test')
    journal = agent.execution_journal = ExecutionJournal(root)
    agent.execution_id = journal.begin([], {})
    return agent, journal


def execute(agent, number, arguments):
    return asyncio.run(agent._execute_with_project_rules(
        ToolCallComplete(str(number), 'browser', arguments)))


def test_invalid_browser_url_is_rejected_before_rpc_and_can_be_corrected(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr('codepulse.tool.automation.call', lambda *a: calls.append(a) or {'status': 'ok'})
    agent, journal = agent_for(tmp_path)
    invalid = execute(agent, 1, {'action': 'open', 'url': 'file:///C:/game.html'})
    assert invalid.code == 'invalid_arguments' and not mutation_uncertain(invalid)
    assert not calls
    assert not execute(agent, 2, {'action': 'open', 'url': 'http://localhost/game.html'}).is_error
    assert journal.get(agent.execution_id)['steps'][0]['status'] == 'failed'


def test_mode_conflict_close_and_same_open_recover_without_a_retry_lock(tmp_path, monkeypatch):
    calls = []
    def rpc(_, project, args):
        calls.append(args['action'])
        if len(calls) == 1:
            raise AutomationPreconditionError('当前浏览器的显示模式不同，请先 close 再 open')
        return {'closed': True} if args['action'] == 'close' else {'status': 'ok', 'page_id': 'new'}
    monkeypatch.setattr('codepulse.tool.automation.call', rpc)
    agent, journal = agent_for(tmp_path)
    args = {'action': 'open', 'url': 'http://localhost/game.html', 'headless': True}
    conflict = execute(agent, 1, args)
    assert conflict.code == 'automation_precondition' and not mutation_uncertain(conflict)
    assert not execute(agent, 2, {'action': 'close'}).is_error
    assert not execute(agent, 3, args).is_error
    assert calls == ['open', 'close', 'open']
    assert [s['status'] for s in journal.get(agent.execution_id)['steps']] == ['failed', 'completed', 'completed']


@pytest.mark.parametrize('close_args,confirmed', [({'action': 'close'}, True),
                                                ({'action': 'close', 'page_id': 'one'}, False),
                                                ({'action': 'close'}, False)])
def test_only_confirmed_full_close_releases_an_uncertain_open(tmp_path, monkeypatch, close_args, confirmed):
    calls = []
    def rpc(_, project, args):
        calls.append(args['action'])
        if len(calls) == 1:
            raise ValueError('navigation completed, snapshot failed')
        if args['action'] == 'close':
            return {'closed': confirmed or bool(args.get('page_id'))}
        return {'status': 'ok', 'page_id': 'new'}
    monkeypatch.setattr('codepulse.tool.automation.call', rpc)
    agent, journal = agent_for(tmp_path)
    args = {'action': 'open', 'url': 'http://localhost/game.html'}
    assert mutation_uncertain(execute(agent, 1, args))
    assert not execute(agent, 2, close_args).is_error
    retried = execute(agent, 3, args)
    assert (not retried.is_error) is confirmed
    if confirmed:
        assert calls == ['open', 'close', 'open']
        assert journal.get(agent.execution_id)['steps'][0]['status'] == 'superseded'
        journal.checkpoint(agent.execution_id, [], status='interrupted')
        journal.restore(agent.execution_id)
    else:
        assert calls == ['open', 'close'] and retried.code == 'recovery_required'


def test_confirmed_close_recovery_is_persisted_for_a_fresh_python_process(tmp_path, monkeypatch):
    calls = []
    def rpc(_, project, args):
        calls.append(args['action'])
        if args['action'] == 'open':
            raise ValueError('navigation completed but response was lost')
        return {'closed': True}
    monkeypatch.setattr('codepulse.tool.automation.call', rpc)
    agent, journal = agent_for(tmp_path)
    assert execute(agent, 1, {'action': 'open', 'url': 'http://localhost/'}).is_error
    assert not execute(agent, 2, {'action': 'close'}).is_error
    journal.checkpoint(agent.execution_id, [], status='interrupted')
    code = '''
import json,sys
from codepulse.execution import ExecutionJournal
journal=ExecutionJournal(sys.argv[1])
_, run=journal.restore(sys.argv[2])
assert [step['status'] for step in run['steps']]==['superseded','completed']
assert not journal.completed_mutations(sys.argv[2])
print('PERSISTED_RECOVERY_OK')
'''
    checked = subprocess.run([sys.executable, '-c', code, str(tmp_path), agent.execution_id],
                             capture_output=True, text=True, timeout=20)
    assert checked.returncode == 0, checked.stderr
    assert 'PERSISTED_RECOVERY_OK' in checked.stdout


def test_closing_browser_does_not_release_uncertain_form_submission(tmp_path, monkeypatch):
    calls = []
    def rpc(_, project, args):
        calls.append(args['action'])
        if args['action'] == 'click':
            raise ValueError('submitted but snapshot failed')
        return {'closed': True}
    monkeypatch.setattr('codepulse.tool.automation.call', rpc)
    agent, journal = agent_for(tmp_path)
    args = {'action': 'click', 'locator': {'by': 'text', 'value': 'Submit'}}
    assert mutation_uncertain(execute(agent, 1, args))
    assert not execute(agent, 2, {'action': 'close'}).is_error
    assert execute(agent, 3, args).code == 'recovery_required'
    assert calls == ['click', 'close']
    with pytest.raises(RecoveryBlocked):
        journal.restore(agent.execution_id)


def test_full_close_can_be_retried_after_transport_failure(tmp_path, monkeypatch):
    calls = []
    def rpc(*args):
        calls.append(args)
        if len(calls) == 1:
            raise ValueError('response lost')
        return {'closed': True}
    monkeypatch.setattr('codepulse.tool.automation.call', rpc)
    agent, journal = agent_for(tmp_path)
    args = {'action': 'close'}
    assert execute(agent, 1, args).is_error
    assert not execute(agent, 2, args).is_error
    assert len(calls) == 2
    journal.restore(agent.execution_id)


def test_resume_does_not_cache_browser_pages_that_were_closed(tmp_path):
    agent, journal = agent_for(tmp_path)
    first = ToolCallComplete('open', 'browser', {'action': 'open', 'url': 'http://localhost/'})
    close = ToolCallComplete('close', 'browser', {'action': 'close'})
    click = ToolCallComplete('click', 'browser', {'action': 'click', 'locator': {'by': 'text', 'value': 'Save'}})
    from codepulse.tool import Result
    for call in (first, click, close):
        journal.intent(agent.execution_id, call, False)
        journal.complete(agent.execution_id, call, Result('{}', verification=(
            {'status': 'passed', 'scope': 'browser_closed'} if call is close else None)))
    cached = journal.completed_mutations(agent.execution_id)
    assert len(cached) == 1
    import hashlib
    from codepulse.execution import encoded
    assert next(iter(cached)) == hashlib.sha256(encoded([click.tool_name, click.arguments]).encode()).hexdigest()
    assert json.loads(next(iter(cached.values()))['content']) == {}
