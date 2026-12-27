import asyncio
import json
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry
from codepulse.tool.static_preview import previews
from codepulse.ui_test import run_plan


@pytest.fixture(autouse=True)
def stop_previews():
    yield
    previews.close()


@pytest.fixture
def frontend(tmp_path):
    source = '''<!DOCTYPE html><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>UI test fixture</title><link rel="icon" href="data:,">
    <body tabindex="0"><button id="start">Start</button><div id="state">menu</div>
    <div id="position">0</div><div id="frame" style="max-width:480px;overflow:hidden">
    <canvas id="canvas" width="480" height="120" style="width:100%;height:auto"></canvas></div>
    <script>
    document.querySelector('#start').onclick = () => document.querySelector('#state').textContent='playing';
    addEventListener('keydown', event => {
      if(event.code==='ArrowRight') {event.preventDefault();document.querySelector('#position').textContent='37';}
    });
    </script>'''
    (tmp_path/'game.html').write_text(source, encoding='utf-8')
    tool = new_default_registry(tmp_path)
    result = asyncio.run(tool.execute('start_preview', {'path': 'game.html'}))
    assert not result.is_error, result.content
    return json.loads(result.content)['url'], tool


def plan():
    return {'steps': [
        {'action': 'click', 'selector': '#start'},
        {'action': 'expect', 'selector': '#state', 'text': 'playing', 'name': '开始后进入游戏'},
        {'action': 'press', 'key': 'ArrowRight', 'duration_ms': 60},
        {'action': 'expect', 'selector': '#position', 'text': '37', 'name': '方向键实际改变位置'}]}


def test_preview_is_probed_reused_and_reads_current_bytes(frontend, tmp_path):
    url, registry = frontend
    repeated = asyncio.run(registry.execute('start_preview', {'path': 'game.html'}))
    assert json.loads(repeated.content)['url'] == url
    assert json.loads(repeated.content)['reused'] is True
    (tmp_path/'game.html').write_text('<title>updated</title>', encoding='utf-8')
    with urlopen(url, timeout=3) as response:
        assert response.read() == b'<title>updated</title>'
        assert response.headers['Cache-Control'] == 'no-store'


def test_preview_directory_listing_and_hidden_files_are_not_served(frontend, tmp_path):
    url, _ = frontend
    (tmp_path/'.env').write_text('private', encoding='utf-8')
    for path in ['', '.env']:
        with pytest.raises(HTTPError) as caught:
            urlopen(url.rsplit('/', 1)[0] + '/' + path, timeout=3)
        assert caught.value.code == 403


def test_preview_respects_project_scope_and_plan_mode(tmp_path):
    engine = PermissionEngine(tmp_path, mode='default', user_dir=tmp_path/'user')
    assert engine.check('start_preview', {'path': 'game.html'}).effect == 'allow'
    assert engine.check('start_preview', {'path': str(tmp_path.parent/'outside.html')}).effect == 'deny'
    assert engine.check('start_preview', {'path': 'package.json'}).effect == 'deny'
    engine.set_mode('plan')
    assert engine.check('start_preview', {'path': 'game.html'}).effect == 'deny'


def test_browser_plan_runs_real_actions_and_both_viewports(frontend, tmp_path):
    url, _ = frontend
    report = run_plan(url, plan(), tmp_path/'shots')
    assert [v['width'] for v in report['viewports']] == [1280, 390]
    assert all(len(v['checks']) == 3 for v in report['viewports'])
    assert all([s['kind'] for s in v['screenshots']] == ['initial', 'full_page']
               for v in report['viewports'])
    from codepulse.ui_quality import ui_test_evidence
    from codepulse.tool.base import Result
    payload = {'exit_code': 0, 'stdout': 'CODEPULSE_UI_TEST=' + json.dumps(report)}
    assert ui_test_evidence(Result(json.dumps(payload)), type(tmp_path))['url'] == url


