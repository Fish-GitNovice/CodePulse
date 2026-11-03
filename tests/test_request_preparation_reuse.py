"""Reuse the budget projection only while the prepared inputs remain unchanged."""
import asyncio
import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

import codepulse.agent as agent_module
from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.tool import new_default_registry


class Provider:
    name = model = 'offline'
    context_window = 200000

    def __init__(self, scripts):
        self.scripts = iter(scripts)
        self.requests = []

    async def stream(self, request):
        self.requests.append(deepcopy(request))
        for event in next(self.scripts):
            yield event


def spy_preparation(monkeypatch):
    project = Mock(wraps=agent_module.deduplicate_results)
    estimate = Mock(wraps=agent_module.estimate_request)
    monkeypatch.setattr(agent_module, 'deduplicate_results', project)
    monkeypatch.setattr(agent_module, 'estimate_request', estimate)
    monkeypatch.setattr('codepulse.compact.token.estimate_request', estimate)
    return project, estimate


def test_one_projection_and_request_estimate_per_iteration(tmp_path, monkeypatch):
    (tmp_path / 'file.txt').write_text('original evidence', encoding='utf-8')
    provider = Provider([[ToolCallComplete('read', 'read', {'path': 'file.txt'}), StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('done'), StreamEnd()]])
    project, estimate = spy_preparation(monkeypatch)
    conversation = Conversation([Message('user', 'check the file')])
    agent = Agent(provider, new_default_registry(tmp_path), cwd=tmp_path)
    async def run():
        return [event async for event in agent.run(conversation)]
    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert project.call_count == estimate.call_count == len(provider.requests) == 2
    assert all(request.managed_retries for request in provider.requests)
    # 成功结果直接是 read 的正文（无 JSON 包装）
    assert any(result.content == '     1\toriginal evidence'
               for message in provider.requests[1].messages for result in message.tool_results)


@pytest.mark.parametrize('succeeded', [False, True])
def test_compaction_attempt_rebuilds_request_projection(tmp_path, monkeypatch, succeeded):
    provider = Provider([[TextDelta('done'), StreamEnd()]])
    conversation = Conversation([Message('user', 'old history')])
    agent = Agent(provider, new_default_registry(tmp_path), cwd=tmp_path)
    manager = agent.context_manager
    monkeypatch.setattr(manager, 'should_auto_compact', lambda *_: True)
    async def compact(conv, *args, **kwargs):
        if succeeded:
            conv.replace_messages([Message('user', 'retained new evidence')])
        return succeeded
    monkeypatch.setattr(manager, 'acompact', compact)
    project, estimate = spy_preparation(monkeypatch)
    async def run():
        return [event async for event in agent.run(conversation)]
    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert project.call_count == estimate.call_count == 2
    expected = 'retained new evidence' if succeeded else 'old history'
    assert provider.requests[0].messages[0].content == expected


def test_tool_free_closing_request_uses_the_same_budget_tools(tmp_path, monkeypatch):
    (tmp_path / 'file.txt').write_text('evidence', encoding='utf-8')
    provider = Provider([[ToolCallComplete('read', 'read', {'path': 'file.txt'}), StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('done'), StreamEnd()]])
    agent = Agent(provider, new_default_registry(tmp_path), cwd=tmp_path, max_iterations=1)
    project, estimate = spy_preparation(monkeypatch)
    async def run():
        return [event async for event in agent.run(Conversation([Message('user', 'check')]))]
    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert provider.requests[0].tools and provider.requests[1].tools == []
    assert project.call_count == estimate.call_count == 2
