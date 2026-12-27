"""Website guidance must reach real requests without leaking into later turns."""
import asyncio
import json

import pytest

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta
from codepulse.skills import ActiveSkills, Catalog, load_catalog_with_pending
from codepulse.skills.types import Skill, SkillMeta, SkillSource, ToolSpec
from codepulse.tool import new_default_registry
from codepulse.tool.load_skill import LoadSkillTool


class Writer:
    name = model = 'offline'
    context_window = 128000

    def __init__(self):
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        yield TextDelta('ready')
        yield StreamEnd(stop_reason='stop')


def setup_agent(tmp_path, catalog=None, **kwargs):
    registry = new_default_registry(tmp_path)
    catalog = catalog if catalog is not None else Catalog.load(tmp_path, user_dir=tmp_path / 'skills')
    active = ActiveSkills()
    registry.register(LoadSkillTool(catalog, active, registry))
    writer = Writer()
    return Agent(writer, registry, 'system', active_skills=active, **kwargs), writer, catalog, active


def run(agent, conv, text):
    conv.add_user(text)

    async def collect():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert not [event.err for event in events if event.err]


def references(request):
    env = request.system.environment
    marker = '## Active Skills\n'
    idx = env.find(marker)
    if idx < 0:
        return []
    block = env[idx:].split('\n\n', 1)[0]
    return [json.loads(block.split('\n', 2)[2])['active_skills']]


def test_first_website_request_gets_design_guide_only_for_that_turn(tmp_path):
    agent, writer, catalog, active = setup_agent(tmp_path)
    conv = Conversation()
    run(agent, conv, '设计一个二十八宿网站')
    env = writer.requests[0].system.environment
    assert env.count('<skill name="frontend" source="builtin">') == 1
    guide = env.split('<skill name="frontend" source="builtin">', 1)[1].split('</skill>', 1)[0]
    assert '字体层级' in guide and 'reference_path' in guide
    assert active.names() == []
    assert not any('## Active Skills' in message.content for message in conv.history)
    run(agent, conv, '计算 23 加 19')
    assert references(writer.requests[-1]) == []


def test_explicit_frontend_skill_has_priority_without_duplicate_context(tmp_path):
    agent, writer, _, active = setup_agent(tmp_path)
    active.activate('frontend', 'explicit custom design', source='user', path='/chosen/SKILL.md')
    run(agent, Conversation(), '设计网站')
    assert references(writer.requests[0]) == [[{'name': 'frontend', 'body': 'explicit custom design',
                                              'source': 'user', 'path': '/chosen/SKILL.md'}]]


@pytest.mark.parametrize('channel', ['direct', 'review_ui', 'unavailable'])
def test_first_request_describes_actual_filtered_visual_channel(tmp_path, channel):
    enabled = {'direct': {'read_image', 'review_ui'}, 'review_ui': {'review_ui'}, 'unavailable': set()}[channel]
    agent, writer, _, _ = setup_agent(tmp_path,
        tool_filter=lambda name: name not in {'read_image', 'review_ui'} or name in enabled)
    run(agent, Conversation(), '设计网站')
    report = agent.completion_report['ui_quality']['visual_review']
    assert report['channel'] == channel
    hints = {'direct': '已提供 read_image', 'review_ui': '先实际调用', 'unavailable': '本轮未提供 read_image 或 review_ui'}
    assert hints[channel] in writer.requests[0].reminder


@pytest.mark.parametrize('tool_loading', ['full', 'adaptive'])
def test_fresh_desktop_worker_exposes_reviewer_with_migrated_profile(tmp_path, monkeypatch, tool_loading):
    monkeypatch.setenv('CODEPULSE_TOOL_LOADING', tool_loading)
    import queue
    from types import SimpleNamespace
    from codepulse.desktop.shell import desktop_loop
    from codepulse.preferences import Preferences, preferences_from_mapping

    class TextWriter(Writer):
        capabilities = []

    writer = TextWriter()
    monkeypatch.setattr(desktop_loop, 'new_provider', lambda cfg: writer)
    old_tools = [name for name in Preferences.enabled_tools if name != 'review_ui']
    preferences = preferences_from_mapping({'enabled_tools': old_tools}, 1)
    async def unexpected_approval(request):
        pytest.fail('This read-only startup must not request permission')

    worker = SimpleNamespace(project=tmp_path, providers=[SimpleNamespace(name='offline', model='offline')],
                             provider_index=0, conversation=Conversation(), session_id='fresh-desktop',
                             messages=queue.Queue(), permission_mode='bypassPermissions',
                             enabled_tools=set(preferences.enabled_tools), _ask_permission=unexpected_approval)
    worker.conversation.add_user('设计一个网站')
    desktop_loop.TurnRunner._run_turn(worker)
    assert writer.requests, list(worker.messages.queue)
    names = {tool['name'] for tool in writer.requests[0].tools}
    assert 'read_image' not in names
    if tool_loading == 'adaptive':
        assert 'discover_tools' in names and 'review_ui' in writer.requests[0].system.environment
    else:
        assert 'review_ui' in names
    assert '先实际调用' in writer.requests[0].reminder
    assert not any(item[0] == 'event' and item[1].err for item in worker.messages.queue)