def test_browser_plan_detects_original_fixed_canvas_clipping(frontend, tmp_path):
    url, _ = frontend
    entry = tmp_path/'game.html'
    entry.write_text(entry.read_text(encoding='utf-8').replace('width:100%;height:auto', 'width:480px;height:auto'),
                     encoding='utf-8')
    with pytest.raises(AssertionError, match='390px.*裁切'):
        run_plan(url, plan(), tmp_path/'shots')


def test_false_interaction_expectation_fails_in_real_browser(frontend, tmp_path):
    from playwright.sync_api import TimeoutError
    url, _ = frontend
    wrong = plan()
    wrong['steps'][-1] = {'action': 'expect', 'expression': 'false', 'name': 'wrong expectation'}
    with pytest.raises(TimeoutError):
        run_plan(url, wrong, tmp_path/'shots')


def test_captures_initial_regions_and_named_interaction_state(frontend, tmp_path):
    from PIL import Image
    url, _ = frontend
    entry = tmp_path / 'game.html'
    entry.write_text(entry.read_text(encoding='utf-8').replace(
        "document.querySelector('#state').textContent='playing'",
        "{ document.querySelector('#state').textContent='playing'; document.body.style.background='red'; }"),
        encoding='utf-8')
    workflow = plan()
    workflow['screenshot_selectors'] = ['#frame']
    workflow['steps'].append({'action': 'screenshot', 'name': '开始后的画布', 'selector': '#frame'})
    report = run_plan(url, workflow, tmp_path / 'shots')
    for viewport in report['viewports']:
        shots = viewport['screenshots']
        assert [s['kind'] for s in shots] == ['initial', 'full_page', 'region', 'state']
        assert shots[-1]['name'] == '开始后的画布'
        with Image.open(shots[0]['path']) as initial, Image.open(viewport['screenshot']) as final:
            assert initial.convert('RGB').getpixel((0, 0)) != final.convert('RGB').getpixel((0, 0))
    from codepulse.ui_quality import ui_test_evidence
    from codepulse.tool.base import Result
    report['viewports'][0]['screenshots'][2]['path'] = str(tmp_path / 'missing.png')
    payload = {'exit_code': 0, 'stdout': 'CODEPULSE_UI_TEST=' + json.dumps(report)}
    with pytest.raises(ValueError, match='截图缺失'):
        ui_test_evidence(Result(json.dumps(payload)), type(tmp_path))


def test_agent_end_to_end_uses_live_test_receipt_and_image_inputs(frontend, tmp_path):
    import os
    import shlex
    import subprocess
    import sys
    from pathlib import Path
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete

    _, registry = frontend
    source = (tmp_path/'game.html').read_text(encoding='utf-8')
    (tmp_path/'plan.json').write_text(json.dumps(plan()), encoding='utf-8')

    class Provider:
        name = model = 'offline'
        context_window = 128000
        capabilities = {'vision'}

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            index = len(self.requests)
            results = {result.tool_use_id: result for message in request.messages for result in message.tool_results}
            if index == 1:
                call = ToolCallComplete('write-game', 'write', {'path': 'game.html', 'content': source})
            elif index == 2:
                call = ToolCallComplete('preview', 'start_preview', {'path': 'game.html'})
            elif index == 3:
                url = json.loads(results['preview'].content)['url']
                argv = [sys.executable, '-m', 'codepulse.ui_test', url, '--plan', 'plan.json', '--output', 'shots']
                command = subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)
                call = ToolCallComplete('runtime', 'run', {'command': command,
                    'env': {'PYTHONPATH': str(Path(__file__).resolve().parents[1]/'src')}})
            elif index == 4:
                assert not results['runtime'].is_error, results['runtime'].content
                call = ToolCallComplete('verify', 'verify_task', {'checks': [
                    {'kind': 'ui', 'tool_id': 'runtime'},
                    {'kind': 'file_contains', 'path': 'game.html', 'contains': 'UI test fixture'}]})
            elif 5 <= index <= 10:
                assert not results['verify'].is_error, results['verify'].content
                evidence = json.loads(results['verify'].content)['checks'][0]['evidence']
                from codepulse.ui_quality import screenshot_paths
                shots = [p for viewport in evidence['viewports'] for p in screenshot_paths(viewport)]
                call = ToolCallComplete(f'image-{index}', 'read_image', {'path': shots[index-5]})
            else:
                assert all(results[f'image-{i}'].image for i in range(5, 11))
                yield TextDelta('桌面与窄屏交互检查完成。')
                yield StreamEnd(stop_reason='stop')
                return
            yield call
            yield StreamEnd(stop_reason='tool_calls')

    provider = Provider()
    agent = Agent(provider, registry, 'system', permission_mode='bypassPermissions')
    conv = Conversation()
    conv.add_user('帮我写一个网页版飞机大战')

    async def collect():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert not any(event.err for event in events), [event.err for event in events if event.err]
    assert len(provider.requests) == 11
    assert all(not request.routine_continuation for request in provider.requests)
    assert not any(event.reset_text for event in events)
    assert agent.completion_report['ui_quality']['status'] == 'checked'
    assert agent.completion_report['status'] == 'completed', agent.completion_report


