import asyncio

from textual.widgets import Checkbox, Select

from codepulse.config import ProviderConfig
from codepulse.preferences import load_preferences
from codepulse.tool import new_default_registry
from codepulse.tui.app import CodePulseApp
from codepulse.tui.settings import ConfirmScreen, SettingsScreen


class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 10000


def test_settings_save_persists_provider_and_usage(monkeypatch, tmp_path):
    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        providers = [
            ProviderConfig("one", "openai", "unused", "model-a"),
            ProviderConfig("two", "openai", "unused", "model-b"),
        ]
        path = tmp_path / "settings.yaml"
        app = CodePulseApp(providers, registry=new_default_registry(tmp_path), preferences_path=str(path))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            await pilot.press("left")
            await pilot.pause()
            assert isinstance(app.screen, SettingsScreen)
            app.screen.query_one("#provider", Select).value = 1
            app.screen.query_one("#usage", Checkbox).value = False
            app.screen.query_one("#theme", Select).value = "dark"
            app.screen.query_one("#max-iterations", Select).value = 50
            app.screen.query_one("#elapsed", Checkbox).value = False
            app.screen.query_one("#tool-bash", Checkbox).value = False
            await pilot.press("ctrl+s")
            await pilot.pause()

            assert app.current_provider_index == 1
            assert app.provider.model == "model-b"
            assert load_preferences(path, provider_count=2).provider_index == 1
            saved = load_preferences(path, provider_count=2)
            assert not saved.show_usage
            assert saved.theme == "dark"
            assert saved.max_iterations == 50
            assert not saved.show_elapsed
            assert "bash" not in saved.enabled_tools

    asyncio.run(check())


def test_switching_provider_with_history_requires_confirmation(monkeypatch, tmp_path):
    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        providers = [
            ProviderConfig("one", "openai", "unused", "model-a"),
            ProviderConfig("two", "openai", "unused", "model-b"),
        ]
        app = CodePulseApp(providers, registry=new_default_registry(tmp_path), preferences_path=str(tmp_path / "settings.yaml"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            app.conversation.add_user("keep this until confirmed")
            await pilot.press("left")
            await pilot.pause()
            app.screen.query_one("#provider", Select).value = 1
            await pilot.press("ctrl+s")
            await pilot.pause()

            assert isinstance(app.screen, ConfirmScreen)
            await pilot.click("#cancel")
            await pilot.pause()
            assert app.current_provider_index == 0
            assert app.conversation.history[0].content == "keep this until confirmed"

    asyncio.run(check())


def _last_log_text(app) -> str:
    from rich.text import Text as RichText

    blocks = list(app.query_one("#log").query(".transcript-block"))
    assert blocks, "转录流里应该已经写入提示"
    content = blocks[-1].render() if hasattr(blocks[-1], "render") else blocks[-1].content
    return content.plain if isinstance(content, RichText) else str(content)


def test_open_settings_without_providers_writes_hint_instead_of_crashing(monkeypatch, tmp_path):
    """0 个 provider 时设置页的 Select 会抛 EmptySelectError；
    正确行为是不弹屏、把配置方法写进转录。"""
    async def check():
        app = CodePulseApp([], registry=new_default_registry(tmp_path), preferences_path=str(tmp_path / "settings.yaml"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            await pilot.press("left")
            await pilot.pause()
            assert len(app.screen_stack) == 1, "空 provider 不应弹出设置屏（会崩）"
            assert "尚未配置任何 provider" in _last_log_text(app)

    asyncio.run(check())


def test_submit_without_provider_reports_instead_of_silent_drop(monkeypatch, tmp_path):
    """provider 未就绪时提交消息：必须有可见报错，不能静默吞掉（会被当成卡死）。"""
    from codepulse.tui.app import InputArea

    async def check():
        app = CodePulseApp([], registry=new_default_registry(tmp_path), preferences_path=str(tmp_path / "settings.yaml"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            await app._submit(InputArea.Submitted("你好"))
            await pilot.pause()
            assert app.stream_task is None
            assert "模型尚未就绪" in _last_log_text(app)

    asyncio.run(check())


def _last_log_text(app) -> str:
    from rich.text import Text as RichText

    blocks = list(app.query_one("#log").query(".transcript-block"))
    assert blocks, "转录流里应该已经写入提示"
    content = blocks[-1].render() if hasattr(blocks[-1], "render") else blocks[-1].content
    return content.plain if isinstance(content, RichText) else str(content)


def test_open_settings_without_providers_writes_hint_instead_of_crashing(monkeypatch, tmp_path):
    """0 个 provider 时设置页的 Select 会抛 EmptySelectError；
    正确行为是不弹屏、把配置方法写进转录。"""
    async def check():
        app = CodePulseApp([], registry=new_default_registry(tmp_path), preferences_path=str(tmp_path / "settings.yaml"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            await pilot.press("left")
            await pilot.pause()
            assert len(app.screen_stack) == 1, "空 provider 不应弹出设置屏（会崩）"
            assert "尚未配置任何 provider" in _last_log_text(app)

    asyncio.run(check())


def test_submit_without_provider_reports_instead_of_silent_drop(monkeypatch, tmp_path):
    """provider 未就绪时提交消息：必须有可见报错，不能静默吞掉（会被当成卡死）。"""
    from codepulse.tui.app import InputArea

    async def check():
        app = CodePulseApp([], registry=new_default_registry(tmp_path), preferences_path=str(tmp_path / "settings.yaml"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            await app._submit(InputArea.Submitted("你好"))
            await pilot.pause()
            assert app.stream_task is None
            assert "模型尚未就绪" in _last_log_text(app)

    asyncio.run(check())
