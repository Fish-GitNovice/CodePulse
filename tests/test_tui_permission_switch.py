"""终端版权限切换的可见性验证。

权限切换**早就存在**（Shift+Tab 循环、``/permission mode``、设置页下拉），缺的是
"界面上看得见"：① 主界面没有任何键位提示；② 切完只有状态栏换个词，没有回显。
这里验证补齐后的三件事：键位提示、切换回显条、``/permission`` 详情列表——
并且明确它**不是**模型面板那种选择器：不接管按键、无确认步骤、自动消失。
"""

import asyncio
import io

import yaml
from rich.console import Console
from textual.widgets import Static

from codepulse.config import ProviderConfig
from codepulse.tool import new_default_registry
from codepulse.tui.app import CodePulseApp, InputArea
from codepulse.tui.view import permission_strip, status_bar, topbar_view


class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 100_000
        self._max_output_tokens = 4096


def _app(tmp_path, monkeypatch) -> CodePulseApp:
    monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
    providers = [ProviderConfig("offline", "openai", "unused", "gpt-6")]
    return CodePulseApp(providers, registry=new_default_registry(tmp_path), preferences_path=str(tmp_path / "settings.yaml"))


def _text(renderable) -> str:
    output = io.StringIO()
    Console(file=output, width=160, color_system=None).print(renderable)
    return output.getvalue()


def _strip_text(app) -> str:
    return _text(app.query_one("#permission-strip", Static).content)


def _last_log_text(app) -> str:
    blocks = list(app.query_one("#log").query(".transcript-block"))
    assert blocks, "转录流里应该已经写入提示"
    return _text(blocks[-1].content)


async def _submit(app, text: str) -> None:
    await app._submit(InputArea.Submitted(text))


def test_shift_tab_cycles_mode_and_flashes_the_strip(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause()
            assert not app.query_one("#permission-strip", Static).display

            await pilot.press("shift+tab")
            await pilot.pause()
            assert app.permission_engine.mode == "acceptEdits"
            user_defaults = yaml.safe_load(
                (app.permission_engine.rules.user_dir / "permissions.yaml").read_text(encoding="utf-8")
            )
            assert user_defaults["defaultMode"] == "acceptEdits"

            # 回显条亮着：四个档位都在，当前档位是唯一实心点。
            assert app.query_one("#permission-strip", Static).display
            strip = _strip_text(app)
            for label in ("默认权限", "帮我批准", "规划", "完全访问"):
                assert label in strip
            assert strip.count("●") == 1 and strip.count("○") == 3
            assert "帮我批准" in strip
            assert "Shift+Tab 继续切换" in strip

            await pilot.press("shift+tab")
            await pilot.pause()
            assert app.permission_engine.mode == "plan"

    asyncio.run(check())


def test_strip_hides_itself_and_never_captures_typing(tmp_path, monkeypatch):
    async def check():
        # 缩短自动消失的时限，让计时器在测试里真的走完一遍。
        monkeypatch.setattr(CodePulseApp, "PERMISSION_STRIP_SECONDS", 0.05)
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause()
            await pilot.press("shift+tab")
            await pilot.pause()
            await pilot.pause(0.3)
            assert not app.query_one("#permission-strip", Static).display, "回显条应自动消失"
            assert app._permission_strip_timer is None
            assert app.permission_engine.mode == "acceptEdits"

            # 回显条不是选择器：消失与否都不接管按键，打字照常进输入框。
            app.query_one("#input", InputArea).insert("hello")
            await pilot.pause()
            assert app.query_one("#input", InputArea).text == "hello"

    asyncio.run(check())


def test_enter_dismisses_the_strip_without_waiting(tmp_path, monkeypatch):
    async def check():
        # 自动消失留得很久：确认收起是 Enter 干的，不是定时器碰巧走完。
        monkeypatch.setattr(CodePulseApp, "PERMISSION_STRIP_SECONDS", 30.0)
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause()
            await pilot.press("shift+tab")
            await pilot.pause()
            strip = app.query_one("#permission-strip", Static)
            assert strip.display
            assert "Enter 收起" in _strip_text(app)

            await pilot.press("enter")
            await pilot.pause()
            assert not strip.display, "回车应立刻收起回显条"
            assert app._permission_strip_timer is None
            assert app.permission_engine.mode == "acceptEdits"

            # 收起后 Enter 还是原来的 Enter：有内容照常提交。
            app.query_one("#input", InputArea).load_text("/permission mode plan")
            await pilot.press("enter")
            await pilot.pause()
            assert app.permission_engine.mode == "plan"

    asyncio.run(check())


def test_permission_command_lists_modes_with_the_current_one(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause()
            await _submit(app, "/permission")
            await pilot.pause()
            text = _last_log_text(app)
            assert "当前权限模式" in text
            for label in ("默认权限", "帮我批准", "规划", "完全访问权限"):
                assert label in text
            assert text.count("●") == 1 and text.count("○") == 3
            assert "Shift+Tab" in text and "/permission mode" in text

    asyncio.run(check())


def test_model_panel_blocks_the_permission_cycle(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause()
            await _submit(app, "/model")
            await pilot.pause()
            assert app.model_menu.active

            await pilot.press("shift+tab")
            await pilot.pause()
            assert app.permission_engine.mode == "default", "模型面板开着时 Shift+Tab 不该改权限档"
            assert not app.query_one("#permission-strip", Static).display

    asyncio.run(check())


def test_chrome_hints_follow_the_width():
    # 顶栏只留"团队 / 挡位"两个开关：权限键位归状态栏、帮助与退出不再常驻。
    top = _text(topbar_view("0.1.0"))
    assert "Ctrl+T 团队" in top and "Ctrl+G 挡位" in top
    for retired in ("Shift+Tab", "帮助", "Ctrl+C", "/help"):
        assert retired not in top

    # 状态栏：右侧固定 ⚡ 挡位 + Shift+Tab 权限——权限切换唯一的常驻入口。
    # 全量装不下只减左侧（用量 → 权限段），右侧提示不再随宽度丢。
    wide_bar = _text(status_bar(
        "gpt-6", "x", permission_mode="default", capability="balanced",
        context_tokens=0, context_window=200_000, width=160,
    ))
    assert "⚡ 均匀" in wide_bar and "Shift+Tab 权限" in wide_bar
    for retired in ("帮助", "/help", "Ctrl+K", "Ctrl+T"):
        assert retired not in wide_bar

    narrow_bar = _text(status_bar(
        "gpt-6", "x", permission_mode="default", capability="balanced",
        context_tokens=0, context_window=200_000, width=60,
    ))
    assert "Shift+Tab 权限" in narrow_bar


def test_strip_degrades_on_narrow_width():
    # 窄屏只报当前档位 + 键位，不铺开四个档位。
    narrow = _text(permission_strip("acceptEdits", width=80))
    assert "帮我批准" in narrow and "Shift+Tab 切换" in narrow
    assert "规划" not in narrow
    full = _text(permission_strip("default"))
    assert "默认权限" in full and "规划" in full and "继续切换" in full
