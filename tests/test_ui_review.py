"""Screenshot routing must deliver pixels, isolate context and fail honestly."""
import asyncio
import json
from pathlib import Path

from PIL import Image
import pytest

from codepulse.llm import StreamEnd, TextDelta
from codepulse.permission.engine import PermissionEngine
from codepulse.tool.ui_review import ReviewUI


class Reviewer:
    def __init__(self, reply, end='stop', mutate=None):
        self.reply, self.end, self.mutate = reply, end, mutate
        self.requests = []
        self._client = self
        self.closed = False

    async def stream(self, request):
        self.requests.append(request)
        if self.mutate:
            self.mutate()
        yield TextDelta(self.reply)
        yield StreamEnd(stop_reason=self.end)

    async def close(self):
        self.closed = True


def configured(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text('providers:\n- name: writer\n  protocol: openai-compat\n'
                    '  model: text-only\n  api_key: local\n'
                    '- name: eyes\n  protocol: openai-compat\n  model: visual\n'
                    '  api_key: local\n  capabilities: [vision]\n', encoding='utf-8')
    shot = tmp_path / 'screen.png'
    Image.new('RGB', (320, 200), 'navy').save(shot)
    return ReviewUI(tmp_path, config_path=path), shot


def review_reply(status='reviewed'):
    return json.dumps({'status': status, 'summary': '首屏右侧按钮与标题重叠', 'issues': [
        {'severity': 'high', 'region': '首屏右侧', 'problem': '按钮与标题重叠', 'suggestion': '增加布局间距'}]})


def test_review_sends_pixels_and_goal_only_and_closes_client(tmp_path, monkeypatch):
    tool, shot = configured(tmp_path)
    reviewer = Reviewer(review_reply())
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查手机首屏'}))
    assert not result.is_error, result.content
    request = reviewer.requests[0]
    assert len(request.messages) == 1 and request.messages[0].content == '检查手机首屏'
    assert request.messages[0].images[0].data and not request.tools
    assert result.image is None  # Text-only caller never receives image blocks.
    assert result.verification['path'] == str(shot)
    assert json.loads(result.content)['findings']['issues'][0]['region'] == '首屏右侧'
    assert reviewer.closed


@pytest.mark.parametrize('reply,end', [('', 'stop'), ('not json', 'stop'),
                                     (review_reply('unable'), 'stop'), (review_reply(), 'length')])
def test_incomplete_or_unavailable_reviews_do_not_count_as_evidence(tmp_path, monkeypatch, reply, end):
    tool, shot = configured(tmp_path)
    reviewer = Reviewer(reply, end)
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查首屏'}))
    assert result.is_error and result.verification is None
    assert reviewer.closed


@pytest.mark.parametrize('wrapper', ['```json\n{}\n```', '```\n{}\n```'])
def test_complete_fenced_json_is_accepted_without_a_second_model_request(tmp_path, monkeypatch, wrapper):
    tool, shot = configured(tmp_path)
    reviewer = Reviewer(wrapper.format(review_reply()))
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查'}))
    assert not result.is_error and result.verification is not None
    assert len(reviewer.requests) == 1 and reviewer.closed


@pytest.mark.parametrize('reply', [
    '审查结果：\n```json\n' + review_reply() + '\n```',
    '```json\n' + review_reply() + '\n```\n全部通过',
    review_reply().replace('"status": "reviewed"', '"status": "unable", "status": "reviewed"'),
    review_reply().replace('"summary": ', '"extra": NaN, "summary": '),
])
def test_prose_wrappers_duplicate_keys_and_invalid_constants_are_rejected(tmp_path, monkeypatch, reply):
    tool, shot = configured(tmp_path)
    reviewer = Reviewer(reply)
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查'}))
    assert result.is_error and result.verification is None and reviewer.closed


def test_replaced_screenshot_cannot_reuse_review(tmp_path, monkeypatch):
    tool, shot = configured(tmp_path)
    reviewer = Reviewer(review_reply(), mutate=lambda: Image.new('RGB', (320, 200), 'red').save(shot))
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查首屏'}))
    assert result.code == 'stale_screenshot' and result.verification is None


def test_ambiguous_or_nonvision_model_never_sends_a_request(tmp_path, monkeypatch):
    tool, shot = configured(tmp_path)
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: pytest.fail('unexpected request'))
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查首屏', 'model': 'writer'}))
    assert result.code == 'vision_review_not_configured'
    assert tool._select('eyes').model == 'visual'
    source = Path(tool.config_path)
    source.write_text(source.read_text(encoding='utf-8') +
                      '- name: eyes2\n  protocol: openai-compat\n  model: visual2\n'
                      '  api_key: local\n  capabilities: [vision]\n', encoding='utf-8')
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查首屏'}))
    assert result.is_error and 'eyes2' in result.content