@pytest.mark.parametrize('saved_result', [False, True])
def test_resumed_preview_probes_instead_of_replaying_old_port(frontend, tmp_path, saved_result):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.execution import ExecutionJournal
    from codepulse.llm import StreamEnd, ToolCallComplete, ToolUseBlock
    from codepulse.tool import Result

    _, registry = frontend
    conv = Conversation()
    conv.add_user('打开 game.html')
    call = ToolCallComplete('old-preview', 'start_preview', {'path': 'game.html'})
    conv.add_assistant('', tool_uses=[ToolUseBlock(call.tool_id, call.tool_name, call.arguments)])
    journal = ExecutionJournal(tmp_path)
    old = journal.begin(conv.messages(), {'allowed_tools': ['start_preview'], 'permission_mode': 'bypassPermissions'})
    journal.intent(old, call, False)
    if saved_result:
        journal.complete(old, call, Result(json.dumps({'url': 'http://127.0.0.1:1/obsolete.html'})))
    journal.checkpoint(old, conv.messages(), status='interrupted')

    class Provider:
        name = model = 'offline'
        context_window = 128000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ToolCallComplete('fresh-preview', 'start_preview', call.arguments)
                yield StreamEnd(stop_reason='tool_calls')
            else:
                result = next(r for m in request.messages for r in m.tool_results if r.tool_use_id == 'fresh-preview')
                data = json.loads(result.content)
                assert data['status'] == 'ready' and ':1/' not in data['url']
                with urlopen(data['url'], timeout=3) as response:
                    assert response.status == 200
                # A terminal model response must contain text. Empty responses
                # deliberately trigger the independent transport retry policy.
                from codepulse.llm import TextDelta
                yield TextDelta('预览已就绪。')
                yield StreamEnd(stop_reason='stop')

    provider = Provider()
    agent = Agent(provider, registry, 'system', permission_mode='bypassPermissions')
    agent.execution_journal, agent.resume_execution_id = journal, old
    restored, _ = journal.restore(old)
    restored.add_user('继续')

    async def collect():
        return [event async for event in agent.run(restored)]

    events = asyncio.run(collect())
    assert not any(event.err for event in events), [event.err for event in events if event.err]
    assert len(provider.requests) == 2


def test_preview_csp_allows_same_origin_blob_images_and_media(frontend):
    url, _ = frontend
    with urlopen(url, timeout=3) as response:
        csp = response.headers['Content-Security-Policy']
    assert "default-src 'self'" in csp
    assert "connect-src 'self'" in csp
    assert "img-src 'self' data: blob:" in csp
    assert "media-src 'self' data: blob:" in csp


def test_close_project_releases_preview_server_for_clean_folder_removal(tmp_path):
    import shutil
    from codepulse.tool.static_preview import previews

    space = tmp_path / 'space-a'
    dist = space / 'dist'
    dist.mkdir(parents=True)
    entry = dist / 'index.html'
    entry.write_text('<!doctype html><h1>ok</h1>', encoding='utf-8')
    info = previews.start(entry)
    assert info['status'] == 'ready'
    assert previews.close_project(space) == 1
    assert previews.close_project(space) == 0
    shutil.rmtree(space)
    assert not space.exists()


