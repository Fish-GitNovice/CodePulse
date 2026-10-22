import asyncio
from copy import deepcopy
from types import SimpleNamespace

import httpx
import openai
import pytest

from codepulse.config import ProviderConfig, load, save_providers
from codepulse.conversation import Conversation
from codepulse.compact.token import estimate_request, request_overhead
from codepulse.llm import Message, Request, System, new_provider
from codepulse.llm.tools import build_tool_definitions, strip_optional_nulls
from codepulse.tool import Registry, Result
from test_provider_tools import FakeStream


def test_strict_schema_preserves_optional_omission_semantics_and_originals():
    schema = {'type': 'object', 'properties': {'required': {'type': 'string'},
              'optional': {'type': 'integer'}, 'nullable': {'type': ['string', 'null']}}, 'required': ['required']}
    original = deepcopy(schema)
    tools = [{'name': 'test', 'description': 'test', 'input_schema': schema}]
    function = build_tool_definitions(tools, 'openai', strict=True)[0]
    assert function['strict']
    assert function['parameters']['required'] == ['required', 'optional', 'nullable']
    assert function['parameters']['additionalProperties'] is False
    assert strip_optional_nulls({'required': 'ok', 'optional': None, 'nullable': None}, schema) == {
        'required': 'ok', 'nullable': None}
    assert schema == original


def test_open_ended_or_advanced_tool_schema_retains_non_strict_mode():
    for schema in ({'type': 'object', 'additionalProperties': {'type': 'string'}},
                   {'type': 'object', 'properties': {'value': {'$ref': '#/$defs/Value'}}}):
        tools = [{'name': 'test', 'description': 'test', 'input_schema': schema}]
        function = build_tool_definitions(tools, 'openai-compat', strict=True)[0]['function']
        assert not function['strict'] and function['parameters'] == schema


def test_registry_rejects_nested_invalid_arguments_without_executing(tmp_path):
    called = []
    class Tool:
        name = description = 'typed'
        read_only = False
        parameters = {'type': 'object', 'properties': {'items': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'count': {'type': 'integer'}}, 'required': ['count']}}},
            'required': ['items']}
        async def execute(self, args):
            called.append(args)
            return Result('ok')
    registry = Registry(tmp_path)
    registry.register(Tool())
    invalid = asyncio.run(registry.execute('typed', {'items': [{'count': 'wrong'}]}))
    assert invalid.code == 'invalid_arguments' and 'items.0.count' in invalid.content
    assert called == []
    assert not asyncio.run(registry.execute('typed', {'items': [{'count': 3}]})).is_error


def test_request_budget_accounts_for_context_and_schemas_without_double_counting_usage():
    conv = Conversation([Message('user', 'short')])
    request = Request(messages=conv.messages(), system=System('instructions' * 100, 'environment' * 100),
                      reminder='reminder', tools=[{'name': 'large', 'input_schema': {'description': 'x' * 3000}}])
    assert estimate_request(request, conv) > 1500
    overhead = request_overhead(request)
    conv.update_usage(5000, 0, messages=request.messages, request_overhead_tokens=overhead)
    assert estimate_request(request, conv) == 5000
    request.reminder += 'x' * 3000
    assert estimate_request(request, conv) >= 6000


def test_oversized_fixed_request_is_rejected_without_wasting_a_summary_call(tmp_path):
    from codepulse.agent import Agent
    from codepulse.compact import ContextCompactionError
    from codepulse.tool import new_default_registry
    from test_inference_runtime import ScriptProvider
    provider = ScriptProvider([])
    provider.context_window = 10_000
    agent = Agent(provider, new_default_registry(tmp_path), system='x' * 40_000)
    conv = Conversation([Message('user', 'short request')])
    async def run():
        return [event async for event in agent.run(conv)]
    events = asyncio.run(run())
    assert isinstance(events[-1].err, ContextCompactionError)
    assert '压缩对话无法解决' in str(events[-1].err)


def test_strict_tool_setting_reaches_the_actual_transport():
    async def check():
        provider = new_provider(ProviderConfig('offline', 'openai-compat', 'offline-key', 'offline-model', strict_tools=True))
        original_client = provider._client
        captured = {}
        async def create(**kwargs):
            captured.update(kwargs)
            return FakeStream([SimpleNamespace(usage=None, choices=[SimpleNamespace(
                delta=SimpleNamespace(content='done', tool_calls=[]), finish_reason='stop')])])
        provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        try:
            request = Request(tools=[{'name': 'test', 'description': 'test', 'input_schema': {
                'type': 'object', 'properties': {'path': {'type': 'string'}}}}])
            _ = [event async for event in provider.stream(request)]
            assert captured['tools'][0]['function']['strict'] is True
            assert captured['tools'][0]['function']['parameters']['required'] == ['path']
        finally:
            await original_client.close()
    asyncio.run(check())


def test_strict_tools_configuration_survives_save_and_reload(tmp_path):
    config = ProviderConfig('offline', 'openai-compat', 'offline-key', 'model', strict_tools=True)
    path = save_providers(tmp_path, [config], config_path=tmp_path / 'config.yaml')
    restored = load(path).providers[0]
    assert restored.strict_tools is True


@pytest.mark.parametrize('unsupported', [True, False])
def test_usage_fallback_only_replays_rejected_optional_parameter(unsupported):
    async def check():
        provider = new_provider(ProviderConfig('offline', 'openai-compat', 'offline-key', 'model'))
        original_client = provider._client
        requests = []
        async def create(**kwargs):
            requests.append(kwargs)
            if len(requests) == 1:
                text = 'Unknown parameter stream_options' if unsupported else 'Invalid model'
                response = httpx.Response(400, request=httpx.Request('POST', 'https://offline.test'))
                raise openai.BadRequestError(text, response=response, body={'message': text})
            return FakeStream([SimpleNamespace(usage=None, choices=[SimpleNamespace(
                delta=SimpleNamespace(content='done', tool_calls=[]), finish_reason='stop')])])
        provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        try:
            if unsupported:
                _ = [event async for event in provider.stream(Request())]
                assert len(requests) == 2
                assert 'stream_options' in requests[0] and 'stream_options' not in requests[1]
                _ = [event async for event in provider.stream(Request())]
                assert 'stream_options' not in requests[2]
            else:
                from codepulse.llm.errors import LLMError
                with pytest.raises(LLMError):
                    _ = [event async for event in provider.stream(Request())]
                assert len(requests) == 1
        finally:
            await original_client.close()
    asyncio.run(check())
