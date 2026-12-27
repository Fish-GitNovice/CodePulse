"""The render clock must never throttle, truncate or reorder the agent stream."""

import asyncio
import io
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from rich.console import Console
from textual.widgets import Static

from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.tui import typewriter
from codepulse.tui.app import InputArea
from codepulse.tui.transcript import Transcript
from codepulse.tui.typewriter import TypingReply

from test_tui_streaming import ControlledProvider, make_app
from tui_wait import settle


def plain(renderable):
    output = io.StringIO()
    Console(file=output, width=80, color_system=None).print(renderable)
    return output.getvalue()


def painted_text(app):
    """Read actual terminal paint output, not just the animation's counters."""
    svg = ElementTree.fromstring(app.export_screenshot())
    return "".join("".join(node.itertext()) for node in svg.iter() if node.tag.endswith("}text"))


@pytest.fixture
def clock(monkeypatch):
    current = [0.0]
    monkeypatch.setattr(typewriter, "time", SimpleNamespace(monotonic=lambda: current[0]))
    return current


def test_received_text_is_buffered_then_revealed_in_small_steps(clock):
    reply = TypingReply()
    reply.append("Hello 世界" * 10)
    assert reply.text == "Hello 世界" * 10
    assert reply.visible == 0
    assert reply.advance(1 / 30)
    assert reply.visible == 1
    assert "H▍" in plain(reply)
    assert "Hello" not in plain(reply)
    reply.advance(2 / 30)
    assert reply.visible == 2


def test_network_idle_time_does_not_instantly_reveal_the_next_chunk(clock):
    reply = TypingReply()
    reply.append("Hi")
    reply.advance(0.1)
    assert not reply.pending
    clock[0] = 50.0
    reply.append(" another packet")
    reply.advance(50.01)
    assert reply.visible == 2
    reply.advance(50.06)
    assert 2 < reply.visible < len(reply.text)


@pytest.mark.parametrize("cluster", ["你", "e\u0301", "👩🏽‍💻", "🇨🇳", "\r\n", "✈️"])
def test_visible_boundary_keeps_unicode_characters_together(clock, cluster):
    reply = TypingReply()
    reply.append(cluster + "Z")
    reply.advance(0.029)
    assert reply.text[:reply.visible] == cluster


def test_large_burst_catches_up_without_one_character_per_callback(clock):
    reply = TypingReply()
    reply.append("长" * 120_000)
    reply.sealed = True
    reply.advance(1 / 30)
    assert 1 < reply.visible < len(reply.text)
    for index in range(2, 123):
        reply.advance(index / 30)
    assert reply.finished
    assert not reply.cursor


def test_cursor_blinks_without_changing_text_and_disappears_at_completion(clock):
    reply = TypingReply()
    reply.append("hello")
    reply.advance(0.1)
    reply.advance(0.2)
    assert "▍" in plain(reply)
    assert reply.advance(0.6)
    assert "▍" not in plain(reply)
    assert reply.text == "hello"
    reply.finish()
    assert "▍" not in plain(reply)


def test_markdown_is_only_parsed_once_after_animation(clock, monkeypatch):
    calls = []
    original = typewriter.assistant_block

    def render(text):
        calls.append(text)
        return original(text)

    monkeypatch.setattr(typewriter, "assistant_block", render)
    reply = TypingReply()
    reply.append("**bold**\n```python\nprint('你好')\n```\n[link](https://example.com)")
    reply.advance(0.1)
    assert "**b" in plain(reply)
    assert not calls
    reply.sealed = True
    plain(reply)
    assert not calls, "Sealing must preserve the remaining animation"
    reply.finish()
    rendered = plain(reply)
    assert "**bold**" not in rendered
    assert "print('你好')" in rendered
    assert "▍" not in rendered
    plain(reply)
    assert calls == [reply.text]


def test_long_chinese_reply_wraps_without_hiding_the_end(clock):
    reply = TypingReply()
    reply.append("中文没有空格的连续长段落" * 100 + "最后一句")
    reply.visible = len(reply.text)
    assert "最后一句▍" in plain(reply)
    reply.finish()
    rendered = plain(reply)
    assert "最后一句" in rendered
    assert rendered.count("\n") > 1
    assert "…" not in rendered