def test_static_preview_security_guards_host_mime_and_directory_fallback(frontend, tmp_path):
    from urllib.request import Request
    from codepulse.tool.static_preview import StartPreview, validate_preview_path

    url, _ = frontend
    base = url.rsplit('/', 1)[0]

    for bad_args in ({'path': ''}, {'path': 'a.py'}, {'path': 'a.html\x00'}, {'other': 'a.html'}):
        with pytest.raises(ValueError):
            validate_preview_path(bad_args)

    # DNS rebinding guard: unknown Host header gets 403
    req = Request(url, headers={'Host': 'evil.example:8080'})
    with pytest.raises(HTTPError) as host_err:
        urlopen(req, timeout=3)
    assert host_err.value.code == 403

    # Disallowed suffix (.py) and hidden subdirectory (.secret/index.html) get 403
    (tmp_path / 'script.py').write_text('print(1)', encoding='utf-8')
    hidden = tmp_path / '.secret'
    hidden.mkdir()
    (hidden / 'index.html').write_text('<h1>secret</h1>', encoding='utf-8')
    for rel in ('script.py', '.secret/index.html', 'does-not-exist%00.html'):
        with pytest.raises(HTTPError) as caught:
            urlopen(f'{base}/{rel}', timeout=3)
        assert caught.value.code in {400, 403}

    # Subdirectory with index.html serves cleanly; subdirectory without index returns 403
    sub = tmp_path / 'sub'
    sub.mkdir()
    (sub / 'index.html').write_text('<h1>sub-ok</h1>', encoding='utf-8')
    with urlopen(f'{base}/sub/', timeout=3) as resp:
        assert resp.status == 200 and b'sub-ok' in resp.read()
    empty_sub = tmp_path / 'empty_sub'
    empty_sub.mkdir()
    with pytest.raises(HTTPError) as empty_err:
        urlopen(f'{base}/empty_sub/', timeout=3)
    assert empty_err.value.code == 403

    # StartPreview checks sandbox and existence via BaseTool.execute error codes
    tool = StartPreview(tmp_path)
    outside = tmp_path.parent / 'out.html'
    outside.write_text('<h1>out</h1>', encoding='utf-8')
    res_out = asyncio.run(tool.execute({'path': str(outside)}))
    assert res_out.is_error and res_out.code == 'path_outside_project'
    res_miss = asyncio.run(tool.execute({'path': 'missing.html'}))
    assert res_miss.is_error and res_miss.code == 'file_not_found' and '不存在' in res_miss.content


def test_static_preview_records_lru_eviction_and_shared_server_stop(tmp_path):
    from codepulse.tool.static_preview import StaticPreviews

    mgr = StaticPreviews()
    mgr.MAX_SERVERS = 2
    seen_scopes = []
    unsub = mgr.subscribe(lambda sc: seen_scopes.append(sc))

    def _boom(_sc):
        raise RuntimeError('listener error swallowed')

    mgr.subscribe(_boom)
    try:
        dirs = [tmp_path / f'd{i}' for i in range(3)]
        for idx, folder in enumerate(dirs):
            folder.mkdir()
            (folder / 'index.html').write_text(f'<h1>{idx}</h1>', encoding='utf-8')

        # Idle (no scope) servers can be evicted by LRU when limit reached
        mgr.start(dirs[0] / 'index.html')
        mgr.start(dirs[1] / 'index.html')
        mgr.start(dirs[2] / 'index.html')
        assert len(mgr._servers) == 2

        # Replace with scoped running servers up to limit -> 3rd raises ValueError
        mgr.close()
        mgr.start(dirs[0] / 'index.html', scope=(str(tmp_path), 's1'))
        mgr.start(dirs[1] / 'index.html', scope=(str(tmp_path), 's2'))
        assert len(seen_scopes) == 2
        snaps = mgr.snapshots((str(tmp_path), 's1'))
        assert len(snaps) == 1
        sid1 = snaps[0].terminal_id
        assert mgr.url_of(sid1) is not None
        assert mgr.entry_of(sid1) == (dirs[0] / 'index.html').resolve()

        with pytest.raises(ValueError, match='运行中的静态预览服务'):
            mgr.start(dirs[2] / 'index.html', scope=(str(tmp_path), 's3'))

        # Stopping one of two running records on the same root keeps the server alive
        sid_extra = f'preview:{mgr._servers[dirs[0].resolve()][0].server_port}:extra'
        mgr.start(dirs[0] / 'index.html', scope=(str(tmp_path), 'extra'))
        assert mgr.stop_service(sid1) == 'cancelled'
        assert mgr.stop_service(sid1) == 'already_finished'
        assert mgr.stop_service('missing-id') == 'not_found'
        assert mgr.url_of(sid_extra) is not None
        assert mgr.url_of(sid1) is None
        assert mgr.stop_service(sid_extra) == 'cancelled'
        unsub()
    finally:
        mgr.close()