def test_path_permissions_and_tool_decode_cannot_be_bypassed(tmp_path):
    tool, shot = configured(tmp_path)
    engine = PermissionEngine(tmp_path)
    assert engine.check('review_ui', {'path': str(shot), 'goal': '检查首屏', 'model': 'eyes'}).allowed
    assert engine.check('review_ui', {'path': str(shot), 'goal': '检查首屏', 'arbitrary': 'x'}).effect == 'deny'
    outside = str(tmp_path.parent / 'private.png')
    assert engine.check('review_ui', {'path': outside, 'goal': '检查首屏'}).effect != 'allow'
    result = asyncio.run(tool.execute({'path': outside, 'goal': '检查首屏'}))
    assert result.code == 'path_outside_project'


def test_project_model_routing_keeps_trust_gate(tmp_path, monkeypatch):
    tool, shot = configured(tmp_path)
    from codepulse.config import ConfigError
    project_file = tmp_path / '.codepulse' / 'config.yaml'
    project_file.parent.mkdir()
    project_file.write_text(Path(tool.config_path).read_text(encoding='utf-8').replace(
        '  model: visual\n', '  model: visual\n  base_url: https://untrusted.example/v1\n'), encoding='utf-8')
    tool.config_path = project_file
    tool.trust_path = tmp_path / 'trust.yaml'
    # Untrusted project routes must never reach the provider as written.
    try:
        selected = tool._select('eyes')
    except ConfigError as exc:
        assert '信任' in str(exc) or '配置' in str(exc) or 'api_key' in str(exc)
    else:
        assert selected.base_url != 'https://untrusted.example/v1'


def test_reference_comparison_sends_both_images_in_declared_order(tmp_path, monkeypatch):
    import base64
    import hashlib

    tool, shot = configured(tmp_path)
    reference = tmp_path / 'reference.png'
    Image.new('RGB', (320, 200), 'white').save(reference)
    reviewer = Reviewer(review_reply())
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)
    result = asyncio.run(tool.execute({'path': str(shot), 'reference_path': str(reference), 'goal': '比较视觉层级'}))
    assert not result.is_error, result.content
    request = reviewer.requests[0]
    assert len(request.messages) == 1 and len(request.messages[0].images) == 2 and not request.tools
    assert '第 1 张是待改进的当前页面' in request.messages[0].content
    assert '第 2 张是参考页面' in request.messages[0].content
    assert '最多三项' in request.messages[0].content and '比较视觉层级' in request.messages[0].content
    assert base64.b64decode(request.messages[0].images[0].data) == shot.read_bytes()
    assert base64.b64decode(request.messages[0].images[1].data) == reference.read_bytes()
    assert result.verification['reference'] == {'path': str(reference),
                                               'sha256': hashlib.sha256(reference.read_bytes()).hexdigest()}


