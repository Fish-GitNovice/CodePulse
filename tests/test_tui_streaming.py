import asyncio

import pytest
from textual.widgets import Static

from codepulse.config import ProviderConfig
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.tool import new_default_registry
from codepulse.tui.app import InputArea, CodePulseApp
from codepulse.tui.transcript import Transcript

from tui_wait import settle


class ControlledProvider:
    name = "offline"
    model = "test"
    context_window = 10000

    def __init__(self, reply="hello", tool=False):
        self.reply = reply
        self.tool = tool
        self.requests = 0
        self.send_reply = asyncio.Event()
        self.finish = asyncio.Event()

    async def stream(self, conversation, system="", tools=None):
        self.requests += 1
        if self.tool and self.requests == 1:
            yield ToolCallComplete("call1", "glob", {"pattern": "*"})
            yield StreamEnd(stop_reason="tool_calls")
            return
        await self.send_reply.wait()
        yield TextDelta(self.reply)
        await self.finish.wait()
        yield StreamEnd()


def make_app(monkeypatch, provider, tmp_path):
    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda cfg: provider)
    config = ProviderConfig("offline", "openai", "unused", "test")
    return CodePulseApp([config], registry=new_default_registry(tmp_path))


def test_input_history_uses_arrows_and_restores_draft(monkeypatch, tmp_path):
    async def check():
        app = make_app(monkeypatch, ControlledProvider(), tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            input_area = app.query_one("#input", InputArea)
            input_area.remember_submission("first")
            input_area.remember_submission("second")
            input_area.load_text("draft")

            await pilot.press("up")
            assert input_area.text == "second"
            await pilot.press("up")
            assert input_area.text == "first"
            await pilot.press("up")
            assert input_area.text == "first"
            await pilot.press("down")
            assert input_area.text == "second"
            await pilot.press("down")
            assert input_area.text == "draft"
            await pilot.press("down")
            assert input_area.text == "draft"

    asyncio.run(check())


def test_input_history_keeps_multiline_cursor_navigation(monkeypatch, tmp_path):
    async def check():
        app = make_app(monkeypatch, ControlledProvider(), tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            input_area = app.query_one("#input", InputArea)
            input_area.remember_submission("previous")
            input_area.load_text("line one\nline two")
            input_area.move_cursor((1, 0))

            await pilot.press("up")
            assert input_area.text == "line one\nline two"
            assert input_area.cursor_location == (0, 0)

    asyncio.run(check())


@pytest.mark.parametrize("size", [(120, 40), (60, 24)])
def test_waiting_and_final_reply_stay_below_question(monkeypatch, tmp_path, size):
    async def check():
        provider = ControlledProvider()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=size) as pilot:
            input_area = app.query_one("#input", InputArea)
            input_y = input_area.region.y
            status_y = app.query_one("#statusbar", Static).region.y
            input_area.load_text("hello")
            await pilot.press("enter")
            log = app.query_one("#log", Transcript)
            active = app.query_one("#streaming", Static)
            # provider 之前还有一个丢进线程池的 `git status`，它不参与 textual 的
            # 「CPU 空闲」判定，单次 pause() 会在界面还没画出来时就返回。
            assert await settle(
                pilot, lambda: active.display and len(log.query(".transcript-block")) >= 2
            ), "等待态没有渲染出来"
            question = log.query(".transcript-block").last()
            assert log.query(".transcript-block").first().region.y == 0
            assert active.parent is log
            assert active.display
            assert active.region.y == question.region.bottom
            reply_y = active.region.y

            provider.send_reply.set()
            assert await settle(pilot, lambda: app.cur_reply == "hello"), "回复没有到达界面"
            assert active.region.y == reply_y
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
            blocks = list(log.query(".transcript-block"))
            assert blocks[-2].region.y == reply_y
            assert not active.display
            assert input_area.region.y == input_y
            assert app.query_one("#statusbar", Static).region.y == status_y
            assert app.stream_task is None
            assert app.conversation.history[-1].content == "hello"
            await pilot.press("up")
            assert input_area.text == "hello"

    asyncio.run(check())


def test_long_reply_scrolls_with_history_and_respects_manual_scroll(monkeypatch, tmp_path):
    async def check():
        reply = "\n\n".join(f"Paragraph {index}" for index in range(40))
        provider = ControlledProvider(reply)
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("long response")
            await pilot.press("enter")
            provider.send_reply.set()
            log = app.query_one("#log", Transcript)
            active = app.query_one("#streaming", Static)
            assert await settle(
                pilot, lambda: active.region.height > log.region.height and log.scroll_y > 0
            ), "长回复没有渲染出来或没有自动滚到底"
            assert active.region.height > log.region.height
            assert log.scroll_y > 0
            assert log.is_vertical_scroll_end

            log.scroll_home(animate=False, immediate=True)
            await pilot.pause(0.3)
            assert log.scroll_y == 0
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
            assert log.scroll_y == 0
            assert not active.display

    asyncio.run(check())


def test_inflight_follow_does_not_undo_manual_scroll(monkeypatch, tmp_path):
    """已经排队、尚未落地的跟随滚动，不能把用户手动上滚拽回底部。

    回归：`_follow` 用 `call_after_refresh` 排回调，从排队到落地之间用户可能已经上滚。
    若回调无条件 `scroll_end`，`scroll_y` 回到末端会让 `is_vertical_scroll_end` 重新
    变真，之后每次流式更新都继续自动跟随——用户的上滚等于永久失效，而不只是被拽回
    一次。这里不复用真实流式（时序不可控），直接把「排队后立刻上滚」这一步摆出来。
    """

    async def check():
        provider = ControlledProvider("hello")
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            log = app.query_one("#log", Transcript)
            tall = "\n\n".join(f"Paragraph {index}" for index in range(40))
            log.update_stream(tall)
            assert await settle(
                pilot, lambda: log.scroll_y > 0 and log.is_vertical_scroll_end
            ), "内容没有自动滚到底"
            bottom = log.scroll_y

            # 在"仍停在底部"的前提下再排一条跟随回调，然后立刻手动上滚。
            log.update_stream(tall + "\n\nParagraph 40")
            log.scroll_home(animate=False, immediate=True)
            await pilot.pause(0.3)
            assert bottom > 0
            assert log.scroll_y == 0, "在途的跟随滚动把用户拽回了底部"
            assert not log.is_vertical_scroll_end, "上滚后跟随没有被关掉"

    asyncio.run(check())


def test_tool_results_precede_pending_followup_in_same_flow(monkeypatch, tmp_path):
    async def check():
        provider = ControlledProvider(tool=True)
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(120, 40)) as pilot:
            app.query_one("#input", InputArea).load_text("list files")
            await pilot.press("enter")
            assert await settle(pilot, lambda: provider.requests == 2), "两轮请求没有发生"
            assert provider.requests == 2
            log = app.query_one("#log", Transcript)
            blocks = list(log.query(".transcript-block"))
            active = app.query_one("#streaming", Static)
            assert len(blocks) == 4  # Header, question, tool call, tool result.
            assert active.region.y == blocks[-1].region.bottom
            assert active.display
            provider.send_reply.set()
            assert await settle(pilot, lambda: app.cur_reply == "hello"), "回复没有到达界面"
            reply_y = active.region.y
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
            assert list(log.query(".transcript-block"))[-2].region.y == reply_y
            assert app.stream_task is None

    asyncio.run(check())
