"""Context capacity survives persistence and governs the actual request budget."""

import asyncio

import pytest

from codepulse.compact.budget import compaction_threshold, input_limit, safety_margin
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.config import ProviderConfig, load, save_providers
from codepulse.llm import new_provider


@pytest.mark.parametrize('protocol', ['openai', 'openai-compat', 'anthropic'])
def test_200k_configuration_reaches_provider_and_compaction(tmp_path, monkeypatch, protocol):
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    config = ProviderConfig('qwen', protocol, 'offline-key', 'qwen3.6-flash',
                            context_window=200_000)
    path = save_providers(tmp_path, [config])
    restored = load(path).providers[0]
    provider = new_provider(restored)
    try:
        manager = ContextManager(provider, new_session_runtime(tmp_path))
        assert restored.context_window == provider.context_window == manager.context_window == 200_000
        assert manager.auto_threshold == compaction_threshold(200_000, 4096) == 164_904
        assert manager.input_limit(4096) == 164_904
        # Large generation budgets must reduce input space even with 200K capacity.
        assert manager.input_limit(65_536) == 103_464
    finally:
        asyncio.run(provider._client.close())


def test_300k_configuration_reaches_provider_and_compaction(tmp_path, monkeypatch):
    """300K 不是「改个分母」：磁盘配置 → provider → 压缩阈值 → 请求预算都要跟着走。"""
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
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
        assert manager.auto_threshold == compaction_threshold(300_000, 32_768) == 236_232
        assert manager.input_limit(32_768) == 236_232
        # 输出预留大到吃掉余量时，输入上限按窗口 − 输出 − 安全余量 − 阶段余量收窄。
        assert manager.input_limit(150_000) == 119_000
    finally:
        asyncio.run(provider._client.close())


@pytest.mark.parametrize('protocol', ['openai', 'openai-compat', 'anthropic'])
def test_512k_configuration_reaches_provider_and_compaction(tmp_path, monkeypatch, protocol):
    """512K 全链路：磁盘配置 → provider → 压缩阈值 → 请求预算 → 环境提示与后台摘要上限。"""
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    from codepulse.prompt.environment import gather_environment
    from codepulse.reasoning import output_budget

    config = ProviderConfig('dashscope', protocol, 'offline-key',
                            'deepseek-v4.1-flash-1017', context_window=512_000,
                            max_output_tokens=32_768)
    path = save_providers(tmp_path, [config])
    assert 'context_window: 512000' in path.read_text(encoding='utf-8')
    restored = load(path).providers[0]
    provider = new_provider(restored)
    try:
        assert restored.context_window == provider.context_window == 512_000
        assert output_budget(restored) == 32_768
        assert restored.for_background_model('qwen3.6-flash').context_window == 512_000
        manager = ContextManager(provider, new_session_runtime(tmp_path))
        assert manager.context_window == 512_000
        assert manager.auto_threshold == compaction_threshold(512_000, 32_768) == 448_232
        assert safety_margin(512_000) == 3_000
        assert manager.input_limit(32_768) == 448_232
        assert manager.input_limit(65_536) == 415_464
        assert manager.input_limit(131_072) == 349_928
        env = gather_environment('v5', restored.model, tmp_path, include_git=False,
                                 context_window=provider.context_window).render()
        assert '上下文窗口: 512000 tokens' in env
    finally:
        asyncio.run(provider._client.close())


@pytest.mark.parametrize('window,output,expected', [
    (200_000, 4096, 164_904), (128_000, 4096, 92_904),
    (1_000_000, 4096, 964_904), (400_000, 4096, 364_904),
    (262_144, 4096, 227_048), (1_000_000, 150_000, 819_000),
    (200_000, 65_536, 103_464), (10_000, 4096, 2_404),
    (300_000, 4096, 264_904), (300_000, 32_768, 236_232), (300_000, 150_000, 119_000),
    (512_000, 4096, 476_904), (512_000, 32_768, 448_232), (512_000, 65_536, 415_464),
    (512_000, 131_072, 349_928),
    (10_000, 10_000, 0),
])
def test_input_limit_reserves_output_and_safety(monkeypatch, window, output, expected):
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    assert input_limit(window, output) == expected
    assert expected + output + safety_margin(window) <= window or expected == 0


@pytest.mark.parametrize('window,used', [(200_000, 140_000), (512_000, 440_000), (1_000_000, 300_000), (1_000_000, 900_000)])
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


def test_512k_desktop_and_tui_meters_and_turn_sync(tmp_path, monkeypatch):
    """512K 在桌面端弹窗（191.1K / 512K）、TurnStateSync 同步与 TUI 状态栏均保持同一口径。"""
    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    from types import SimpleNamespace
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    from codepulse.desktop import desktop_events as events
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.shell import desktop_panels
    from codepulse.tui.view import context_meter

    assert desktop_panels.tokens_text(512_000) == '512K'
    assert context_meter(191_100, 512_000, compaction_threshold(512_000)).plain == 'ctx 37% (191.1K/512K)'

    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    app.setQuitOnLastWindowClosed(False)
    providers = [ProviderConfig('dashscope', 'openai-compat', 'offline-key',
                                'qwen3.6-flash', context_window=512_000)]
    monkeypatch.setattr(desktop_glass, 'load', lambda _path: SimpleNamespace(providers=providers))
    win = desktop_glass.SilverDesktopApp(tmp_path)
    try:
        assert win.context_window == 512_000
        assert win.context_ring.window_tokens == 512_000
        assert win.context_ring.threshold == 476_904

        win.show_usage = True
        win.conversation.add_user('测试 512K 上下文')
        win.conversation.update_usage(191_100)
        win.context_ring.show_popup()
        assert win.context_ring.popup.usage.text() == '已使用 37.3%'
        assert win.context_ring.popup._fraction.text() == '191.1K / 512K'
        win.context_ring.hide_popup()

        win.conversation.update_usage(476_904)
        win.context_ring.show_popup()
        assert '已达压缩阈值' in win.context_ring.popup._headroom.text()
        assert win.context_ring.popup._fraction.text() == '476.9K / 512K'
        win.context_ring.hide_popup()

        # Worker 线程先写入 context_window 后发出 TurnStateSync 时，GUI 线程仍会刷新圆环。
        win.context_window = 512_000
        win.context_ring.window_tokens = 300_000
        win.messages.put(events.TurnStateSync(
            tool_count=0,
            mcp_summary=(),
            context_window=512_000,
            live_provider=None,
            live_registry=None,
            live_permission=None,
        ))
        win.conversation_view._drain()
        assert win.context_ring.window_tokens == 512_000
        assert win.context_ring.threshold == 476_904
    finally:
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


@pytest.mark.parametrize(("tokens", "label"), [
    (999, "999"), (1_000, "1K"), (65_536, "65.5K"), (128_000, "128K"), (131_072, "131.1K"),
    (512_000, "512K"), (999_999, "1M"), (1_000_000, "1M"), (1_048_576, "1.049M"),
])
def test_token_labels_are_consistent_across_settings_picker_and_meter(tokens, label):
    from codepulse.desktop.settings.desktop_provider_editor import preset_label
    from codepulse.desktop.shell.desktop_panels import tokens_text
    from codepulse.tui.view import context_meter

    assert preset_label(tokens) == tokens_text(tokens) == label
    assert context_meter(1, tokens).plain.endswith(f"/{label})")
