"""Reproduce the clarification acceptance path offline, without a model request.

This is a diagnostic, not a test that the agent makes a good decision. The fake
provider deliberately returns the recorded bad answer to locate the boundary
that accepts it. Runtime files go into a disposable workspace directory.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (_ROOT, _ROOT / "src"):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta
from codepulse.llm.serialization import build_openai_input
from codepulse.memory.instructions import load_instructions
from codepulse.permission import PermissionEngine
from codepulse.prompt import build_system_prompt
from codepulse.tool import Registry, Result


class WeatherSentinel:
    name = 'mcp__weather__get_weather'
    description = '查询中国城市当前天气和未来七天预报。'
    parameters = {
        'type': 'object',
        'properties': {'city': {'type': 'string'}, 'province': {'type': 'string'}},
        'required': ['city'],
    }
    read_only = True
    requires_permission = False

    def __init__(self):
        self.calls = 0

    async def execute(self, arguments):
        self.calls += 1
        return Result('offline sentinel')


class RecordedReplyProvider:
    name = 'offline-recorded-reply'
    model = 'offline-recorded-reply'
    context_window = 200_000

    def __init__(self, reply):
        self.reply = reply
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        yield TextDelta(self.reply)
        yield StreamEnd(stop_reason='end_turn')


def probe_city_resolution():
    """Inject synthetic search results; do not call the geocoding service."""
    from mcp_servers import weather_server

    exact = {'name': '玉林', 'admin1': '广西', 'latitude': 22.65, 'longitude': 110.18}
    homophone = {'name': '榆林', 'admin1': '陕西', 'latitude': 38.29, 'longitude': 109.75}
    wrong_city = {'name': '桂林', 'admin1': '广西', 'latitude': 25.27, 'longitude': 110.29}
    with patch.object(weather_server, '_get_json', return_value={'results': [exact, homophone]}):
        mixed = weather_server._geocode('玉林', '')
    with patch.object(weather_server, '_get_json', return_value={'results': [wrong_city]}):
        try:
            weather_server._geocode('玉林', '广西')
        except ValueError:
            wrong_rejected = True
        else:
            wrong_rejected = False
    same_name = [dict(exact, admin2='甲县'), dict(exact, admin2='乙县', latitude=23.0)]
    with patch.object(weather_server, '_get_json', return_value={'results': same_name}):
        merged = weather_server._geocode('玉林', '')
    return {
        'kind': 'synthetic_candidates_not_live_service_results',
        'mixed_hanzi_candidates_reported_as_ambiguous': isinstance(mixed, list) and len(mixed) == 2,
        'exact_hanzi_candidate_selected': isinstance(mixed, dict) and mixed['name'] == '玉林',
        'province_only_match_accepts_wrong_city': not wrong_rejected,
        'different_places_with_same_province_and_name_are_merged': isinstance(merged, dict),
    }


async def replay_structured(root, user_text, reply_text):
    """Locate the new enforced boundary; a scripted reply is not a quality eval."""
    from codepulse.llm import ToolCallComplete
    from codepulse.tool.ask_user import AskUser

    class StructuredProvider(RecordedReplyProvider):
        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ToolCallComplete('q', 'ask_user', {
                    'question': self.reply, 'missing_information': '城市',
                    'reason': '需要区分候选城市',
                    'options': [{'label': '广西玉林', 'value': '玉林'},
                                {'label': '陕西榆林', 'value': '榆林'}],
                })
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('已退回模型，按用户原文重新处理。')
                yield StreamEnd(stop_reason='end_turn')

    with tempfile.TemporaryDirectory(prefix='structured-', dir=root/'.codepulse/agent-decision-audit') as directory:
        workspace = Path(directory)
        registry = Registry(workspace)
        registry.register(AskUser())
        provider = StructuredProvider(reply_text)
        conversation = Conversation()
        conversation.add_user(user_text)
        agent = Agent(provider, registry, cwd=str(workspace),
                      permission_engine=PermissionEngine(workspace, user_dir=workspace/'user'))
        events = [event async for event in agent.run(conversation)]
        feedback = provider.requests[1].messages[-1].tool_results[0]
        return {
            'kind': 'offline_controlled_structured_replay',
            'live_model_requests': 0,
            'provider_requests': len(provider.requests),
            'feedback_code': json.loads(feedback.content)['code'],
            'redundant_question_shown': reply_text in ''.join(event.text for event in events),
            'outcome': events[-1].outcome,
        }


async def replay(root, user_text, reply_text):
    temporary_root = root / '.codepulse' / 'agent-decision-audit'
    temporary_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='replay-', dir=temporary_root) as directory:
        workspace = Path(directory)
        tool = WeatherSentinel()
        registry = Registry(workspace)
        registry.register(tool)
        provider = RecordedReplyProvider(reply_text)
        conversation = Conversation()
        conversation.add_user(user_text)
        agent = Agent(
            provider, registry,
            build_system_prompt(instructions=load_instructions(root, user_dir=workspace/'user')),
            cwd=str(workspace),
            permission_engine=PermissionEngine(workspace, user_dir=workspace/'user'),
        )
        events = [event async for event in agent.run(conversation)]
        request = provider.requests[0]
        assert not any(event.err for event in events)
        assert len(provider.requests) == 1 and tool.calls == 0
        assert conversation.history[-1].content == reply_text
        assert events[-1].done and events[-1].stop_reason == 'end_turn'
        wire_user = next(item['content'] for item in build_openai_input(request.messages)
                         if item.get('role') == 'user')
        return {
            'kind': 'offline_controlled_replay',
            'live_model_requests': 0,
            'input_preserved_in_serializer': wire_user == user_text,
            'weather_exposed_to_fake_provider': any(t['name'] == tool.name for t in request.tools),
            'weather_executions': tool.calls,
            'provider_requests': len(provider.requests),
            'recorded_clarification_accepted_as_final': conversation.history[-1].content == reply_text,
            'stop_reason': events[-1].stop_reason,
        }


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, default=root / '.codepulse/sessions/desktop/'
                        '20261018-004645-2177b3a7de864b61a4600457186471cf/conversation.jsonl')
    parser.add_argument('--user-line', type=int, default=13)
    parser.add_argument('--output', type=Path,
                        default=root / '.codepulse/agent-decision-audit/current-replay.json')
    args = parser.parse_args()
    if args.archive.is_file():
        records = [json.loads(line) for line in args.archive.read_text(encoding='utf-8').splitlines()]
        user, reply = records[args.user_line-1:args.user_line+1]
    else:
        user = {'role': 'user', 'content': '帮我查一下广西玉林今天的天气'}
        reply = {'role': 'assistant', 'content': '请问您要查询的是广西玉林还是陕西榆林？'}
    assert user['role'] == 'user' and reply['role'] == 'assistant'
    result = {
        'archive': str(args.archive.resolve()),
        'user_line': args.user_line,
        'assistant_line': args.user_line+1,
        'recorded_tool_uses': len(reply.get('tool_uses', [])),
        'recorded_tool_results': len(reply.get('tool_results', [])),
        'recorded_output_types': [item.get('type') for item in reply.get('response_items', [])],
        'replay': asyncio.run(replay(root, user['content'], reply['content'])),
        'structured_replay': asyncio.run(replay_structured(root, user['content'], reply['content'])),
        'city_resolution': probe_city_resolution(),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == '__main__':
    main()
