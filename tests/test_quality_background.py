from copy import deepcopy
from types import SimpleNamespace

import pytest

from codepulse.config import ProviderConfig
from codepulse.llm import generation_options, summary_provider_for
from codepulse.reasoning import reasoning_active, with_reasoning_level


@pytest.mark.parametrize('summary_model', ['', 'qwen3.6-flash', 'qwen3.5-flash'])
def test_summary_has_independent_reasoning_even_without_a_different_model(monkeypatch, summary_model):
    import codepulse.llm as llm
    cfg = with_reasoning_level(ProviderConfig(
        'q', 'openai-compat', 'test-key', 'qwen3.6-flash', provider='dashscope',
        max_output_tokens=32768, summary_model=summary_model,
        base_url='https://example.invalid/v1'), 'high')
    original = deepcopy(cfg)
    monkeypatch.setattr(llm, 'new_provider', lambda background: SimpleNamespace(config=background))
    summary = summary_provider_for(cfg)
    assert summary is not None
    assert not reasoning_active(summary.config)
    assert generation_options(summary.config)['extra_body'] == {'enable_thinking': False}
    assert summary.config.model == (summary_model or cfg.model)
    assert summary.config.base_url == cfg.base_url
    assert cfg == original and reasoning_active(cfg)


def test_non_reasoning_summary_can_reuse_the_chat_connection(monkeypatch):
    import codepulse.llm as llm
    def unexpected(_config):
        raise AssertionError('unnecessary client created')
    monkeypatch.setattr(llm, 'new_provider', unexpected)
    assert summary_provider_for(ProviderConfig('x', 'openai-compat', 'test-key', 'custom-model')) is None


def test_mandatory_reasoning_model_is_not_sent_a_fake_disable_switch(monkeypatch):
    import codepulse.llm as llm
    monkeypatch.setattr(llm, 'new_provider', lambda background: SimpleNamespace(config=background))
    summary = summary_provider_for(ProviderConfig('o', 'openai', 'test-key', 'gpt-5-pro'))
    assert summary is not None and reasoning_active(summary.config)
    assert summary.config.thinking is not False
    assert summary.config.max_output_tokens >= 16384