def test_burst_animation_continues_after_provider_completion(monkeypatch, tmp_path):
    async def check():
        text = "你好，**流式输出**。\n" * 100
        provider = ControlledProvider(text)
        provider.send_reply.set()
        provider.finish.set()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("burst")
            await pilot.press("enter")
            assert await settle(pilot, lambda: app.stream_task is None)
            log = app.query_one("#log", Transcript)
            reply = log.typing_reply
            assert reply is not None and reply.sealed and reply.pending
            assert app.conversation.history[-1].content == text
            assert log.query_one("#streaming", Static).display
            assert "Writing" in plain(log.query_one("#streaming", Static).content)
            initial = reply.visible
            assert await settle(pilot, lambda: reply.visible > initial)
            assert await settle(pilot, lambda: log.typing_reply is None)
            assert not log.query_one("#streaming", Static).display
            assert reply.finished
            assert "▍" not in plain(reply)
            assert app.cur_reply == ""

    asyncio.run(check())


def test_many_network_chunks_coalesce_without_immediate_repaints(monkeypatch, tmp_path):
    async def check():
        app = make_app(monkeypatch, ControlledProvider(), tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            log = app.query_one("#log", Transcript)
            active = log.query_one("#streaming", Static)
            updates = []
            original = active.update

            def update(*args, **kwargs):
                updates.append(1)
                return original(*args, **kwargs)

            monkeypatch.setattr(active, "update", update)
            for _ in range(500):
                app.append_reply("字")
            assert app.cur_reply == "字" * 500
            assert len(updates) == 1, "Only the first chunk attaches the live renderable"
            reply = log.typing_reply
            assert reply is not None and reply.visible == 0
            assert await settle(pilot, lambda: reply.visible > 0)
            assert len(updates) < 10
            log.reset_typing()
            app.cur_reply = ""
            app.refresh_streaming_view()
            await pilot.pause(0.1)
            assert log.typing_reply is None
            assert "字" not in plain(active.content)

    asyncio.run(check())


def test_tool_handoff_keeps_reply_animating_before_tool_output(monkeypatch, tmp_path):
    class ToolProvider(ControlledProvider):
        async def stream(self, conversation, system="", tools=None):
            self.requests += 1
            if self.requests == 1:
                yield TextDelta("先检查目录。" * 20)
                yield ToolCallComplete("call1", "find", {"pattern": "*"})
                yield StreamEnd(stop_reason="tool_calls")
                return
            await self.finish.wait()
            yield TextDelta("完成")
            yield StreamEnd()

    async def check():
        provider = ToolProvider()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("check files")
            await pilot.press("enter")
            assert await settle(pilot, lambda: provider.requests == 2)
            log = app.query_one("#log", Transcript)
            # 结果行是异步挂进 DOM 的：等它真正落地再数块，否则会读早一个消息周期。
            assert await settle(pilot, lambda: len(list(log.query(".transcript-block"))) == 5)
            assert log.typing_reply is not None and log.typing_reply.pending
            blocks = list(log.query(".transcript-block"))
            assert blocks[2].content.text == "先检查目录。" * 20
            assert not blocks[2].content.finished
            # 工具行显示英文工具名（图标 + 名称 + 摘要 + 状态）。
            assert "find" in plain(blocks[3].content)
            # 成功的工具补一行 ⎿ 摘要：启动提示 / 问题 / 正文 / 工具行 / 结果行。
            assert len(blocks) == 5, "成功的工具该补一行结果摘要"
            from codepulse.tui.typewriter import TypingText
            assert isinstance(blocks[4].content, TypingText), "结果行也要走打字机"
            assert "⎿" in blocks[4].content.content.plain
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None)
            assert await settle(pilot, lambda: not log._animations, timeout=10)

    asyncio.run(check())


def test_error_and_escape_flush_pending_output(monkeypatch, tmp_path):
    class ErrorProvider(ControlledProvider):
        async def stream(self, conversation, system="", tools=None):
            yield TextDelta("部分回答" * 100)
            await self.finish.wait()
            raise RuntimeError("stream failed")

    async def check():
        provider = ErrorProvider()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("fail")
            await pilot.press("enter")
            assert await settle(pilot, lambda: bool(app.cur_reply))
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None)
            log = app.query_one("#log", Transcript)
            assert log.typing_reply is None
            blocks = list(log.query(".transcript-block"))
            assert "部分回答" in plain(blocks[2].content)
            assert "stream failed" in plain(blocks[3].content)

            # Escape also finishes presentation after a fast completed turn.
            app.append_reply("下一个回答" * 100)
            app.refresh_streaming_view()
            app.commit_reply(animate=True)
            log.end_stream()
            reply = log.typing_reply
            assert reply is not None and reply.pending
            await app.action_cancel_turn()
            assert reply.finished
            assert log.typing_reply is None
            assert not log.query_one("#streaming", Static).display

    asyncio.run(check())


