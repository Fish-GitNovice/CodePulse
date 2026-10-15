"""会话历史的界面级单测：/history 打开列表、回车恢复并回放转录、清空重置。"""

import asyncio

from codepulse.conversation import Conversation
from codepulse.sessions import save_session
from codepulse.tool import new_default_registry
from codepulse.tui.app import CodePulseApp
from codepulse.tui.history import SessionScreen


class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 10000


def _providers():
    from codepulse.config import ProviderConfig

    return [ProviderConfig("one", "openai", "unused", "model-a")]


def test_resume_session_replays_transcript(monkeypatch, tmp_path):
    """保存一个历史会话后 /history → 回车，转录里应回放出当时的消息。"""
    saved = Conversation()
    saved.add_user("上一段对话的问题")
    saved.add_assistant("上一段对话的回答")
    save_session(str(tmp_path), "s1", saved, title="上一段对话的问题")

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(
            _providers(),
            registry=new_default_registry(tmp_path),
            preferences_path=str(tmp_path / "settings.yaml"),
        )
        app.cwd = str(tmp_path)
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.press("enter")  # 空输入回车不会提交，焦点仍在输入框
            app.query_one("#input").text = "/history"
            await pilot.press("enter")  # InputArea 需要真实按键事件才触发 Submitted
            await pilot.pause()
            assert isinstance(app.screen, SessionScreen)

            # 回车打开第一条（也是唯一一条）会话
            await pilot.press("enter")
            await pilot.pause()

            assert app.session_id == "s1"
            assert app.conversation.messages()[0].content == "上一段对话的问题"
            # 用整屏截图断言用户真实看到的回放内容（assistant 块是 rich Table 包装）
            svg = app.export_screenshot()
            assert "上一段对话的问题" in svg
            assert "上一段对话的回答" in svg
            assert "已恢复会话" in svg

    asyncio.run(check())


def test_clear_conversation_resets_session_identity(monkeypatch, tmp_path):
    """清空会话后 session_id 归零：下一条消息开启全新落盘会话。"""
    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(
            _providers(),
            registry=new_default_registry(tmp_path),
            preferences_path=str(tmp_path / "settings.yaml"),
        )
        app.cwd = str(tmp_path)
        async with app.run_test(size=(90, 28)):
            app.conversation.add_user("something")
            app.session_id = "old"
            app.session_title = "old title"
            app._reset_session_state()
            assert app.session_id is None
            assert app.session_title == ""

    asyncio.run(check())