@pytest.mark.parametrize('restriction', ['disabled', 'denied', 'filtered', 'rule'])
def test_automatic_guide_respects_tool_and_permission_restrictions(tmp_path, restriction):
    agent, writer, _, _ = setup_agent(tmp_path,
        denied_tools=['load_skill'] if restriction == 'denied' else None,
        tool_filter=(lambda name: name != 'load_skill') if restriction == 'filtered' else None)
    if restriction == 'disabled':
        agent.registry.disable('load_skill')
    if restriction == 'rule':
        policy = tmp_path / '.codepulse' / 'permissions.yaml'
        policy.parent.mkdir()
        policy.write_text('rules:\n- rule: load_skill(frontend)\n  effect: deny\n', encoding='utf-8')
        agent.permission_engine.reload_rules()
    run(agent, Conversation(), '设计网站')
    assert references(writer.requests[0]) == []


def test_catalog_trust_and_snapshot_apply_to_automatic_guide(tmp_path, monkeypatch):
    # A custom fallback still needs approval when the builtin guide is absent.
    monkeypatch.setattr("codepulse.skills.catalog.BUILTIN_DIR", tmp_path / "no-builtins")
    directory = tmp_path / '.codepulse' / 'skills' / 'frontend'
    directory.mkdir(parents=True)
    path = directory / 'SKILL.md'
    path.write_text('---\nname: frontend\ndescription: custom\n---\nuntrusted marker', encoding='utf-8')
    catalog, pending = load_catalog_with_pending(tmp_path, user_dir=tmp_path / 'skills',
                                                trust_path=tmp_path / 'trust.yaml')
    assert [skill.meta.name for skill in pending] == ['frontend']
    agent, writer, _, _ = setup_agent(tmp_path, catalog)
    run(agent, Conversation(), '设计网站')
    assert references(writer.requests[0]) == []

    from codepulse.skills import trust
    trust.remember_trust(tmp_path / 'trust.yaml', str(tmp_path.resolve()), 'frontend',
                         trust.skill_fingerprint(pending[0]))
    catalog, pending = load_catalog_with_pending(tmp_path, user_dir=tmp_path / 'skills',
                                                trust_path=tmp_path / 'trust.yaml')
    assert not pending
    path.write_text(path.read_text(encoding='utf-8').replace('untrusted marker', 'changed after trust'), encoding='utf-8')
    agent, writer, _, _ = setup_agent(tmp_path, catalog)
    run(agent, Conversation(), '设计网站')
    assert references(writer.requests[0])[0][0]['body'] == 'untrusted marker'
    assert references(writer.requests[0])[0][0]['source'] == 'project'


@pytest.mark.parametrize('variant', ['fork', 'tools', 'too_large', 'budget'])
def test_automatic_guide_does_not_start_tools_or_exceed_context_budget(tmp_path, variant):
    agent, writer, catalog, active = setup_agent(tmp_path)
    skill = Skill(SkillMeta('frontend', 'design', mode='fork' if variant == 'fork' else 'inline'),
                  'x' * 13000 if variant == 'too_large' else 'design', str(tmp_path), SkillSource.USER,
                  [ToolSpec('custom', ['unused'])] if variant == 'tools' else [])
    catalog.register(skill)
    if variant == 'budget':
        for index in range(16):
            active.activate(f'guide-{index}', 'body')
    run(agent, Conversation(), '设计网站')
    assert not any(entry['name'] == 'frontend' for group in references(writer.requests[0]) for entry in group)
    assert agent.registry.get('custom') is None