def test_reference_must_be_decodable_and_unchanged(tmp_path, monkeypatch):
    tool, shot = configured(tmp_path)
    reference = tmp_path / 'reference.png'
    reference.write_text('not an image', encoding='utf-8')
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: pytest.fail('unexpected request'))
    result = asyncio.run(tool.execute({'path': str(shot), 'reference_path': str(reference), 'goal': '检查'}))
    assert result.is_error and result.verification is None
    Image.new('RGB', (320, 200), 'white').save(reference)
    reviewer = Reviewer(review_reply(), mutate=lambda: Image.new('RGB', (320, 200), 'red').save(reference))
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)
    result = asyncio.run(tool.execute({'path': str(shot), 'reference_path': str(reference), 'goal': '检查'}))
    assert result.code == 'stale_screenshot' and result.verification is None and reviewer.closed


@pytest.mark.parametrize('grant', ['session', 'always'])
def test_reference_path_has_independent_permission_and_grants(tmp_path, grant):
    project = tmp_path / 'project'
    project.mkdir()
    engine = PermissionEngine(project, user_dir=tmp_path / 'home')
    args = {'path': str(tmp_path / 'screen.png'), 'reference_path': str(tmp_path / 'reference.png'), 'goal': '检查'}
    assert engine.check('review_ui', args).effect == 'ask'
    allow = engine.allow_for_session if grant == 'session' else engine.allow_always
    allow('review_ui', {'path': args['path'], 'goal': args['goal']})
    assert engine.check('review_ui', args).effect == 'ask'
    allow('review_ui', args)
    assert engine.check('review_ui', args).allowed
    assert engine.check('review_ui', {**args, 'reference_path': str(tmp_path / 'other.png')}).effect == 'ask'
    if grant == 'always':
        assert PermissionEngine(project, user_dir=tmp_path / 'home').check('review_ui', args).allowed
    policy = project / '.codepulse' / 'permissions.yaml'
    policy.parent.mkdir(exist_ok=True)
    policy.write_text('rules:\n- rule: ' + json.dumps('review_ui(' + args['reference_path'] + ')')
                      + '\n  effect: deny\n', encoding='utf-8')
    engine.reload_rules()
    assert engine.check('review_ui', args).effect == 'deny'


def test_agent_passes_both_approved_paths_to_tool_sandbox(tmp_path, monkeypatch):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolCallComplete
    from codepulse.tool import new_default_registry

    _, shot = configured(tmp_path)
    reference = tmp_path / 'reference.png'
    Image.new('RGB', (320, 200), 'white').save(reference)
    project = tmp_path / 'project'
    project.mkdir()
    registry = new_default_registry(project)
    registry.get('review_ui').config_path = tmp_path / 'config.yaml'
    reviewer = Reviewer(review_reply())
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)

    class Writer:
        name = model = 'offline'
        context_window = 128000

        async def stream(self, request):
            if not any(message.tool_results for message in request.messages):
                yield ToolCallComplete('review', 'review_ui', {'path': str(shot), 'reference_path': str(reference), 'goal': '比较'})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('已审查')
                yield StreamEnd(stop_reason='stop')

    prompts = []

    async def approve(request):
        prompts.append(request)
        return 'allow_once'

    agent = Agent(Writer(), registry, 'system', permission_prompt=approve)
    conv = Conversation()
    conv.add_user('比较这两张图')

    async def run():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(run())
    results = [event.tool.result for event in events if event.tool and event.tool.result]
    assert len(prompts) == 1 and str(reference) in prompts[0].content
    assert results and not results[0].is_error, [result.content for result in results]
    assert len(reviewer.requests) == 1 and reviewer.closed


