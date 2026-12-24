import asyncio
import json
from pathlib import Path

import pytest
import yaml
from textual.widgets import Select

from codepulse.config import ProviderConfig
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.tool import new_default_registry
from codepulse.tui.app import InputArea, CodePulseApp
from codepulse.tui.settings import InlinePermission, SettingsScreen
from codepulse.tui.transcript import Transcript

from tui_wait import settle


class WriteProvider:
    name = model = "offline"
    context_window = 100_000

    def __init__(self):
        self.requests = 0

    async def stream(self, conversation, system="", tools=None):
        self.requests += 1
        if self.requests == 1:
            yield ToolCallComplete("write", "write", {"path": "file", "content": "[red]plain text[/red]"})
            yield StreamEnd(stop_reason="tool_calls")
        else:
            yield TextDelta("finished")
            yield StreamEnd()


def app_for(monkeypatch, tmp_path):
    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: WriteProvider())
    return CodePulseApp([ProviderConfig("offline", "openai", "unused", "offline")], new_default_registry(tmp_path))


def active_prompt(app) -> InlinePermission:
    prompts = app.query(InlinePermission)
    assert len(prompts) == 1
    return prompts.first()


def prompt_ready(app) -> bool:
    """权限条是否「挂载完成且已填充内容」。

    `InlinePermission.__init__` 起手是空内容，真正的三行文本在 `on_mount` 里
    `_sync_content()` 才写进去。而 `Mount` 消息是在节点进 DOM **之后**才派发的，
    所以「能 query 到」比「能 render 到内容」早一个消息周期——只等前者会在
    `render().plain == ""` 时抢跑（实测 `test_keyboard_permission_answers` 由此偶发失败）。
    """
    prompts = app.query(InlinePermission)
    return len(prompts) == 1 and bool(prompts.first().render().plain)


