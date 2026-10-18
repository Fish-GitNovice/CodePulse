"""终端版「性能挡位」（能力模式）的闭环验证。

对齐桌面端的三件事：① 输入框内可见；② 纯键盘可选；③ 真正改写了生成参数
（提示词约束 + 单轮 token 预算），并持久化到应用级偏好。
"""

import asyncio
import io

from rich.console import Console
from rich.text import Text
from textual.widgets import Static

from codepulse.capability import CAPABILITY_DIRECTIVES
from codepulse.config import ProviderConfig
from codepulse.preferences import load_preferences
from codepulse.tool import new_default_registry
from codepulse.tui.app import CodePulseApp
from codepulse.tui.settings import SettingsResult


class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 100_000
        self._max_output_tokens = 4096


def _plain(renderable) -> str:
    return renderable.plain if isinstance(renderable, Text) else str(renderable)


def _bar_text(app) -> str:
    """当前档位显示在状态栏右侧的 ⚡ 徽标上（不再单独占一行）。"""
    content = app.query_one("#statusbar", Static).content
    if isinstance(content, Text):
        return content.plain
    # 状态栏是一个 Table（左右两列），需要真正渲染一遍才能取到文字。
    output = io.StringIO()
    Console(file=output, width=200, color_system=None).print(content)
    return output.getvalue()


def _menu_text(app) -> str:
    return _plain(app.query_one("#capability-menu", Static).content)


def _app(tmp_path, monkeypatch) -> CodePulseApp:
    monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
    providers = [ProviderConfig("one", "openai", "unused", "model-a")]
    return CodePulseApp(
        providers,
        registry=new_default_registry(tmp_path),
        preferences_path=str(tmp_path / "settings.yaml"),
    )


def test_capability_defaults_to_balanced_and_is_visible_in_the_status_bar(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            assert app.capability_mode == "balanced"
            bar = _bar_text(app)
            assert "⚡ 均匀" in bar and "Shift+Tab 权限" in bar

    asyncio.run(check())


def test_ctrl_g_picker_is_keyboard_only(tmp_path, monkeypatch):
    """↑/↓ 移动 + Enter 确认：全程不依赖鼠标。"""

    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.press("ctrl+g")
            await pilot.pause()
            assert app.capability_menu.active
            assert app.query_one("#capability-menu", Static).display
            assert "快速" in _menu_text(app) and "极致" in _menu_text(app)

            await pilot.press("down")
            await pilot.pause()
            assert app.capability_menu.cursor == 2  # 均匀 → 极致

            await pilot.press("enter")
            await pilot.pause()
            assert not app.capability_menu.active
            assert app.capability_mode == "thorough"
            assert app.provider._max_output_tokens == 8192
            assert load_preferences(app.preferences_path, provider_count=1).capability_mode == "thorough"
            assert "⚡ 极致" in _bar_text(app)

    asyncio.run(check())


def test_number_key_selects_directly_and_escape_cancels(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.press("ctrl+g")
            await pilot.pause()
            await pilot.press("1")
            await pilot.pause()
            assert app.capability_mode == "fast"
            assert app.provider._max_output_tokens == 1024

            await pilot.press("ctrl+g")
            await pilot.pause()
            await pilot.press("down")
            await pilot.press("escape")
            await pilot.pause()
            assert not app.capability_menu.active
            assert app.capability_mode == "fast"  # Esc 只关选择器，不改档位

    asyncio.run(check())


def test_balanced_restores_provider_default_output_budget(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            app._set_capability_mode("thorough")
            assert app.provider._max_output_tokens == 8192
            app._set_capability_mode("balanced")
            # 均匀档不覆盖：恢复 provider 出厂预算。
            assert app.provider._max_output_tokens == 4096

    asyncio.run(check())


def test_capability_directive_is_injected_into_the_system_prompt(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            for mode, directive in CAPABILITY_DIRECTIVES.items():
                app._set_capability_mode(mode)
                assert directive in app.agent_system_prompt()

    asyncio.run(check())


def test_permission_and_settings_changes_preserve_capability(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            app._set_capability_mode("thorough")
            app._set_permission_mode("acceptEdits")
            assert app.capability_mode == "thorough"

            app._apply_settings(SettingsResult(
                provider_index=0, show_usage=True, theme="dark", max_iterations=25,
                show_elapsed=True, enabled_tools=app.preferences.enabled_tools,
                permission_mode="default", show_thinking=True,
            ))
            assert app.capability_mode == "thorough"
            assert load_preferences(app.preferences_path, provider_count=1).capability_mode == "thorough"

    asyncio.run(check())


def test_slash_command_switches_and_reports(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            await app._submit(_submitted("/capability fast"))
            await pilot.pause()
            assert app.capability_mode == "fast"

            await app._submit(_submitted("/capability"))
            await pilot.pause()
            await app._submit(_submitted("/capability next"))
            await pilot.pause()
            assert app.capability_mode == "balanced"

    asyncio.run(check())


def _submitted(text: str):
    from codepulse.tui.app import InputArea

    return InputArea.Submitted(text)