@pytest.mark.parametrize('tool_loading', ['full', 'adaptive'])
def test_text_only_agent_completes_visual_material_review_without_image_tool(tmp_path, monkeypatch, tool_loading):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolCallComplete
    from codepulse.tool import new_default_registry
    from test_ui_quality import command_result, receipt

    reviewer_tool, _ = configured(tmp_path)
    registry = new_default_registry(tmp_path)
    registry.get('review_ui').config_path = reviewer_tool.config_path
    report = receipt(tmp_path)

    async def browser_command(args):
        return command_result(report)

    monkeypatch.setattr(registry.get('run'), '_execute', browser_command)
    reviewers = []

    def make_reviewer(cfg):
        reviewer = Reviewer(json.dumps({'status': 'reviewed', 'summary': '未发现明确的布局缺陷', 'issues': []}))
        reviewers.append(reviewer)
        return reviewer

    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', make_reviewer)

    class Writer:
        name = model = 'text-only'
        capabilities = frozenset({'tool_use'})
        context_window = 128000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            names = {tool['name'] for tool in request.tools}
            assert 'read_image' not in names
            if tool_loading == 'adaptive' and len(self.requests) == 1:
                assert 'discover_tools' in names and 'review_ui' in request.system.environment
                yield ToolCallComplete('discover-review', 'discover_tools', {'names': ['review_ui', 'verify_task']})
                yield StreamEnd(stop_reason='tool_calls')
                return
            assert 'review_ui' in names
            index = len(self.requests) - int(tool_loading == 'adaptive')
            calls = [
                ('write-page', 'write', {'path': 'index.html', 'content': '<html>site</html>'}),
                ('tested', 'run', {'command': 'local-browser-assertions'}),
                ('verified', 'verify_task', {'checks': [{'kind': 'ui', 'tool_id': 'tested'}]}),
                ('review-desktop', 'review_ui', {'path': report['viewports'][0]['screenshot'], 'goal': '检查桌面首屏'}),
                ('review-mobile', 'review_ui', {'path': report['viewports'][1]['screenshot'], 'goal': '检查手机首屏'}),
            ]
            if index <= len(calls):
                yield ToolCallComplete(*calls[index-1])
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('已完成交互测试和截图审查。')
                yield StreamEnd(stop_reason='stop')

    writer = Writer()
    agent = Agent(writer, registry, 'system', permission_mode='bypassPermissions', tool_loading=tool_loading)
    conv = Conversation()
    conv.add_user('设计网站')

    async def run():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(run())
    assert not [event.err for event in events if event.err]
    assert len(writer.requests) == 6 + int(tool_loading == 'adaptive')
    assert agent.completion_report['ui_quality']['status'] == 'checked'
    assert len(reviewers) == 2 and all(reviewer.closed for reviewer in reviewers)
    assert not any(event.reset_text for event in events)


def test_reviewer_client_closes_on_service_error_and_cancellation(tmp_path, monkeypatch):
    tool, shot = configured(tmp_path)

    class FailedReviewer(Reviewer):
        async def stream(self, request):
            raise TimeoutError('service timed out')
            yield

    failed = FailedReviewer('')
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: failed)
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查首屏'}))
    assert result.is_error and failed.closed and result.verification is None

    async def cancelled():
        started = asyncio.Event()

        class WaitingReviewer(Reviewer):
            async def stream(self, request):
                started.set()
                await asyncio.Future()
                yield

        waiting = WaitingReviewer('')
        monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: waiting)
        task = asyncio.create_task(tool.execute({'path': str(shot), 'goal': '检查首屏'}))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert waiting.closed

    asyncio.run(cancelled())


