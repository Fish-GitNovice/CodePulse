import asyncio

import pytest

from codepulse.config import ProviderConfig
from codepulse.llm import StreamEnd, TextDelta
from codepulse.tool import new_default_registry
from codepulse.tui.app import InputArea, CodePulseApp


class SummaryProvider:
    name = "offline"
    model = "test"
    context_window = 100_000

    def __init__(self, held=False):
        self.requests = []
        self.release = asyncio.Event()
        if not held:
            self.release.set()

    async def stream(self, request):
        self.requests.append(request)
        await self.release.wait()
        yield TextDelta("<summary>保持任务目标，继续实现。</summary>")
        yield StreamEnd()


def make_app(monkeypatch, provider, tmp_path):
    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda cfg: provider)
    return CodePulseApp([ProviderConfig("offline", "openai", "unused", "test")], registry=new_default_registry(tmp_path))


def seed_long_history(app, turns: int = 24) -> None:
    """把历史撑到能真正压小。

    `keep_start()` 至少保住最近 RECENT_TOKEN_MINIMUM（10k token ≈ 35k 字符）一段，
    所以历史短于这个量级时压缩只会前插一条摘要——那正是评审 P1-2 要拒掉的场景。
    """
    for index in range(turns):
        app.conversation.add_user(f"第 {index} 轮指令：" + "任务细节" * 400)
        app.conversation.add_assistant("已处理：" + "产出内容" * 400)


def test_keyboard_compact_is_local_and_saved_without_reply_pollution(monkeypatch, tmp_path):
    async def run():
        provider = SummaryProvider()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(110, 32)) as pilot:
            seed_long_history(app)
            app.context_runtime.auto_compact.consecutive_failures = 3
            app.query_one("#input", InputArea).load_text("/compact")
            await pilot.press("enter")
            await pilot.pause(0.3)
            assert len(provider.requests) == 1 and not provider.requests[0].tools
            assert app.stream_task is None and not app.compacting
            assert app.cur_reply == ""
            assert all(message.content != "/compact" for message in app.conversation.messages())
            assert "已压缩上下文" in app.export_screenshot()
            assert app.context_runtime.auto_compact.consecutive_failures == 0
            assert app.session_id == app.context_runtime.session_id
            assert (tmp_path / ".codepulse" / "sessions" / app.session_id / "conversation.jsonl").exists()
    asyncio.run(run())


def test_manual_compact_refuses_to_grow_a_short_history(monkeypatch, tmp_path):
    """短历史压缩只会前插一条摘要：必须如实报告"未压缩"，不能假称成功（P1-2）。"""
    async def run():
        provider = SummaryProvider()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(110, 32)) as pilot:
            app.conversation.add_user("继续实现")
            app.conversation.add_assistant("已经读取文件")
            original = list(app.conversation.history)
            app.query_one("#input", InputArea).load_text("/compact")
            await pilot.press("enter")
            await pilot.pause(0.3)
            text = app.export_screenshot()
            assert "未压缩" in text and "已压缩上下文" not in text
            # 对话没有被替换（也没有把命令本身写进历史）。
            assert app.conversation.history == original
            assert app.cur_reply == ""
    asyncio.run(run())


def test_cancel_manual_compact_preserves_history_and_runtime_can_reset(monkeypatch, tmp_path):
    async def run():
        provider = SummaryProvider(held=True)
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(110, 32)) as pilot:
            # keep_start 保护最近窗口：没有可压缩旧前缀时 /compact 秒拒，
            # 不再产生可取消的压缩任务。补一段足够大的旧历史（CJK 口径下
            # 每条约 4000+ 单位）让 start > 0，held 摘要挂起后才有压缩中状态。
            for prefix, answer in (("历", "史"), ("记", "录"), ("前", "缀")):
                app.conversation.add_user(f"旧话题 " + prefix * 8000)
                app.conversation.add_assistant(f"旧回答 " + answer * 8000)
            app.conversation.add_user("当前任务")
            original = [item.content for item in app.conversation.history]
            app.query_one("#input", InputArea).load_text("/compact")
            await pilot.press("enter")
            await pilot.pause()
            assert app.compacting
            assert "正在压缩上下文" in app.export_screenshot()
            await pilot.press("escape")
            await pilot.pause()
            assert app.stream_task is None and not app.compacting
            assert [item.content for item in app.conversation.history] == original
            assert "已取消压缩" in app.export_screenshot()
            old = app.context_runtime
            old.recovery.record_file("old", "content")
            app._reset_session_state()
            assert app.context_runtime.session_id != old.session_id
            assert not app.context_runtime.recovery.recent_files()
    asyncio.run(run())


@pytest.mark.parametrize("provider_ready", [True, False])
def test_unknown_slash_command_never_reaches_model(monkeypatch, tmp_path, provider_ready):
    async def run():
        provider = SummaryProvider()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(110, 32)) as pilot:
            if not provider_ready:
                app.provider = None
            app.query_one("#input", InputArea).load_text("/unknown")
            await pilot.press("enter")
            await pilot.pause()
            assert not provider.requests and not app.conversation.history
            assert "未知命令" in app.export_screenshot()
    asyncio.run(run())
