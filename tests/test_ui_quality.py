"""Regressions for the two airplane tasks: quality evidence, not just files."""
import asyncio
import json
from pathlib import Path

from PIL import Image
import pytest

from codepulse.agent import Agent
from codepulse.agent.context import active_agent
from codepulse.conversation import Conversation
from codepulse.llm import ImageBlock, StreamEnd, TextDelta, ToolCallComplete, ToolUseBlock
from codepulse.tool import new_default_registry
from codepulse.tool.base import Result
from codepulse.ui_quality import RECEIPT_PREFIX, UIQuality, ui_test_evidence


def receipt(tmp_path):
    viewports = []
    for width, height in [(1280, 800), (390, 844)]:
        shot = tmp_path / f'{width}.png'
        Image.new('RGB', (width, height), 'white').save(shot)
        viewports.append({'width': width, 'height': height, 'screenshot': str(shot), 'checks': [
            {'name': '开始进入游戏', 'kind': 'interaction', 'passed': True},
            {'name': '移动改变玩家位置', 'kind': 'interaction', 'passed': True},
            {'name': '画布完整显示', 'kind': 'layout', 'passed': True}]})
    return {'url': 'http://127.0.0.1:12345/game.html', 'viewports': viewports}


def command_result(report):
    return Result(json.dumps({'exit_code': 0, 'stdout': RECEIPT_PREFIX + json.dumps(report),
                              'stderr': '', 'output_complete': True}))


def observe(quality, name, args=None, result=None, tool_id=None):
    key = tool_id or f'{name}-{quality.position}'
    quality.observe(ToolCallComplete(key, name, args or {}), result or Result('saved'))


def verified(quality, report, source='tested'):
    evidence = {**report, 'tool_id': source}
    observe(quality, 'verify_task', result=Result(json.dumps({
        'status': 'passed', 'checks': [{'kind': 'ui', 'passed': True, 'evidence': evidence}]})))


def test_real_test_receipt_requires_two_viewports_and_assertions(tmp_path):
    report = receipt(tmp_path)
    evidence = ui_test_evidence(command_result(report), Path)
    assert len(evidence['viewports']) == 2
    report['viewports'][1]['checks'][0]['passed'] = False
    with pytest.raises(ValueError, match='断言失败'):
        ui_test_evidence(command_result(report), Path)


@pytest.mark.parametrize('problem', ['marker', 'mobile', 'interactions', 'screenshot', 'timeout', 'truncated'])
def test_structural_or_incomplete_results_cannot_pass(tmp_path, problem):
    report = receipt(tmp_path)
    if problem == 'mobile':
        report['viewports'] = report['viewports'][:1]
    if problem == 'interactions':
        for viewport in report['viewports']:
            viewport['checks'] = viewport['checks'][1:]
    if problem == 'screenshot':
        Path(report['viewports'][0]['screenshot']).unlink()
    result = command_result(report)
    payload = json.loads(result.content)
    if problem == 'marker':
        payload['stdout'] = 'function spawnBoss() exists; TEST_PASS'
    if problem in {'timeout', 'truncated'}:
        payload['timed_out' if problem == 'timeout' else 'output_truncated'] = True
    with pytest.raises(ValueError):
        ui_test_evidence(Result(json.dumps(payload)), Path)


