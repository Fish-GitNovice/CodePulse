"""Volatile approvals have the same narrow scope across real agent turns."""
import asyncio

import pytest

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.session.controller import SessionController
from codepulse.tool import new_default_registry
from test_agent_permission import Provider


def test_session_approval_executes_and_survives_next_turn_but_not_rebinding(tmp_path):
    controller = SessionController(tmp_path)
    prompts = []
    async def approve(request):
        prompts.append(request)
        return 'allow_session' if len(prompts) == 1 else 'deny'

    async def turn(content):
        provider = Provider([
            [ToolCallComplete('write', 'write', {'path': 'result.txt', 'content': content}), StreamEnd('tool_calls')],
            [TextDelta('done'), StreamEnd()],
        ])
        engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
        agent = controller.create_agent(provider, new_default_registry(tmp_path), None,
                                        permission_engine=engine, permission_prompt=approve)
        conv = Conversation()
        conv.add_user('task')
        return [event async for event in agent.run(conv)]

    asyncio.run(turn('first'))
    asyncio.run(turn('second'))
    assert len(prompts) == 1
    assert (tmp_path / 'result.txt').read_text() == 'second'
    assert controller.permission_grants
    assert not (tmp_path / '.codepulse' / 'permissions.local.yaml').exists()
    controller.bind(tmp_path, session_id=controller.runtime.session_id)
    asyncio.run(turn('denied'))
    assert len(prompts) == 2
    assert (tmp_path / 'result.txt').read_text() == 'second'
    controller.close()


@pytest.mark.parametrize('tool,args,other', [
    ('write', {'path': 'a', 'content': 'x'}, {'path': 'b', 'content': 'x'}),
    ('run', {'command': 'python job.py', 'shell': 'powershell'}, {'command': 'python other.py', 'shell': 'powershell'}),
    ('browser', {'action': 'open', 'url': 'https://example.com'},
     {'action': 'open', 'url': 'https://example.org'}),
])
def test_shared_grants_preserve_operation_scope(tmp_path, tool, args, other):
    controller = SessionController(tmp_path)
    first = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    first.bind_session_grants(controller.permission_grants)
    first.allow_for_session(tool, args)
    second = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    second.bind_session_grants(controller.permission_grants)
    assert second.check(tool, args).effect == 'allow'
    assert second.check(tool, other).effect == 'ask'
    controller.bind(tmp_path / 'other-project')
    third = PermissionEngine(controller.project, user_dir=tmp_path / 'user')
    third.bind_session_grants(controller.permission_grants)
    assert third.check(tool, args).effect == 'ask'
    controller.close()


def test_parallel_requests_recheck_a_prior_session_approval(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    engine.register_external_tool('mcp__test__read', read_only=True)
    prompts = []
    async def approve(request):
        prompts.append(request)
        engine.allow_for_session(request.tool_name, {'query': 'same'})
        return 'allow_session'
    agent = Agent(Provider([]), new_default_registry(tmp_path), permission_engine=engine, permission_prompt=approve)
    calls = [ToolCallComplete(str(index), 'mcp__test__read', {'query': 'same'}) for index in range(3)]
    decisions = [engine.check(call.tool_name, call.arguments) for call in calls]
    async def check():
        lock = asyncio.Lock()
        return await asyncio.gather(*(agent._resolve_ask(call, decision, lock)
                                      for call, decision in zip(calls, decisions)))
    assert asyncio.run(check()) == ['allow_session', 'reuse', 'reuse']
    assert len(prompts) == 1
