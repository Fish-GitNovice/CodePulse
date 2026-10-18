"""终端版「切换模型」（/model）的闭环验证。

对齐设计稿的三件事：① 输入框上方列出全部已配置模型；② 当前使用的那条有明确
标识；③ 切换有入口、有确认、有回执，并真正重建 provider、写进偏好。
"""

import asyncio
import io

from rich.console import Console
from textual.widgets import Static

from codepulse.config import ProviderConfig
from codepulse.preferences import load_preferences
from codepulse.tool import new_default_registry
from codepulse.tui.app import CodePulseApp, InputArea
from codepulse.tui.settings import ConfirmScreen


class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 100_000
        self._max_output_tokens = 4096


def _app(tmp_path, monkeypatch) -> CodePulseApp:
    monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
    path = tmp_path / "settings.yaml"
    # 预先写一份偏好：多 provider 时启动会先弹 provider 选择屏，这里只要切换功能。
    path.write_text("version: 3\nprovider_index: 0\n", encoding="utf-8")
    providers = [
        ProviderConfig("CodePulse", "openai", "unused", "gpt-5.6-sol"),
        ProviderConfig("OpenAI", "openai", "unused", "gpt-6"),
        ProviderConfig("Anthropic", "anthropic", "unused", "claude-sonnet"),
    ]
    return CodePulseApp(providers, registry=new_default_registry(tmp_path), preferences_path=str(path))


def _panel_text(app) -> str:
    content = app.query_one("#model-menu", Static).content
    output = io.StringIO()
    Console(file=output, width=110, color_system=None).print(content)
    return output.getvalue()


def _last_log_text(app) -> str:
    """把转录流里已写入的块渲染成纯文本（最近一块）。"""
    blocks = list(app.query_one("#log").query(".transcript-block"))
    assert blocks, "转录流里应该已经写入提示"
    output = io.StringIO()
    Console(file=output, width=120, color_system=None).print(blocks[-1].content)
    return output.getvalue()


def _submitted(text: str):
    return InputArea.Submitted(text)


async def _open_panel(app, pilot) -> None:
    await app._submit(_submitted("/model"))
    await pilot.pause()


def test_model_panel_lists_models_and_marks_the_current_one(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            assert not app.query_one("#model-menu", Static).display

            await _open_panel(app, pilot)
            assert app.model_menu.active
            assert app.query_one("#model-menu", Static).display

            panel = _panel_text(app)
            assert "选择下次对话使用的模型" in panel
            assert "Esc 关闭" in panel
            assert "gpt-5.6-sol" in panel and "gpt-6" in panel and "claude-sonnet" in panel
            # 当前使用的那条有独立标识，且只有一条。
            assert panel.count("✓ 当前使用") == 1
            assert "共 3 个模型" in panel
            # 高亮默认落在当前模型上：Enter 直接按下去等于「不切换」。
            assert app.model_menu.selected().index == 0

            # 面板在输入框上方，且真的占了版面（不是零高度的隐形层）。
            menu_region = app.query_one("#model-menu", Static).region
            input_region = app.query_one("#inputbar").region
            assert menu_region.height >= 7
            assert menu_region.y + menu_region.height <= input_region.y

    asyncio.run(check())


def test_typing_filters_and_enter_switches_model(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            await _open_panel(app, pilot)

            for char in "claude":
                await pilot.press(char)
            await pilot.pause()
            assert app.model_menu.query == "claude"
            panel = _panel_text(app)
            assert "claude-sonnet" in panel
            assert "gpt-6" not in panel
            assert "匹配 1 / 3 个" in panel

            await pilot.press("enter")
            await pilot.pause()
            assert not app.model_menu.active
            assert app.current_provider_index == 2
            assert app.provider.model == "claude-sonnet"
            assert load_preferences(app.preferences_path, provider_count=3).provider_index == 2
            assert "已切换到" in _last_log_text(app)
            assert "claude-sonnet" in _last_log_text(app)

    asyncio.run(check())


def test_escape_closes_the_panel_without_switching(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            await _open_panel(app, pilot)
            await pilot.press("down")
            await pilot.press("escape")
            await pilot.pause()
            assert not app.model_menu.active
            assert not app.query_one("#model-menu", Static).display
            assert app.current_provider_index == 0

    asyncio.run(check())


def test_switching_with_history_asks_before_clearing(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            app.conversation.add_user("这段对话别弄丢")
            await _open_panel(app, pilot)
            await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()

            assert isinstance(app.screen, ConfirmScreen)
            await pilot.click("#cancel")
            await pilot.pause()
            assert app.current_provider_index == 0
            assert app.conversation.history[0].content == "这段对话别弄丢"

            await _open_panel(app, pilot)
            await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.click("#confirm")
            await pilot.pause()
            assert app.current_provider_index == 1
            assert app.provider.model == "gpt-6"
            assert not app.conversation.history
            assert "已开启新会话" in _last_log_text(app)

    asyncio.run(check())


def test_direct_switch_by_name_and_unknown_name(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            await app._submit(_submitted("/model gpt-6"))
            await pilot.pause()
            assert app.current_provider_index == 1

            # 已经是当前模型：给回执，不重复重建 provider。
            await app._submit(_submitted("/model gpt-6"))
            await pilot.pause()
            assert "无需切换" in _last_log_text(app)

            await app._submit(_submitted("/model 不存在"))
            await pilot.pause()
            assert "没有找到模型" in _last_log_text(app)
            assert app.current_provider_index == 1

    asyncio.run(check())