def test_desktop_preview_csp_allows_https_cdn_while_keeping_preview_csp_strict(frontend):
    from urllib.parse import urlsplit
    from urllib.request import Request
    from codepulse.tool.static_preview import (
        DESKTOP_PREVIEW_CSP,
        DESKTOP_PREVIEW_MODE_HEADER,
        DESKTOP_PREVIEW_TOKEN,
        PREVIEW_CSP,
    )

    url, _ = frontend
    port = urlsplit(url).port
    assert port is not None and previews.has_port(port)
    assert not previews.has_port(port + 1 if port < 65535 else port - 1)

    # Default direct request and wrong token keep strict same-origin PREVIEW_CSP.
    with urlopen(url, timeout=3) as response:
        assert response.headers['Content-Security-Policy'] == PREVIEW_CSP
    bad_req = Request(url, headers={DESKTOP_PREVIEW_MODE_HEADER: 'wrong-token'})
    with urlopen(bad_req, timeout=3) as response:
        assert response.headers['Content-Security-Policy'] == PREVIEW_CSP

    # Built-in desktop preview token unlocks https CDN assets while blocking plain http:.
    desktop_req = Request(url, headers={DESKTOP_PREVIEW_MODE_HEADER: DESKTOP_PREVIEW_TOKEN})
    with urlopen(desktop_req, timeout=3) as response:
        csp = response.headers['Content-Security-Policy']
    assert csp == DESKTOP_PREVIEW_CSP
    for directive in (
        "default-src 'self' https:",
        "connect-src 'self' https:",
        "img-src 'self' data: blob: https:",
        "media-src 'self' data: blob: https:",
        "font-src 'self' data: https:",
        "style-src 'self' https: 'unsafe-inline'",
        "script-src 'self' https: 'unsafe-inline' 'unsafe-eval'",
        "worker-src 'self' blob:",
        "form-action 'self'",
        "object-src 'none'",
        "frame-ancestors 'self'",
    ):
        assert directive in csp
    assert ' http:' not in csp
    assert 'https:' not in PREVIEW_CSP
    assert "default-src 'self'" in PREVIEW_CSP
    assert 'ws: wss: data: blob:' in csp
    assert "'wasm-unsafe-eval'" in csp
    assert "worker-src 'self' blob: https:" in csp
    assert "frame-src 'self' https: data: blob:" in csp


def test_static_preview_serves_modern_3d_and_web_assets(tmp_path):
    from codepulse.tool.static_preview import previews

    entry = tmp_path / 'index.html'
    entry.write_text('<!doctype html><h1>ok</h1>', encoding='utf-8')
    for name in ('model.bin', 'shader.glsl', 'clip.m4a', 'manifest.webmanifest', 'scene.exr'):
        (tmp_path / name).write_bytes(b'ok')
    info = previews.start(entry)
    base = info['url'].rsplit('/', 1)[0]
    for name in ('model.bin', 'shader.glsl', 'clip.m4a', 'manifest.webmanifest', 'scene.exr'):
        with urlopen(f'{base}/{name}', timeout=3) as resp:
            assert resp.status == 200 and resp.read() == b'ok'