def test_user_attached_image_is_materialized_for_review_ui_reference_path(tmp_path, monkeypatch):
    import base64
    import re
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.llm import ImageBlock, ToolCallComplete
    from codepulse.tool import new_default_registry

    reviewer_tool, shot = configured(tmp_path)
    ref_src = tmp_path / 'ref_raw.png'
    Image.new('RGB', (200, 120), 'forestGreen').save(ref_src)
    ref_bytes = ref_src.read_bytes()
    ref_src.unlink()  # Prove review_ui reads the session-materialized file, not the original.

    registry = new_default_registry(tmp_path)
    registry.get('review_ui').config_path = reviewer_tool.config_path
    reviewer = Reviewer(review_reply())
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)

    class Writer:
        name = model = 'text-only'
        capabilities = frozenset({'tool_use'})
        context_window = 128000

        def __init__(self):
            self.requests = []
            self.ref_path = ''

        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                env = request.system.environment
                assert '【本会话用户附件图片路径】' in env
                match = re.search(r'"reference\.png":\s*(.+)', env)
                assert match, env
                self.ref_path = match.group(1).strip()
                yield ToolCallComplete('rev-1', 'review_ui', {
                    'path': str(shot),
                    'reference_path': self.ref_path,
                    'goal': '对照参考图检查页面',
                })
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('已完成同屏对比。')
                yield StreamEnd(stop_reason='stop')

    writer = Writer()
    agent = Agent(writer, registry, 'system', tool_loading='full')
    conv = Conversation()
    conv.add_user(
        '能不能像这张参考图一样',
        images=[ImageBlock('image/png', base64.b64encode(ref_bytes).decode('ascii'), 'reference.png')],
    )

    async def run():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(run())
    results = [e.tool.result for e in events if e.tool and e.tool.result]
    assert results and not results[0].is_error, [r.content for r in results]
    assert len(reviewer.requests) == 1
    assert len(reviewer.requests[0].messages[0].images) == 2
    assert base64.b64decode(reviewer.requests[0].messages[0].images[1].data) == ref_bytes
    assert Path(writer.ref_path).is_file()


def test_duplicate_provider_names_can_be_disambiguated_by_model_id(tmp_path):
    config_file = tmp_path / 'config.yaml'
    config_file.write_text(
        'providers:\n'
        '- name: dashscope\n  protocol: openai-compat\n  model: qwen3.6-flash\n  api_key: k\n  capabilities: [vision]\n'
        '- name: dashscope\n  protocol: openai-compat\n  model: deepseek-v4.1-flash-1017\n  api_key: k\n  capabilities: [vision]\n',
        encoding='utf-8',
    )
    shot = tmp_path / 'screen.png'
    Image.new('RGB', (160, 100), 'navy').save(shot)
    tool = ReviewUI(tmp_path, config_path=config_file)
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查首屏'}))
    assert result.code == 'vision_review_not_configured'
    assert 'qwen3.6-flash' in result.content and 'deepseek-v4.1-flash-1017' in result.content
    assert tool._select('deepseek-v4.1-flash-1017').model == 'deepseek-v4.1-flash-1017'
    assert tool._select('qwen3.6-flash').model == 'qwen3.6-flash'


def test_vision_capable_main_model_hides_review_ui_when_read_image_is_available(tmp_path):
    from codepulse.agent import Agent, PlanMode
    from codepulse.tool import new_default_registry

    class VisionProvider:
        name = model = 'deepseek-v4.1-flash-1017'
        capabilities = frozenset({'tool_use', 'vision'})
        context_window = 300_000

    registry = new_default_registry(tmp_path)
    agent = Agent(VisionProvider(), registry, 'system', tool_loading='full')
    available = {d['name'] for d in agent._available_tool_definitions(PlanMode.NORMAL)}
    assert 'read_image' in available
    assert 'review_ui' not in available

    # If the user explicitly disables read_image, review_ui remains available as fallback.
    registry.disable('read_image')
    fallback_agent = Agent(VisionProvider(), registry, 'system', tool_loading='full')
    fallback_available = {d['name'] for d in fallback_agent._available_tool_definitions(PlanMode.NORMAL)}
    assert 'read_image' not in fallback_available
    assert 'review_ui' in fallback_available


def test_vision_capable_main_model_calling_review_ui_gets_read_image_guidance(tmp_path):
    from codepulse.agent import Agent, PlanMode
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolCallComplete
    from codepulse.tool import new_default_registry

    class VisionProvider:
        name = model = 'deepseek-v4.1-flash-1017'
        capabilities = frozenset({'tool_use', 'vision'})
        context_window = 300_000

    registry = new_default_registry(tmp_path)
    agent = Agent(VisionProvider(), registry, 'system', tool_loading='full')
    call = ToolCallComplete('call-1', 'review_ui', {'path': 'screen.png', 'goal': '检查'})
    result = asyncio.run(agent._execute_one(call, PlanMode.NORMAL, Conversation()))
    assert result.is_error
    assert result.code == 'review_ui_unnecessary'
    assert 'read_image' in result.content
    assert '未声明图像输入能力' not in result.content