def test_cancel_during_stream_keeps_the_full_partial_reply(monkeypatch, tmp_path):
    async def check():
        text = "取消前的完整回复" * 100
        provider = ControlledProvider(text)
        provider.send_reply.set()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("cancel")
            await pilot.press("enter")
            assert await settle(pilot, lambda: app.cur_reply == text)
            log = app.query_one("#log", Transcript)
            assert log.typing_reply is not None and log.typing_reply.pending
            await app.action_cancel_turn()
            assert await settle(pilot, lambda: app.stream_task is None)
            assert log.typing_reply is None
            reply = list(log.query(".transcript-block"))[2].content
            assert isinstance(reply, TypingReply)
            assert reply.text.startswith(text)
            assert reply.finished
            assert "已取消" in plain(reply)
            assert "▍" not in plain(reply)

    asyncio.run(check())


def test_reset_event_discards_the_previous_attempt(monkeypatch, tmp_path):
    from codepulse.agent import Event

    async def check():
        reset, finish = asyncio.Event(), asyncio.Event()
        app = make_app(monkeypatch, ControlledProvider(), tmp_path)

        async def run(agent, *, mode):
            yield Event(text="旧回复" * 100)
            await reset.wait()
            yield Event(reset_text=True)
            yield Event(text="新回复" * 100)
            await finish.wait()
            yield Event(done=True)

        monkeypatch.setattr(app.session_controller, "run", run)
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("reset")
            await pilot.press("enter")
            log = app.query_one("#log", Transcript)
            assert await settle(pilot, lambda: app.cur_reply.startswith("旧回复"))
            previous = log.typing_reply
            reset.set()
            assert await settle(pilot, lambda: app.cur_reply.startswith("新回复"))
            assert log.typing_reply is not previous
            assert log.typing_reply.text == "新回复" * 100
            assert "旧回复" not in plain(log.query_one("#streaming", Static).content)
            finish.set()
            assert await settle(pilot, lambda: app.stream_task is None)
            # Clearing/restoring history must leave no timer updating old blocks.
            log.clear()
            await pilot.pause(0.1)
            assert log.typing_reply is None
            assert not list(log.query(".transcript-block"))

    asyncio.run(check())


def test_completed_reply_animation_respects_manual_scroll(monkeypatch, tmp_path):
    async def check():
        provider = ControlledProvider("\n".join(f"第 {i} 行文字" for i in range(200)))
        provider.send_reply.set()
        provider.finish.set()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("scroll")
            await pilot.press("enter")
            log = app.query_one("#log", Transcript)
            assert await settle(pilot, lambda: app.stream_task is None and log.scroll_y > 0)
            assert log.typing_reply is not None
            log.scroll_home(animate=False, immediate=True)
            assert await settle(pilot, lambda: log.typing_reply is None, timeout=15.0)
            assert log.scroll_y == 0

    asyncio.run(check())


def test_new_submission_finishes_the_previous_animation(monkeypatch, tmp_path):
    async def check():
        provider = ControlledProvider("上一轮回答" * 200)
        provider.send_reply.set()
        provider.finish.set()
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#input", InputArea).load_text("first")
            await pilot.press("enter")
            assert await settle(pilot, lambda: app.stream_task is None)
            log = app.query_one("#log", Transcript)
            previous = log.typing_reply
            assert previous is not None and previous.pending
            provider.send_reply.clear()
            provider.finish.clear()
            app.query_one("#input", InputArea).load_text("second")
            await pilot.press("enter")
            assert previous.finished
            assert log.typing_reply is None
            await app.action_cancel_turn()
            assert await settle(pilot, lambda: app.stream_task is None)

    asyncio.run(check())


