"""重试审计字段与剩余预算收敛（审计 P2-2）。

* `retry_scheduled` 事件要能看出这次重试是不是服务端冷却（upstream）花了多久；
* 本轮剩余时间不够等下一次退避时不再 sleep，直接以终态错误收束。
"""
import asyncio
from contextlib import aclosing
from copy import deepcopy
import time

from codepulse.agent import Agent
from codepulse.agent.budget import TurnLimits
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta
from codepulse.llm.errors import RateLimitError, UpstreamError
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


class Provider:
    name = model = 'offline'
    context_window = 200_000

    def __init__(self, scripts):
        self.scripts, self.requests, self.audit = scripts, [], []

    async def stream(self, request):
        request.audit = lambda event, **fields: self.audit.append((event, fields))
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            if isinstance(event, Exception):
                raise event
            yield event

    async def close(self):
        return None


def make_agent(root, provider, **kwargs):
    registry = new_default_registry(root)
    engine = PermissionEngine(root, mode='bypassPermissions', sandbox=registry.sandbox, user_dir=root / 'rules')
    return Agent(provider, registry, 'test system', permission_engine=engine, **kwargs)


def run(agent, conversation):
    async def collect():
        async with aclosing(agent.run(conversation)) as events:
            return [event async for event in events]
    return asyncio.run(collect())


def test_retry_audit_records_upstream_flag_and_attempt_seconds(tmp_path):
    provider = Provider([
        [UpstreamError('bad gateway')],
        [TextDelta('好了'), StreamEnd(stop_reason='end_turn')],
    ])
    agent = make_agent(tmp_path, provider)
    conversation = Conversation()
    conversation.add_user('你好')
    events = run(agent, conversation)

    assert not [event for event in events if event.err]
    retries = [fields for name, fields in provider.audit if name == 'retry_scheduled']
    assert len(retries) == 1
    assert retries[0]['upstream'] is True
    assert retries[0]['attempt_seconds'] >= 0.0
    assert retries[0]['backoff_ms'] > 0


def test_retry_is_dropped_instead_of_sleeping_past_the_remaining_budget(tmp_path):
    provider = Provider([
        [RateLimitError('busy', retry_after=30)],
        [TextDelta('不应该到达'), StreamEnd(stop_reason='end_turn')],
    ])
    agent = make_agent(tmp_path, provider,
                       turn_limits=TurnLimits(soft_seconds=0.5, hard_seconds=2, closing_seconds=0))
    conversation = Conversation()
    conversation.add_user('你好')
    started = time.monotonic()
    events = run(agent, conversation)
    elapsed = time.monotonic() - started

    assert elapsed < 10, f'等待了 {elapsed:.1f}s，说明没有按预算收敛'
    assert len(provider.requests) == 1
    blocked = [event for event in events if event.err]
    assert blocked, '预算不足时必须以终态错误收束'
    assert '剩余时间不足' in str(blocked[0].err)