def test_review_ui_retries_transient_network_error_before_failing(tmp_path, monkeypatch):
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.llm.errors import NetworkError

    shot = tmp_path / 'screen.png'
    Image.new('RGB', (160, 100), 'navy').save(shot)
    config_file = tmp_path / 'config.yaml'
    config_file.write_text(
        'providers:\n- name: eyes\n  protocol: openai-compat\n  model: vision-m\n  api_key: k\n  capabilities: [vision]\n',
        encoding='utf-8',
    )

    calls = 0

    class FlakyReviewer:
        async def stream(self, request):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise NetworkError('OpenAI 连接失败：Connection error.')
            yield TextDelta(json.dumps({'status': 'reviewed', 'summary': '界面正常', 'issues': []}, ensure_ascii=False))
            yield StreamEnd(stop_reason='stop')

    async def no_wait(_delay):
        pass

    monkeypatch.setattr(asyncio, 'sleep', no_wait)
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda _cfg: FlakyReviewer())
    result = asyncio.run(ReviewUI(tmp_path, config_path=config_file).execute({'path': str(shot), 'goal': '检查首屏'}))
    assert not result.is_error, result.content
    assert calls == 2
    assert json.loads(result.content)['status'] == 'reviewed'


def test_review_ui_system_prompt_covers_3d_webgl_defects(tmp_path, monkeypatch):
    tool, shot = configured(tmp_path)
    reviewer = Reviewer(review_reply())
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)
    result = asyncio.run(tool.execute({'path': str(shot), 'goal': '检查 3D 海岛小屋首屏'}))
    assert not result.is_error, result.content
    system_prompt = reviewer.requests[0].system.stable
    assert '3D/WebGL' in system_prompt
    assert 'BackSide' in system_prompt
    assert '悬空' in system_prompt
    assert '对比衬底' in system_prompt


def test_review_ui_surfaces_medium_advisories_and_ui_quality_stages_reminders(tmp_path, monkeypatch):
    from codepulse.ui_quality import UIQuality
    from test_ui_quality import command_result, observe, receipt

    tool, _ = configured(tmp_path)
    mixed_reply = json.dumps({
        'status': 'reviewed',
        'summary': '整体可运行但存在明显美观瑕疵',
        'issues': [
            {'severity': 'medium', 'region': '天空云朵', 'problem': '白球硬拼云朵', 'suggestion': '改用软渐变贴图云'},
            {'severity': 'low', 'region': '角落微调', 'problem': '轻微字距偏好', 'suggestion': '微调字距'},
        ],
    }, ensure_ascii=False)
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda _cfg: Reviewer(mixed_reply))

    quality = UIQuality(tmp_path)
    quality.request('做一个 3D 海风小屋场景')
    quality.set_visual_tools({'run', 'review_ui'})
    observe(quality, 'write', {'path': 'index.html', 'content': '<canvas></canvas><script>new THREE.WebGLRenderer()</script>'})
    pre_test_reminder = quality.reminder()
    assert '验收命令：python -m codepulse.ui_test' in pre_test_reminder

    report = receipt(tmp_path)
    for viewport in report['viewports']:
        for _check in viewport['checks']:
            pass
        viewport['checks'].append({'name': '画面指标', 'kind': 'visual', 'passed': True, 'metrics': {'contrast': 0.5, 'saturation': 0.4}})
    observe(quality, 'run', result=command_result(report), tool_id='ui-run')
    post_test_reminder = quality.reminder()
    assert '验收命令：python -m codepulse.ui_test' not in post_test_reminder
    assert '【图形/3D 视觉核对】' in post_test_reminder

    shot_path = report['viewports'][0]['screenshot']
    review_res = asyncio.run(tool.execute({'path': shot_path, 'goal': '检查 3D 场景'}))
    assert not review_res.is_error and len(review_res.verification['advisory_issues']) == 1
    observe(quality, 'review_ui', {'path': shot_path}, review_res)
    advisory_reminder = quality.reminder()
    assert '较明显视觉瑕疵' in advisory_reminder and '白球硬拼云朵' in advisory_reminder


