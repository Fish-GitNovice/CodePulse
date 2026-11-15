"""Context capacity survives persistence and governs the actual request budget."""

import asyncio

import pytest

from codepulse.compact.budget import compaction_threshold, input_limit, safety_margin
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.config import ProviderConfig, load, save_providers
from codepulse.llm import new_provider


@pytest.mark.parametrize('protocol', ['openai', 'openai-compat', 'anthropic'])
def test_200k_configuration_reaches_provider_and_compaction(tmp_path, protocol):
    config = ProviderConfig('qwen', protocol, 'offline-key', 'qwen3.6-flash',
                            context_window=200_000)
    path = save_providers(tmp_path, [config])
    restored = load(path).providers[0]
    provider = new_provider(restored)
    try:
        manager = ContextManager(provider, new_session_runtime(tmp_path))
        assert restored.context_window == provider.context_window == manager.context_window == 200_000
        assert manager.auto_threshold == compaction_threshold(200_000) == 175_000
        assert manager.input_limit(4096) == 175_000
        # Large generation budgets must reduce input space even with 200K capacity.
        assert manager.input_limit(65_536) == 131_464
    finally:
        asyncio.run(provider._client.close())


def test_300k_configuration_reaches_provider_and_compaction(tmp_path):
    """300K 不是「改个分母」：磁盘配置 → provider → 压缩阈值 → 请求预算都要跟着走。"""
    config = ProviderConfig('dashscope', 'openai-compat', 'offline-key',
                            'deepseek-v4.1-flash-1017', context_window=300_000,
                            max_output_tokens=32_768)
    path = save_providers(tmp_path, [config])
    assert 'context_window: 300000' in path.read_text(encoding='utf-8')
    restored = load(path).providers[0]
    provider = new_provider(restored)
    try:
        assert restored.context_window == provider.context_window == 300_000
        manager = ContextManager(provider, new_session_runtime(tmp_path))
        assert manager.context_window == 300_000
        assert manager.auto_threshold == compaction_threshold(300_000) == 262_500
        # 32K 输出预留仍然剩下 264,232，低于阈值，故输入上限就是阈值本身。
        assert manager.input_limit(32_768) == 262_500
        # 输出预留大到吃掉余量时，输入上限按窗口 − 输出 − 安全余量收窄。
        assert manager.input_limit(150_000) == 147_000
    finally:
        asyncio.run(provider._client.close())


@pytest.mark.parametrize('window,output,expected', [
    (200_000, 4096, 175_000), (128_000, 4096, 95_000),
    (1_000_000, 4096, 875_000), (400_000, 4096, 350_000),
    (262_144, 4096, 229_376), (1_000_000, 150_000, 847_000),
    (200_000, 65_536, 131_464), (10_000, 4096, 5000),
    (300_000, 4096, 262_500), (300_000, 32_768, 262_500), (300_000, 150_000, 147_000),
    (10_000, 10_000, 0),
])
def test_input_limit_reserves_output_and_safety(window, output, expected):
    assert input_limit(window, output) == expected
    assert expected + output + safety_margin(window) <= window or expected == 0


@pytest.mark.parametrize('window,used', [(200_000, 140_000), (1_000_000, 300_000), (1_000_000, 850_000)])
def test_agent_uses_available_window_without_premature_compaction(tmp_path, window, used):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.llm import Message, StreamEnd, TextDelta
    from codepulse.tool import Registry

    class Provider:
        name = model = 'offline'
        context_window = window
        _max_output_tokens = 4096

        async def stream(self, request):
            self.request = request
            yield TextDelta('done')
            yield StreamEnd()

    provider = Provider()
    conversation = Conversation([Message('user', 'continue')])
    conversation.update_usage(used)
    agent = Agent(provider, Registry(tmp_path), system='Continue the task.')

    async def run():
        return [event async for event in agent.run(conversation)]

    events = asyncio.run(run())
    assert not any(event.err or event.compact for event in events)
    assert provider.request.messages[0].content == 'continue'
    assert conversation.history[-1].content == 'done'