def test_stale_checks_and_unviewed_screenshots_remain_pending(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('帮我写网页版飞机大战')
    observe(quality, 'write', {'path': 'game.html'})
    observe(quality, 'verify_task', result=Result(json.dumps({'status': 'passed', 'checks': [
        {'kind': 'file_contains', 'passed': True, 'evidence': {'path': 'game.html'}}]})))
    assert quality.assessment()['status'] == 'partial'
    report = receipt(tmp_path)
    observe(quality, 'run', result=command_result(report), tool_id='tested')
    verified(quality, report)
    assert '截图' in quality.assessment()['missing'][0]
    for viewport in report['viewports']:
        observe(quality, 'read_image', {'path': viewport['screenshot']}, Result('metadata'))
    assert quality.assessment()['status'] == 'partial'  # Metadata is not image input.
    for viewport in report['viewports']:
        observe(quality, 'read_image', {'path': viewport['screenshot']},
                Result('image', image=ImageBlock('image/png', 'AA==')))
    assert quality.assessment()['status'] == 'checked'
    observe(quality, 'edit', {'path': 'game.css'})
    verified(quality, report)  # Earlier run cannot validate the new edit.
    assert quality.assessment()['status'] == 'partial'


def test_small_edits_and_plain_reports_do_not_activate_full_workflow(tmp_path):
    quality = UIQuality(tmp_path)
    observe(quality, 'edit', {'path': 'app.css'})
    observe(quality, 'write', {'path': 'report.html', 'content': '<p>静态报告</p>' * 100})
    assert not quality.active and quality.assessment()['status'] == 'not_required'
    observe(quality, 'write', {'path': 'game.html', 'content': '<canvas></canvas><script>' + ' ' * 900})
    assert quality.active and not quality.game  # Canvas also appears in charts and backgrounds.
    quality.request('制作网页游戏')
    assert quality.game


def test_starfield_website_never_receives_game_instructions(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('设计一个二十八星宿网站')
    observe(quality, 'write', {'path': 'index.html',
                             'content': '<canvas id="sky"></canvas><script>requestAnimationFrame(draw)</script>' + ' ' * 900})
    assert quality.active and not quality.game
    assert '射击' not in quality.reminder()


def test_all_captures_need_real_visual_input_or_completed_review(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('设计网站')
    observe(quality, 'write', {'path': 'index.html'})
    report = receipt(tmp_path)
    extra = tmp_path / 'chart.png'
    Image.new('RGB', (200, 200), 'navy').save(extra)
    report['viewports'][0]['screenshots'] = [{'name': '星图', 'kind': 'region', 'path': str(extra)}]
    checked = ui_test_evidence(command_result(report), Path)
    assert checked['viewports'][0]['screenshots'][0]['path'] == str(extra)
    observe(quality, 'run', result=command_result(report), tool_id='tested')
    verified(quality, checked)
    for viewport in checked['viewports']:
        observe(quality, 'read_image', {'path': viewport['screenshot']}, Result('image', image=ImageBlock('image/png', 'AA==')))
    assert quality.assessment()['status'] == 'partial'
    observe(quality, 'review_ui', {'path': str(extra)}, Result('{"status":"reviewed"}'))
    assert quality.assessment()['status'] == 'partial'  # Text cannot forge tool-side evidence.
    observe(quality, 'review_ui', {'path': str(extra)}, Result('review', verification={
        'scope': 'ui_visual_review', 'path': str(extra)}))
    assert quality.assessment()['status'] == 'checked'
    observe(quality, 'review_ui', {'path': str(extra)}, Result('review', verification={
        'scope': 'ui_visual_review', 'path': str(extra), 'blocking_issues': [{'problem': '标题被遮挡'}]}))
    assert '严重问题' in quality.assessment()['missing'][0]
    observe(quality, 'edit', {'path': 'styles.css'})
    assert quality.assessment()['status'] == 'partial'


def test_external_script_edit_invalidates_prior_runtime_evidence(tmp_path):
    entry = tmp_path/'game.html'
    entry.write_text('first', encoding='utf-8')
    quality = UIQuality(tmp_path)
    quality.request('写一个网页游戏')
    observe(quality, 'write', {'path': 'game.html'})
    report = receipt(tmp_path)
    observe(quality, 'run', result=command_result(report), tool_id='tested')
    verified(quality, report)
    entry.write_text('changed from shell script', encoding='utf-8')
    observe(quality, 'run', result=Result('script failed after writing', True))
    verified(quality, report)
    assert '真实交互' in quality.assessment()['missing'][0]


def test_replaced_capture_cannot_keep_an_old_visual_acceptance(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('设计网站')
    observe(quality, 'write', {'path': 'index.html'})
    report = receipt(tmp_path)
    observe(quality, 'run', result=command_result(report), tool_id='tested')
    verified(quality, report)
    for viewport in report['viewports']:
        observe(quality, 'read_image', {'path': viewport['screenshot']},
                Result('image', image=ImageBlock('image/png', 'AA==')))
    assert quality.assessment()['status'] == 'checked'
    Image.new('RGB', (1280, 800), 'red').save(report['viewports'][0]['screenshot'])
    assert '截图已改变' in quality.assessment()['missing'][0]
    verified(quality, report)  # Replaying the old test ID cannot bless replacement pixels.
    assert quality.assessment()['status'] == 'partial'
    observe(quality, 'run', result=command_result(report), tool_id='retested')
    verified(quality, report, source='retested')
    assert '查看' in quality.assessment()['missing'][0]


def test_runtime_visual_diagnostics_track_filtered_tools_pending_paths_and_repair_targets(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('设计网站')
    quality.set_visual_tools({'run', 'review_ui'})
    observe(quality, 'write', {'path': 'index.html'})
    report = receipt(tmp_path)
    observe(quality, 'run', result=command_result(report), tool_id='tested')
    verified(quality, report)
    status = quality.assessment()['visual_review']
    assert status['channel'] == 'review_ui' and status['pending_count'] == 2
    assert set(status['pending_screenshots']) == {v['screenshot'] for v in report['viewports']}
    assert '先实际调用' in quality.reminder() and json.dumps(report['viewports'][0]['screenshot']) in quality.reminder()
    observe(quality, 'review_ui', {'path': report['viewports'][0]['screenshot']},
            Result('provider key and arbitrary raw output', True, 'vision_review_not_configured'))
    assert quality.visual_status()['failures'][0]['code'] == 'vision_review_not_configured'
    assert '指定 model' in quality.reminder() and 'provider key' not in quality.reminder()
    for viewport in report['viewports']:
        observe(quality, 'review_ui', {'path': viewport['screenshot']}, Result('review', verification={
            'scope': 'ui_visual_review', 'path': viewport['screenshot'],
            'blocking_issues': [{'region': '导航', 'problem': '文字重叠', 'suggestion': '增加间距'}]}))
    assert quality.visual_status()['pending_count'] == 0 and not quality.visual_status()['failures']
    assert quality.can_recover() and '导航' in quality.reminder() and '增加间距' in quality.reminder()
    quality.set_visual_tools({'run'})
    assert quality.visual_status()['channel'] == 'unavailable'


def test_unavailable_channel_does_not_trigger_impossible_recovery_but_keeps_real_work_pending(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('设计网站')
    quality.set_visual_tools({'run', 'verify_task'})
    observe(quality, 'write', {'path': 'index.html'})
    assert quality.can_recover()  # Functional testing can still be completed.
    report = receipt(tmp_path)
    observe(quality, 'run', result=command_result(report), tool_id='tested')
    verified(quality, report)
    assert not quality.can_recover()
    assert quality.assessment()['status'] == 'partial'
    assert '本轮未提供 read_image 或 review_ui' in quality.reminder()


def test_ui_verification_checks_actual_source_tool(tmp_path):
    report = receipt(tmp_path)
    registry = new_default_registry(tmp_path)
    agent = Agent(type('Provider', (), {'model': 'offline', 'context_window': 128000})(), registry,
                  'system', permission_mode='bypassPermissions')
    conv = Conversation()
    conv.add_user('制作游戏')
    conv.add_assistant('', tool_uses=[ToolUseBlock('tested', 'run', {'command': 'browser-test'})])
    conv.add_tool_result('tested', command_result(report).content)

    async def verify():
        with active_agent(agent, conv):
            return await registry.execute('verify_task', {'checks': [{'kind': 'ui', 'tool_id': 'tested'}]})

    result = asyncio.run(verify())
    assert not result.is_error, result.content
    assert json.loads(result.content)['checks'][0]['evidence']['tool_id'] == 'tested'
    conv.history[1].tool_uses[0].name = 'write'
    result = asyncio.run(verify())
    assert result.is_error and '实际 run' in result.content


class PrematureProvider:
    name = model = 'offline'
    context_window = 128000

    def __init__(self):
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        if len(self.requests) == 1:
            yield ToolCallComplete('write-ui', 'write', {'path': 'game.html', 'content': '<html>demo</html>'})
            yield StreamEnd(stop_reason='tool_calls')
        else:
            yield TextDelta('游戏已完成。')
            yield StreamEnd(stop_reason='stop')


def test_agent_keeps_effort_and_requests_one_bounded_acceptance_repair(tmp_path):
    provider = PrematureProvider()
    agent = Agent(provider, new_default_registry(tmp_path), 'system', permission_mode='bypassPermissions')
    conv = Conversation()
    conv.add_user('帮我写一个网页版飞机大战')

    async def collect():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert not any(event.err for event in events), [event.err for event in events if event.err]
    assert len(provider.requests) == 3  # One repair opportunity, no endless judge loop.
    assert all(not request.routine_continuation for request in provider.requests)
    assert '正常玩法' in provider.requests[0].reminder
    # Continuations carry compact, state-specific criteria instead of replaying the brief.
    assert '验收闸门' in provider.requests[-1].reminder
    assert '桌面与窄屏' in provider.requests[-1].reminder
    assert '尚未完成验收' not in conv.history[-1].content
    assert '正在补充交互成品验收' not in conv.history[-1].content
    assert any(event.notice_kind == 'repair_retry' for event in events)
    assert any('尚未完成验收' in event.notice for event in events if event.notice_kind == 'verification')
    assert '本次收尾被验收闸门拦截' in provider.requests[2].reminder
    assert agent.completion_report['ui_quality']['status'] == 'partial'
    assert any(event.reset_text for event in events)


def test_agent_finishes_with_explicit_visual_gap_without_repeating_an_impossible_review(tmp_path):
    report = receipt(tmp_path)
    registry = new_default_registry(tmp_path)
    registry.disable('read_image')
    registry.disable('review_ui')
    registry.get('run')._execute = lambda args: asyncio.sleep(0, result=command_result(report))

    class Writer:
        name = model = 'offline'
        capabilities = []
        context_window = 128000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            calls = [
                ('write-ui', 'write', {'path': 'index.html', 'content': '<html>demo</html>'}),
                ('tested', 'run', {'command': 'actual-browser-test'}),
                ('verified', 'verify_task', {'checks': [{'kind': 'ui', 'tool_id': 'tested'}]}),
            ]
            index = len(self.requests) - 1
            if index < len(calls):
                yield ToolCallComplete(*calls[index])
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('功能已测试，视觉效果尚未验收。')
                yield StreamEnd(stop_reason='stop')

    writer = Writer()
    agent = Agent(writer, registry, 'system', permission_mode='bypassPermissions')
    conv = Conversation()
    conv.add_user('设计一个网站')

    async def collect():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert not any(event.err for event in events)
    assert len(writer.requests) == 4 and not any(event.reset_text for event in events)
    quality = agent.completion_report['ui_quality']
    assert quality['status'] == 'partial' and quality['visual_review']['channel'] == 'unavailable'
    assert quality['visual_review']['pending_count'] == 2
    assert '尚未完成验收' not in conv.history[-1].content
    assert any('本轮未提供 read_image 或 review_ui' in item for item in quality['missing'])
    assert any('尚未完成验收' in event.notice and '本轮未提供 read_image 或 review_ui' in event.notice
               for event in events if event.notice_kind == 'verification')


def test_js_canvas_edits_and_followup_turns_keep_ui_quality_active(tmp_path):
    from codepulse.verification import CompletionTracker

    # 1. 新会话直接修改 .js 渲染文件也能激活 UIQuality。
    quality = UIQuality(tmp_path)
    observe(quality, 'edit', {'path': 'src/js/20-art-lawn.js', 'content': 'ctx.fillRect(0, 0, 960, 640);'})
    assert quality.active and quality.changed
    assert quality.assessment()['status'] == 'partial'

    # 2. 续聊（如"做的太烂了" -> "那你接着呀"）能向前追溯历史请求继承 ui.active 与 ui.game。
    agent = Agent(PrematureProvider(), new_default_registry(tmp_path), 'system')
    conv = Conversation()
    conv.add_user('使用 HTML 复刻植物大战僵尸网页游戏')
    conv.add_assistant('初版已完成。')
    conv.add_user('做的太烂了')
    conv.add_assistant('收到，我会继续修改。')
    conv.add_user('那你接着呀')
    tracker = CompletionTracker(tmp_path)
    agent._seed_completion_goal(conv, tracker)
    assert tracker.ui.active and tracker.ui.game
    # 如果本轮没改文件，不会误判为 partial。
    assert tracker.ui.assessment()['status'] == 'not_required'


def test_direct_ui_test_run_receipt_satisfies_ui_quality_without_extra_verify_task(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('使用 HTML 复刻植物大战僵尸游戏')
    quality.set_visual_tools({'run', 'read_image'})
    observe(quality, 'write', {'path': 'game.html', 'content': '<canvas></canvas><script>requestAnimationFrame(()=>{})</script>'})
    report = receipt(tmp_path)
    # Directly running ui_test emits CODEPULSE_UI_TEST=JSON; UIQuality validates and records it immediately.
    observe(quality, 'run', result=command_result(report), tool_id='ui-run')
    assert '桌面与窄屏' not in ' '.join(quality.assessment()['missing'])
    assert any('截图' in item for item in quality.assessment()['missing'])
    for viewport in report['viewports']:
        observe(quality, 'read_image', {'path': viewport['screenshot']},
                Result('image', image=ImageBlock('image/png', 'AA==')))
    assert quality.assessment()['status'] == 'checked'


def test_recreate_task_preloads_web_tools_and_flags_black_letterbox_reference(tmp_path):
    # 1. Adaptive mode automatically exposes web_search + web_fetch on recreate/original tasks.
    class InspectProvider:
        name = model = 'offline'
        context_window = 128000
        capabilities = {'vision'}
        def __init__(self):
            self.requests = []
        async def stream(self, request):
            self.requests.append(request)
            yield TextDelta('ready')
            yield StreamEnd(stop_reason='stop')

    provider = InspectProvider()
    agent = Agent(provider, new_default_registry(tmp_path), cwd=tmp_path, tool_loading='adaptive')
    conv = Conversation()
    conv.add_user('使用 HTML 复刻《植物大战僵尸》游戏')
    conv.add_assistant('初版完成。')
    conv.add_user('重新优化画面还原正版像点')

    async def run():
        return [ev async for ev in agent.run(conv)]
    events = asyncio.run(run())
    assert not any(ev.err for ev in events)
    tool_names = {t['name'] for t in provider.requests[0].tools}
    assert {'web_search', 'web_fetch'} <= tool_names
    assert '原版/复刻视觉参考' in provider.requests[0].reminder

    # 2. ReadImage flags near-completely black images (>=98% dark pixels).
    bad_ref = tmp_path / 'orig-pvz.png'
    img = Image.new('RGB', (400, 300), (0, 0, 0))
    for x in range(195, 205):
        for y in range(145, 155):
            img.putpixel((x, y), (90, 200, 70))
    img.save(bad_ref)
    res = asyncio.run(new_default_registry(tmp_path).execute('read_image', {'path': 'orig-pvz.png'}))
    assert not res.is_error and '400x300' in res.content and '纯黑/极暗像素' in res.content


def test_game_2d_defaults_to_unified_procedural_art_without_auto_mixing_image_gen(tmp_path):
    class InspectProvider:
        name = model = 'offline'
        context_window = 128000
        capabilities = {'vision'}
        def __init__(self):
            self.requests = []
        async def stream(self, request):
            self.requests.append(request)
            yield TextDelta('ready')
            yield StreamEnd(stop_reason='stop')

    # 1. Even when generate_image is configured, 2D games default to unified procedural art
    #    (Approach 1) instead of preloading generate_image and causing background/foreground clash.
    configured_yaml = tmp_path / 'configured.yaml'
    configured_yaml.write_text(
        'image_generation:\n  backend: openai\n  model: gpt-image-1\n  api_key: test-key\n',
        encoding='utf-8',
    )
    reg_ready = new_default_registry(tmp_path)
    reg_ready.get('generate_image').config_path = configured_yaml
    provider_ready = InspectProvider()
    agent_ready = Agent(provider_ready, reg_ready, cwd=tmp_path, tool_loading='adaptive')
    conv = Conversation()
    conv.add_user('使用 HTML 复刻《植物大战僵尸》游戏')
    asyncio.run(_collect_events(agent_ready, conv))
    req = provider_ready.requests[0]
    assert 'generate_image' not in {t['name'] for t in req.tools}
    assert 'Math.min' in req.reminder and 'Math.max' in req.reminder
    assert '全屏风格 100% 统一' in req.reminder and '离屏纹理预烘焙' in req.reminder

    # 2. Recreate workflow still remembers downloaded reference images and prompts side-by-side re-check.
    ref_img = tmp_path / 'ref-pvz.png'
    Image.new('RGB', (400, 260), (40, 150, 40)).save(ref_img)
    q = UIQuality(tmp_path)
    q.request('使用 HTML 复刻植物大战僵尸游戏')
    q.set_visual_tools({'read_image', 'run'})
    observe(q, 'read_image', {'path': 'ref-pvz.png'}, Result('img', image=ImageBlock('image/png', 'AA==')))
    observe(q, 'write', {'path': 'game.html', 'content': '<canvas></canvas><script>requestAnimationFrame(()=>{})</script>'})
    rep = receipt(tmp_path)
    observe(q, 'run', result=command_result(rep), tool_id='run-ui')
    rem = q.reminder()
    assert 'ref-pvz.png' in rem and '并排对照' in rem
    assert '深度优先于广度' in rem


def test_identical_screenshot_bytes_deduplicate_pending_and_viewed_credit(tmp_path):
    q = UIQuality(tmp_path)
    q.request('制作网页游戏')
    q.set_visual_tools({'read_image', 'run'})
    observe(q, 'write', {'path': 'game.html', 'content': '<canvas></canvas><script>requestAnimationFrame(()=>{})</script>'})
    rep = receipt(tmp_path)
    # Add an identical-byte duplicate screenshot alongside the primary desktop capture
    dup = tmp_path / '1280-dup.png'
    dup.write_bytes(Path(rep['viewports'][0]['screenshot']).read_bytes())
    rep['viewports'][0]['screenshots'] = [{'name': '首屏', 'kind': 'initial', 'path': str(dup)}]
    observe(q, 'run', result=command_result(rep), tool_id='ui-dup')
    # Pending list deduplicates byte-identical files (only 2 unique viewports pending, not 3)
    assert q.visual_status()['pending_count'] == 2
    # Viewing the primary desktop shot automatically satisfies its byte-identical sibling
    observe(q, 'read_image', {'path': rep['viewports'][0]['screenshot']}, Result('img', image=ImageBlock('image/png', 'AA==')))
    observe(q, 'read_image', {'path': rep['viewports'][1]['screenshot']}, Result('img', image=ImageBlock('image/png', 'AA==')))
    assert q.assessment()['status'] == 'checked'


def test_2d_game_particles_and_rendering_do_not_trigger_3d_graphics_mode(tmp_path):
    q = UIQuality(tmp_path)
    q.request('使用 HTML5 Canvas 渲染复刻植物大战僵尸游戏，带粒子特效和弹道动画')
    assert q.active and q.game and not q.graphics
    assert '低多边形' not in q.reminder() and 'ACESFilmic' not in q.reminder()

    # Genuine 3D / Three.js request still activates graphics cleanly.
    q3d = UIQuality(tmp_path)
    q3d.request('用 Three.js 做一个 3D 低多边形森林场景')
    assert q3d.active and q3d.graphics


def test_edit_file_mismatch_returns_line_numbers_and_nearest_anchor(tmp_path):
    target = tmp_path / 'sample.js'
    target.write_text('function alpha() {\n  const speed = 10;\n  return speed;\n}\n\nfunction beta() {\n  const speed = 10;\n  return speed;\n}\n', encoding='utf-8')
    reg = new_default_registry(tmp_path)

    # Multi-match reports line numbers
    multi = asyncio.run(reg.execute('edit', {'path': 'sample.js', 'old_string': 'const speed = 10;', 'new_string': 'const speed = 20;'}))
    assert multi.is_error and multi.code == 'match_count'
    assert '2' in multi.content and '7' in multi.content

    # 0-match reports nearest anchor line for quick recovery
    missed = asyncio.run(reg.execute('edit', {'path': 'sample.js', 'old_string': 'function alpha() {\n    const speed = 999;\n}', 'new_string': 'x'}))
    assert missed.is_error and missed.code == 'match_count'
    assert 'L1:' in missed.content and 'function alpha()' in missed.content


async def _collect_events(agent, conv):
    events = [ev async for ev in agent.run(conv)]
    assert not any(ev.err for ev in events)
    return events


def test_read_file_suggests_skipping_oversized_single_line(tmp_path):
    target = tmp_path / 'bundled.html'
    target.write_text('header\n' + ('x' * 300_000) + '\nfooter\n', encoding='utf-8')
    reg = new_default_registry(tmp_path)
    res = asyncio.run(reg.execute('read', {'path': 'bundled.html', 'offset': 2, 'limit': 10}))
    assert not res.is_error
    assert 'offset=3' in res.content
    res_next = asyncio.run(reg.execute('read', {'path': 'bundled.html', 'offset': 3, 'limit': 10}))
    assert not res_next.is_error and 'footer' in res_next.content


def test_read_only_shell_commands_do_not_trigger_ui_acceptance_recovery(tmp_path):
    """继承 UI 会话口径后，只读或未改 UI 文件的命令（如 dir /b、taskkill、清日志）不应误触发验收。"""
    quality = UIQuality(tmp_path)
    quality.request('我要开发一个单文件 HTML（index.html）的雨夜港口 3D 第一人称游戏')
    assert quality.active
    for cmd in ('dir /b', 'dir /s /b', 'git status', 'ls -la', 'taskkill /PID 12345 /F', 'python -c "print(1)"'):
        quality.observe(
            ToolCallComplete('ro', 'run', {'command': cmd}),
            Result('ok', False),
        )
        assert not quality.changed
        assert quality.assessment()['missing'] == []
    # 真正写出了 UI 文件的非只读命令仍须触发验收。
    (tmp_path / 'index.html').write_text('<canvas></canvas><script></script>', encoding='utf-8')
    quality.observe(
        ToolCallComplete('mut', 'run', {'command': 'python build.py'}),
        Result('ok', False),
    )
    assert quality.changed
    assert quality.assessment()['missing']


def test_cleaned_screenshots_distinguished_from_modified_and_unviewed(tmp_path):
    """区分：指标已过且无看图通道时的清理 vs 截图被篡改 vs 有看图通道却未看就删图。"""
    from codepulse.verification import completion_notice

    report = receipt(tmp_path)
    for vp in report['viewports']:
        vp['checks'].append({
            'name': 'visual_ok',
            'kind': 'visual',
            'passed': True,
            'metrics': {'contrast': 0.25, 'saturation': 0.35},
        })
    shot_paths = [Path(vp['screenshot']) for vp in report['viewports']]

    # 1. 无看图通道 + 指标已过 + 测试后删除截图：不误判重跑，保留轻量清理说明。
    quality = UIQuality(tmp_path)
    quality.set_visual_tools(set())
    observe(quality, 'write', {'path': 'index.html', 'content': '<canvas></canvas><script></script>'})
    observe(quality, 'run', {'command': 'ui_test'}, command_result(report))
    assert quality.metrics_ready
    for p in shot_paths:
        p.unlink()
    assessment = quality.assessment()
    assert assessment['status'] == 'checked'
    assert assessment['missing'] == []
    assert assessment.get('screenshots_cleaned') is True
    notice = completion_notice({'status': 'partial', 'ui_quality': assessment, 'delivery': {'artifacts': ['index.html']}})
    assert '测试截图已在指标通过后清理' in notice

    # 2. 有看图通道且尚未看过截图就删除：仍是硬缺口。
    report2 = receipt(tmp_path)
    for vp in report2['viewports']:
        vp['checks'].append({
            'name': 'visual_ok',
            'kind': 'visual',
            'passed': True,
            'metrics': {'contrast': 0.25, 'saturation': 0.35},
        })
    quality_vis = UIQuality(tmp_path)
    quality_vis.set_visual_tools({'read_image'})
    observe(quality_vis, 'write', {'path': 'index.html', 'content': '<canvas></canvas><script></script>'})
    observe(quality_vis, 'run', {'command': 'ui_test'}, command_result(report2))
    Path(report2['viewports'][0]['screenshot']).unlink()
    vis_assessment = quality_vis.assessment()
    assert vis_assessment['status'] == 'partial'
    assert vis_assessment['missing'] == ['本次测试截图已缺失，需要重新运行测试并查看最新截图']

    # 3. 截图文件仍在但被修改：仍是硬缺口。
    report3 = receipt(tmp_path)
    for vp in report3['viewports']:
        vp['checks'].append({
            'name': 'visual_ok',
            'kind': 'visual',
            'passed': True,
            'metrics': {'contrast': 0.25, 'saturation': 0.35},
        })
    quality_mod = UIQuality(tmp_path)
    quality_mod.set_visual_tools(set())
    observe(quality_mod, 'write', {'path': 'index.html', 'content': '<canvas></canvas><script></script>'})
    observe(quality_mod, 'run', {'command': 'ui_test'}, command_result(report3))
    target = Path(report3['viewports'][0]['screenshot'])
    target.write_bytes(target.read_bytes() + b'modified')
    mod_assessment = quality_mod.assessment()
    assert mod_assessment['status'] == 'partial'
    assert mod_assessment['missing'] == ['本次测试截图已改变，需要重新运行测试并查看最新截图']


def test_extract_final_text_skips_repair_retry_and_empty_reply():
    from codepulse.agent.runner_helpers import extract_final_text
    from codepulse.agent.types import EMPTY_REPLY_NOTICE

    conv = Conversation()
    conv.add_user('修复问题')
    conv.add_assistant('真实回复。')
    conv.add_assistant('正在补充交互成品验收：截图缺失。', turn_status='repair_retry')
    conv.add_assistant(EMPTY_REPLY_NOTICE)
    assert extract_final_text(conv) == '真实回复。'


