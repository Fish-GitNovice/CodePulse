"""Three-state thinking intent reaches payloads, budgets, sampling and the editor."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from codepulse.config import ConfigError, ProviderConfig, load, provider_mapping, save_providers
from codepulse.llm import Request, new_provider
from codepulse.reasoning import (
    effective_reasoning_level, effective_thinking, generation_parameters, output_budget,
    sampling_policy, with_reasoning_level,
)
from test_provider_tools import FakeResponses, FakeStream


def config(protocol='openai-compat', **changes):
    return ProviderConfig('offline', protocol, 'offline-key', 'deepseek-flash', **changes)


def payload(cfg):
    async def run():
        provider = new_provider(cfg)
        original_client = provider._client
        if cfg.protocol == 'openai':
            events = [SimpleNamespace(type='response.completed', response=SimpleNamespace(usage=None, output=[]))]
        elif cfg.protocol == 'anthropic':
            events = [SimpleNamespace(type='message_stop')]
        else:
            events = [SimpleNamespace(usage=None, choices=[SimpleNamespace(
                delta=SimpleNamespace(content='done', tool_calls=[]), finish_reason='stop')])]
        client = FakeResponses(FakeStream(events))
        if cfg.protocol == 'openai':
            provider._client = SimpleNamespace(responses=client)
        elif cfg.protocol == 'anthropic':
            def stream(**kwargs):
                client.kwargs = kwargs
                return FakeStream(events)
            provider._client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
        else:
            provider._client = SimpleNamespace(chat=SimpleNamespace(completions=client))
        try:
            _ = [event async for event in provider.stream(Request())]
            return client.kwargs
        finally:
            await original_client.close()
    return asyncio.run(run())


@pytest.mark.parametrize('mode', [None, True, False])
def test_three_states_survive_save_and_reload(tmp_path, mode):
    cfg = config(thinking=mode, provider='deepseek')
    mapping = provider_mapping(cfg)
    assert ('thinking' in mapping) is (mode is not None)
    if mode is not None:
        assert mapping['thinking'] is mode
    path = save_providers(tmp_path, [cfg], config_path=tmp_path / 'config.yaml')
    restored = load(path).providers[0]
    assert restored.thinking is mode
    assert restored.for_model('deepseek-pro').thinking is mode


@pytest.mark.parametrize('raw', ['"false"', '1', '"auto"', '[]'])
def test_malformed_thinking_state_is_rejected(tmp_path, raw):
    path = tmp_path / 'config.yaml'
    path.write_text(f'providers:\n  - use: deepseek\n    model: deepseek-flash\n    api_key: offline\n    thinking: {raw}\n', encoding='utf-8')
    with pytest.raises(ConfigError, match='thinking'):
        load(path)


@pytest.mark.parametrize('protocol', ['openai-compat', 'openai', 'anthropic'])
@pytest.mark.parametrize('mode', [None, True, False])
def test_deepseek_mode_is_serialized_in_each_protocol(protocol, mode):
    request = payload(config(protocol, thinking=mode))
    if protocol == 'openai-compat':
        actual = request.get('extra_body', {}).get('thinking')
    elif protocol == 'anthropic':
        actual = request.get('thinking')
    else:
        actual = request.get('reasoning')
    if mode is None:
        assert actual is None  # Inherit server default; never send an implicit disable.
    elif protocol == 'openai':
        assert actual == {'effort': 'high' if mode else 'none'}
    else:
        assert actual == {'type': 'enabled' if mode else 'disabled'}


@pytest.mark.parametrize('protocol', ['openai-compat', 'openai', 'anthropic'])
def test_explicit_off_overrides_saved_effort_and_advanced_controls(protocol):
    if protocol == 'openai':
        params = {'reasoning': {'effort': 'max'}, 'extra_body': {'reasoning': {'effort': 'high'}}}
    elif protocol == 'anthropic':
        params = {'thinking': {'type': 'enabled'}, 'output_config': {'effort': 'max'},
                  'extra_body': {'thinking': {'type': 'enabled'}}}
    else:
        params = {'reasoning_effort': 'max', 'extra_body': {'thinking': {'type': 'enabled'}, 'reasoning_effort': 'high'}}
    cfg = config(protocol, thinking=False, params=params, temperature=.7, top_p=.97)
    before = deepcopy(cfg)
    assert with_reasoning_level(cfg, 'max') is cfg
    assert effective_thinking(cfg) is False
    assert effective_reasoning_level(cfg, 'max') == ''
    assert output_budget(cfg) == 8192
    request = payload(cfg)
    assert request['temperature'] == .7 and 'top_p' not in request
    if protocol == 'openai':
        assert request['reasoning']['effort'] == 'none'
        assert 'reasoning' not in request.get('extra_body', {})
    elif protocol == 'anthropic':
        assert request['thinking'] == {'type': 'disabled'}
        assert 'thinking' not in request.get('extra_body', {})
        assert 'output_config' not in request
    else:
        assert request['extra_body']['thinking'] == {'type': 'disabled'}
        assert 'reasoning_effort' not in request and 'reasoning_effort' not in request['extra_body']
    assert cfg == before


@pytest.mark.parametrize('mode', [None, True])
@pytest.mark.parametrize('protocol', ['openai-compat', 'openai', 'anthropic'])
def test_temperature_and_top_p_follow_separate_rules(protocol, mode):
    cfg = config(protocol, thinking=mode, temperature=.7, top_p=.8)
    request = payload(cfg)
    assert 'temperature' not in request
    assert request['top_p'] == .95
    assert cfg.temperature == .7 and cfg.top_p == .8
    effective = with_reasoning_level(cfg, 'max')
    assert effective.top_p == .8 and effective.temperature == .7
    assert generation_parameters(effective)['top_p'] == .95


def test_advanced_overrides_cannot_restore_ignored_sampling_parameters():
    cfg = config(params={'temperature': .5, 'extra_body': {'temperature': .8, 'top_p': .96, 'route': 'local'}})
    original = deepcopy(cfg)
    values = generation_parameters(cfg)
    assert 'temperature' not in values and 'temperature' not in values['extra_body']
    assert values['extra_body'] == {'top_p': .96, 'route': 'local'}
    assert cfg == original


def test_namespaced_deepseek_and_explicit_none_effort_are_resolved_consistently():
    cfg = replace(config(), model='deepseek-ai/deepseek-flash')
    assert effective_thinking(cfg) is True
    assert effective_reasoning_level(cfg) == 'high'
    cfg = replace(cfg, params={'reasoning_effort': 'none'})
    assert effective_thinking(cfg) is False
    assert effective_reasoning_level(cfg) == ''
    assert sampling_policy(cfg).temperature
    assert output_budget(cfg) == 8192


def test_native_anthropic_explicit_off_overrides_adaptive_thinking():
    cfg = ProviderConfig('offline', 'anthropic', 'key', 'claude-opus-4-6', thinking=False,
                         params={'thinking': {'type': 'adaptive'}, 'extra_body': {'thinking': {'type': 'adaptive'}}})
    request = payload(cfg)
    assert request['thinking'] == {'type': 'disabled'}
    assert 'thinking' not in request.get('extra_body', {})


def test_native_responses_explicit_off_is_not_just_hiding_summaries():
    cfg = ProviderConfig('offline', 'openai', 'key', 'gpt-5.1', thinking=False,
                         params={'reasoning': {'effort': 'high', 'summary': 'auto'}})
    request = payload(cfg)
    assert request['reasoning'] == {'effort': 'none'}


@pytest.mark.parametrize('protocol,key', [('openai', 'reasoning'), ('openai-compat', 'reasoning_effort')])
def test_explicit_off_for_unknown_endpoints_is_not_silently_dropped(protocol, key):
    cfg = ProviderConfig('offline', protocol, 'key', 'custom-reasoning-model', thinking=False)
    request = payload(cfg)
    assert request[key] == ({'effort': 'none'} if protocol == 'openai' else 'none')