def test_wait_spinner_and_live_answer_are_actually_painted_before_stream_end(monkeypatch, tmp_path):
    async def check():
        text = "实时回答 " + "x " * 20 + "REPLYEND"
        provider = ControlledProvider(text)
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(100, 32)) as pilot:
            app.query_one("#input", InputArea).load_text("wait and stream")
            await pilot.press("enter")
            assert await settle(pilot, lambda: "Thinking" in painted_text(app))
            first = painted_text(app)
            await pilot.pause(0.25)
            assert first != painted_text(app), "Waiting feedback must animate without any provider events"
            provider.send_reply.set()
            assert await settle(pilot, lambda: app.cur_reply == text)
            await pilot.pause(0.1)
            assert "REPLYEND" not in painted_text(app)
            assert await settle(pilot, lambda: "REPLYEND" in painted_text(app))
            assert app.stream_task is not None, "The answer must be visible before StreamEnd"
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None)
            assert await settle(pilot, lambda: not app.query_one("#streaming", Static).display)

    asyncio.run(check())


def test_automatic_followup_keeps_previous_output_and_its_own_waiting_status(monkeypatch, tmp_path):
    async def check():
        app = make_app(monkeypatch, ControlledProvider(), tmp_path)
        async with app.run_test(size=(100, 32)) as pilot:
            log = app.query_one("#log", Transcript)
            app.append_reply("上一轮回答" * 200)
            app.commit_reply()
            log.end_stream()
            previous = log.typing_reply
            assert previous is not None and previous.pending
            log.begin_stream()
            app.refresh_streaming_view()
            await pilot.pause(0.15)
            assert previous.pending, "An automatic lead resume must not flush previous text"
            assert "Thinking" in painted_text(app)
            assert "Writing" not in plain(log.query_one("#streaming", Static).content)
            app.append_reply("下一轮回答")
            assert previous in log._animations
            assert log.typing_reply is not previous
            log.finish_typing()

    asyncio.run(check())


def test_burst_reasoning_tool_and_reply_keep_typing_across_handoffs(monkeypatch, tmp_path):
    from dataclasses import replace

    from codepulse.agent import Event, ToolPhase, ToolEvent
    from codepulse.tool import Result
    from codepulse.tui.typewriter import TypingText

    async def check():
        app = make_app(monkeypatch, ControlledProvider(), tmp_path)
        app.preferences = replace(app.preferences, show_thinking=True)

        async def run(agent, *, mode):
            # Deliberately emit an entire tool round without yielding to a timer.
            yield Event(thinking="THINKSTART " + "a " * 12 + "THINKEND")
            yield Event(text="BODYSTART " + "b " * 12 + "BODYEND")
            yield Event(commit=True)
            yield Event(tool=ToolEvent("call", "find", {}, ToolPhase.START))
                        # 用失败结果，因为只有失败的工具才会补一行可打字的结果摘要。
            yield Event(tool=ToolEvent("call", "find", {}, ToolPhase.END,
                                       Result("TOOLSTART c c TOOLEND", True, "execution_error")))
            yield Event(done=True)

        monkeypatch.setattr(app.session_controller, "run", run)
        async with app.run_test(size=(100, 40)) as pilot:
            app.query_one("#input", InputArea).load_text("burst scenario")
            await pilot.press("enter")
            assert await settle(pilot, lambda: app.stream_task is None)
            log = app.query_one("#log", Transcript)
            # 整轮是一次性灌进来的，块要逐个挂载：等齐了再按位置取。
            assert await settle(pilot, lambda: len(list(log.query(".transcript-block"))) >= 6)
            blocks = list(log.query(".transcript-block"))
            reasoning, body, tool = blocks[2].content, blocks[3].content, blocks[5].content
            assert isinstance(reasoning, TypingText) and reasoning.thinking
            assert isinstance(tool, TypingText)
            assert reasoning.pending and body.pending and tool.pending
            assert body.visible == tool.visible == 0
            initial = painted_text(app)
            assert all(marker not in initial for marker in ("THINKEND", "BODYEND", "TOOLEND"))
            assert "Writing" in initial
            assert "Worked" not in initial
            assert await settle(pilot, lambda: "正在分析任务" in painted_text(app))
            assert "BODYEND" not in painted_text(app)
            assert await settle(pilot, lambda: not log._animations, timeout=10)
            final = painted_text(app)
            assert all(marker in final for marker in ("正在分析任务", "BODYEND", "TOOLEND"))
            assert "THINKSTART" not in final and "THINKEND" not in final
            assert not log.query_one("#streaming", Static).display
            assert "▍" not in final
            assert "Worked" in final

    asyncio.run(check())
