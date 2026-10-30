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
    assert quality.active and quality.game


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
    assert all('正常玩法' in request.reminder for request in provider.requests)
    assert '尚未完成验收' in conv.history[-1].content
    assert agent.completion_report['ui_quality']['status'] == 'partial'
    assert any(event.reset_text for event in events)