def test_previous_path_sends_regression_prompt_and_tracks_permission(tmp_path, monkeypatch):
    import base64
    import hashlib

    tool, shot = configured(tmp_path)
    previous = tmp_path / 'prev.png'
    Image.new('RGB', (320, 200), 'teal').save(previous)
    reviewer = Reviewer(review_reply())
    monkeypatch.setattr('codepulse.tool.ui_review.new_provider', lambda cfg: reviewer)
    result = asyncio.run(tool.execute({'path': str(shot), 'previous_path': str(previous), 'goal': '检查脖子连接'}))
    assert not result.is_error, result.content
    request = reviewer.requests[0]
    assert len(request.messages[0].images) == 2
    assert '第 1 张是修改后的当前截图' in request.messages[0].content
    assert '第 2 张是上一轮修改前同区域截图' in request.messages[0].content
    assert '回归对照' in request.messages[0].content
    assert base64.b64decode(request.messages[0].images[0].data) == shot.read_bytes()
    assert base64.b64decode(request.messages[0].images[1].data) == previous.read_bytes()
    assert result.verification['previous'] == {'path': str(previous),
                                              'sha256': hashlib.sha256(previous.read_bytes()).hexdigest()}

    # Permission must check previous_path independently.
    project = tmp_path / 'proj'
    project.mkdir()
    engine = PermissionEngine(project, user_dir=tmp_path / 'home')
    args = {'path': str(shot), 'previous_path': str(previous), 'goal': '检查'}
    engine.allow_for_session('review_ui', {'path': str(shot), 'goal': '检查'})
    assert engine.check('review_ui', args).effect == 'ask'
    engine.allow_for_session('review_ui', args)
    assert engine.check('review_ui', args).allowed


def test_ui_quality_archives_previous_round_screenshot_for_regression(tmp_path):
    from codepulse.ui_quality import UIQuality
    from test_ui_quality import command_result, observe, receipt

    html = tmp_path / 'index.html'
    html.write_text('<svg viewBox="0 0 100 100">' + '<circle cx="10" cy="10" r="5"/>' * 14 + '</svg>', encoding='utf-8')
    quality = UIQuality(tmp_path)
    quality.set_visual_tools({'run', 'review_ui'})
    observe(quality, 'write', {'path': 'index.html', 'content': html.read_text(encoding='utf-8')})
    assert quality.figure and 'ANCHOR' in quality.reminder()
    assert 'ANCHOR' in quality.reminder()

    r1 = receipt(tmp_path)
    region1 = tmp_path / 'r1-region.png'
    Image.new('RGB', (320, 200), 'navy').save(region1)
    r1['viewports'][0]['screenshots'] = [{'name': '#pelican', 'kind': 'region', 'path': str(region1)}]
    observe(quality, 'run', result=command_result(r1), tool_id='run-1')

    # Edit source -> round 1 region screenshot should be archived for round 2 regression.
    html.write_text('<svg viewBox="0 0 100 100">' + '<circle cx="12" cy="10" r="5"/>' * 14 + '</svg>', encoding='utf-8')
    observe(quality, 'edit', {'path': 'index.html', 'content': '<circle cx="12" cy="10" r="5"/>'})
    r2 = receipt(tmp_path)
    region2 = tmp_path / 'r2-region.png'
    Image.new('RGB', (320, 200), 'maroon').save(region2)
    r2['viewports'][0]['screenshots'] = [{'name': '#pelican', 'kind': 'region', 'path': str(region2)}]
    observe(quality, 'run', result=command_result(r2), tool_id='run-2')
    rem = quality.reminder()
    assert 'previous_path' in rem and json.dumps(str(region1)) in rem