@pytest.mark.parametrize("key,exists", [("1", True), ("escape", False), ("down", True)])
def test_keyboard_permission_answers(monkeypatch, tmp_path, key, exists):
    async def check():
        app = app_for(monkeypatch, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("write a file")
            await pilot.press("enter")
            assert await settle(pilot, lambda: prompt_ready(app)), "权限确认条未出现"
            prompt = active_prompt(app)
            assert "路径：file" in prompt.render().plain
            await pilot.press(key)
            if key == "down":
                assert prompt.highlighted == 1
                await pilot.press("down")
                assert prompt.highlighted == 2
                await pilot.press("enter")
            assert await settle(pilot, lambda: app.stream_task is None), "确认后这一轮没有收尾"
            assert not app.query(InlinePermission), "确认条答完应从对话中移除"
            assert len(app.screen_stack) == 1
            assert app.stream_task is None
            assert (tmp_path / "file").exists() == exists
            assert app.conversation.history[-1].content == "finished"
            if key == "down":
                assert (tmp_path / ".codepulse/permissions.local.yaml").exists()
    asyncio.run(check())


def test_ctrl_c_closes_pending_prompt_and_keeps_app_running(monkeypatch, tmp_path):
    async def check():
        app = app_for(monkeypatch, tmp_path)
        async with app.run_test(size=(60, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("write a file")
            await pilot.press("enter")
            assert await settle(pilot, lambda: prompt_ready(app)), "权限确认条未出现"
            await pilot.press("ctrl+c")
            assert await settle(pilot, lambda: app.stream_task is None), "取消后这一轮没有收尾"
            assert not app.query(InlinePermission)
            assert len(app.screen_stack) == 1
            assert app.stream_task is None
            assert not (tmp_path / "file").exists()
            result = app.conversation.messages()[-2].tool_results[0]
            assert json.loads(result.content)["code"] == "cancelled"
            await pilot.press("left")
            assert isinstance(app.screen, SettingsScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1
    asyncio.run(check())


def saved_default_mode(app) -> str:
    """The user-level default, not the project ``settings.yaml``."""
    data = yaml.safe_load(
        (app.permission_engine.rules.user_dir / "permissions.yaml").read_text(encoding="utf-8")
    )
    return data["defaultMode"]


def test_mode_shortcuts_settings_and_plan_commands_stay_in_sync(monkeypatch, tmp_path):
    async def check():
        app = app_for(monkeypatch, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("shift+tab")
            assert app.permission_engine.mode == app.preferences.permission_mode == "acceptEdits"
            await pilot.press("shift+tab")
            assert app.plan_mode and app.permission_engine.mode == "plan"
            # Switching into bypassPermissions now requires explicit confirmation.
            await pilot.press("shift+tab")
            await pilot.pause()
            assert len(app.screen_stack) == 2
            assert app.permission_engine.mode == "plan"
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            assert app.permission_engine.mode == "plan"
            await pilot.press("shift+tab")
            await pilot.pause()
            await pilot.click("#confirm")
            await pilot.pause()
            assert not app.plan_mode and app.permission_engine.mode == "bypassPermissions"
            input_area = app.query_one("#input", InputArea)
            input_area.load_text("/permission mode default")
            await pilot.press("enter")
            assert app.permission_engine.mode == "default"
            input_area.load_text("/plan")
            await pilot.press("enter")
            assert app.plan_mode and app.permission_engine.mode == "plan"
            input_area.load_text("/do")
            await pilot.press("enter")
            assert await settle(pilot, lambda: prompt_ready(app)), "权限确认条未出现"
            assert app.permission_engine.mode == "default" and not app.plan_mode
            await pilot.press("escape")
            assert await settle(pilot, lambda: app.stream_task is None), "拒绝后这一轮没有收尾"
            assert not app.query(InlinePermission)
            assert saved_default_mode(app) == "default"
            # 项目 settings.yaml 随仓库分发，不能携带权限模式。
            project_settings = yaml.safe_load(Path(app.preferences_path).read_text(encoding="utf-8")) \
                if Path(app.preferences_path).exists() else {}
            assert "permission_mode" not in (project_settings or {})
            await pilot.press("left")
            assert isinstance(app.screen, SettingsScreen)
            app.screen.query_one("#permission-mode", Select).value = "plan"
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            assert app.plan_mode and app.permission_engine.mode == "plan"
            assert saved_default_mode(app) == "plan"
    asyncio.run(check())


def test_outside_path_prompt_marks_and_denies_without_trace(monkeypatch, tmp_path):
    class OutsideGlobProvider:
        name = model = "offline"
        context_window = 100_000

        def __init__(self):
            self.requests = 0

        async def stream(self, conversation, system="", tools=None):
            self.requests += 1
            if self.requests == 1:
                yield ToolCallComplete("g", "find", {"pattern": "*", "path": str(tmp_path.parent / "elsewhere")})
                yield StreamEnd(stop_reason="tool_calls")
            else:
                yield TextDelta("finished")
                yield StreamEnd()

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: OutsideGlobProvider())
        app = CodePulseApp([ProviderConfig("offline", "openai", "unused", "offline")], new_default_registry(tmp_path))
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("search outside")
            await pilot.press("enter")
            assert await settle(pilot, lambda: prompt_ready(app)), "权限确认条未出现"
            prompt = active_prompt(app)
            assert "工作目录之外" in prompt.render().plain
            await pilot.press("4")
            assert await settle(pilot, lambda: app.stream_task is None), "拒绝后这一轮没有收尾"
            assert not app.query(InlinePermission)
            assert app.query_one("#log", Transcript).query(".transcript-block")
    asyncio.run(check())


def test_pending_project_policy_is_announced_at_startup(monkeypatch, tmp_path):
    path = tmp_path / ".codepulse" / "permissions.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"rules": [
        {"rule": "run", "effect": "allow"}]}), encoding="utf-8")

    async def check():
        app = app_for(monkeypatch, tmp_path)
        async with app.run_test(size=(100, 28)) as pilot:
            await settle(pilot, lambda: "权限配置尚未确认" in app.export_screenshot())
            screen = app.export_screenshot()
            assert "权限配置尚未确认" in screen
    asyncio.run(check())
