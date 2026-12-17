import asyncio
import io
import json

import pytest
from rich.console import Console
from rich.text import Text
from textual.widgets import Static

from codepulse.agent import STREAM_MAX_RETRIES
from codepulse.config import ProviderConfig
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.llm.errors import NetworkError
from codepulse.tool import Result, new_default_registry
from codepulse.tui.app import InputArea, CodePulseApp
from codepulse.tui.transcript import Transcript
from codepulse.tui.view import (
    elapsed_block,
    error_block,
    notice_block,
    stream_meta,
    streaming_view,
    tool_result_summary,
)

from tui_wait import settle


class ControlledProvider:
    name = "offline"
    model = "test"
    context_window = 100_000

    def __init__(self, reply="hello", tool=False):
        self.reply = reply
        self.tool = tool
        self.requests = 0
        self.send_reply = asyncio.Event()
        self.finish = asyncio.Event()

    async def stream(self, conversation, system="", tools=None):
        self.requests += 1
        if self.tool and self.requests == 1:
            yield ToolCallComplete("call1", "find", {"pattern": "*"})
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
                pilot,
                lambda: active.display
                and len(log.query(".transcript-block")) >= 2
                and active.region.y == log.query(".transcript-block").last().region.bottom,
            ), "等待态没有渲染出来"
            question = log.query(".transcript-block").last()
            # 顶栏是固定 chrome，占窗口第 0 行，转录流内容从它下面开始。
            assert log.query(".transcript-block").first().region.y == log.region.y
            assert active.parent is log
            assert active.display
            assert active.region.y == question.region.bottom
            reply_y = active.region.y

            provider.send_reply.set()
            assert await settle(pilot, lambda: app.cur_reply == "hello"), "回复没有到达界面"
            assert active.region.y == reply_y
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
            assert await settle(
                pilot, lambda: list(log.query(".transcript-block"))[-2].region.y == reply_y
            ), "回复没有落在流式时的位置上"
            assert await settle(pilot, lambda: not active.display), "显示动画没有正常收尾"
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
            assert await settle(pilot, lambda: not active.display), "显示动画没有正常收尾"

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
            active = app.query_one("#streaming", Static)
            # 启动提示、问题、工具行、结果摘要——成功的工具补一行 ⎿ 摘要。
            assert len(list(log.query(".transcript-block"))) == 4
            assert await settle(
                pilot, lambda: active.region.y == log.query(".transcript-block").last().region.bottom
            ), "工具结果与流式区没有对齐"
            assert active.display
            tool_result = log.query(".transcript-block").last()
            provider.send_reply.set()
            assert await settle(pilot, lambda: app.cur_reply == "hello"), "回复没有到达界面"
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
            # 工具摘要也在逐步变高，回复应始终接在其下方，而非固定在旧坐标。
            assert await settle(
                pilot, lambda: list(log.query(".transcript-block"))[-2].region.y == tool_result.region.bottom
            ), "回复没有落在流式时的位置上"
            assert app.stream_task is None

    asyncio.run(check())


# ── 流式详情（排查错误用）：轮次 / token / 首字 / 工具耗时 / 错误类名 ──


class FailingProvider:
    """每次都抛 NetworkError：覆盖自动重试提示与最终错误的展示。"""

    name = model = "offline"
    context_window = 100_000

    async def stream(self, request):
        raise NetworkError("拒绝连接")
        yield  # pragma: no cover - 仅为了让它成为异步生成器（provider 协议要求）


def _plain(renderable) -> str:
    """把 Text / Table 统一渲染成纯文本，断言只看内容不看样式。"""
    if isinstance(renderable, Text):
        return renderable.plain
    console = Console(width=140, file=io.StringIO(), no_color=True, legacy_windows=False)
    console.print(renderable)
    return console.file.getvalue()


def _shot_text(app) -> str:
    """截图源码里的空格是 ``&#160;`` 实体，断言前先归一化。"""
    return app.export_screenshot().replace("&#160;", " ")


def _transcript_plain(app) -> str:
    """转录区全部块的纯文本；样式被拆成多个 <text> 节点时用它代替截图断言。"""
    log = app.query_one("#log", Transcript)
    return "\n".join(_plain(block.content) for block in log.query(".transcript-block"))


def test_stream_meta_only_reports_multi_round_loops():
    """token 用量已经在状态栏常驻，思考行只补"第几轮"。"""
    assert stream_meta() == ""
    assert stream_meta(1) == ""
    assert stream_meta(2) == "第 2 轮"


def test_streaming_status_line_appends_the_meta():
    view = streaming_view("", 12, "⠹", meta=stream_meta(2))
    assert _plain(view) == "⠹ Thinking...  12s  第 2 轮"


def test_elapsed_block_carries_first_token_rounds_and_usage():
    text = _plain(elapsed_block(12, first_seconds=1.8, rounds=3, input_tokens=12500, output_tokens=456))
    assert "Worked for 12s" in text
    assert "首字 1.8s" in text
    assert "3 轮" in text
    assert "↑12.5K ↓456" in text


def test_error_block_prefixes_the_exception_class():
    assert _plain(error_block(RuntimeError("boom"))).startswith("✗ [RuntimeError] boom")
    assert _plain(error_block("未知命令：/x")).startswith("✗ 未知命令：/x")


def test_retry_notice_is_amber_context_notices_keep_their_style():
    retry = notice_block("网络连接失败，2 秒后自动重试（第 1/3 次）…", "retry")
    assert isinstance(retry, Text)
    assert _plain(retry).startswith("⟳ 网络连接失败")
    assert any(span.style == "#f8ca34" for span in retry.spans)
    context = _plain(notice_block("已将 2 个大型工具结果保存到会话目录。", "spill"))
    assert "上下文" in context and "大型工具结果保存到会话目录" in context


@pytest.mark.parametrize('code,status,retry,same_turn,hidden', [
    ('file_not_found', 'failed', False, True, False),
    ('file_not_found', 'failed', True, True, True),
    ('file_not_found', 'failed', True, False, False),
    ('file_not_found', 'uncertain', True, True, False),
    ('permission_denied', 'failed', True, True, False),
])
def test_only_recovered_terminal_failures_are_hidden(monkeypatch, tmp_path, code, status, retry, same_turn, hidden):
    from codepulse.agent import ToolPhase, ToolEvent
    from codepulse.llm import ToolUseBlock, ToolResultBlock

    async def check():
        app = make_app(monkeypatch, ControlledProvider(), tmp_path)
        async with app.run_test(size=(90, 30)) as pilot:
            args = {'path': 'check_project_file'}
            result = Result('diagnostic retained', True, code)
            app.show_tool(ToolEvent('failure', 'read', args, ToolPhase.START))
            widget = app._tool_widgets['failure']
            await pilot.pause()
            assert widget.display
            log = app.query_one('#log', Transcript)
            count = len(log.query('.transcript-block'))
            app.finish_tool(ToolEvent('failure', 'read', args, ToolPhase.END, result, status))
            await pilot.pause()
            assert widget.display
            assert len(log.query('.transcript-block')) == count + 1
            detail = app._finished_tool_widgets['failure'][1]
            # 结果行是逐字揭示的 TypingText，取它包着的完整 Text 判文案与颜色。
            notice = detail.content.content if hasattr(detail.content, 'content') else detail.content
            assert detail.display and 'diagnostic retained' in notice.plain
            from codepulse.tui.view import TEXT
            assert notice.style == TEXT
            assert 'failure' not in app.current_tools
            app.conversation.add_user('read the file')
            app.conversation.add_assistant('', tool_uses=[ToolUseBlock('failure', 'read', args)])
            app.conversation.add_tool_results([ToolResultBlock('failure', result.to_content(), True,
                                                              execution_status=status)])
            if retry:
                if not same_turn:
                    app._end_turn()
                    app.conversation.add_user('read again')
                app.show_tool(ToolEvent('retry', 'read', args, ToolPhase.START))
                app.finish_tool(ToolEvent('retry', 'read', args, ToolPhase.END, Result('success'), 'completed'))
                app.conversation.add_assistant('', tool_uses=[ToolUseBlock('retry', 'read', args)])
                app.conversation.add_tool_results([ToolResultBlock('retry', 'success')])
            await pilot.pause()
            assert widget.display == (not hidden) and detail.display == (not hidden)
            restored = '\n'.join(_plain(block) for block in app._history_blocks(0))
            assert ('diagnostic retained' not in restored) == hidden
            original = app.conversation.history[2].tool_results[0]
            assert original.is_error and 'diagnostic retained' in original.content
    asyncio.run(check())


def test_tool_result_summary_parses_bash_json_and_reports_exit_and_duration():
    content = json.dumps({"stdout": "line one\nline two", "stderr": "boom", "exit_code": 1}, ensure_ascii=False)
    text = _plain(tool_result_summary(Result(content, True, "nonzero_exit"), duration=1.23))
    assert "⎿ line one" in text and "⎿ line two" in text
    assert "[stderr]" in text and "⎿ boom" in text
    assert "exit 1" in text and "⏱ 1.2s" in text
    assert '"stdout"' not in text, "JSON 结构不应该糊在界面上"


def test_tool_result_summary_folds_long_error_output_to_head_and_tail():
    lines = [f"line {index}" for index in range(40)]
    text = _plain(tool_result_summary(Result("\n".join(lines), True, "execution_error"), duration=2.0))
    assert "⎿ line 0" in text and "⎿ line 39" in text
    assert "line 20" not in text
    assert "共 40 行，显示首尾" in text
    assert "execution_error" in text


def test_tool_result_summary_keeps_success_output_short():
    lines = [f"line {index}" for index in range(40)]
    text = _plain(tool_result_summary(Result("\n".join(lines)), duration=0.2))
    assert "⎿ line 7" in text and "line 8" not in text
    assert "⏱ 0.2s" in text


def test_turn_details_show_rounds_tool_duration_and_first_token(monkeypatch, tmp_path):
    async def check():
        provider = ControlledProvider(tool=True)
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(120, 40)) as pilot:
            app.query_one("#input", InputArea).load_text("list files")
            await pilot.press("enter")
            assert await settle(pilot, lambda: provider.requests == 2), "两轮请求没有发生"
            streaming = app.query_one("#streaming", Static)
            assert await settle(pilot, lambda: "第 2 轮" in str(streaming.content)), "状态行没有显示轮次"
            # 耗时与状态现在定格在工具行右侧（工具结果行不再重复一次）。
            assert await settle(pilot, lambda: "✓" in _shot_text(app)), "工具行没有显示完成状态"
            provider.send_reply.set()
            assert await settle(pilot, lambda: app.cur_reply == "hello"), "回复没有到达界面"
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
            assert await settle(
                pilot, lambda: "首字" in _shot_text(app) and "2 轮" in _shot_text(app)
            ), "耗时行没有带上轮次与首字详情"

    asyncio.run(check())


def test_retry_notices_and_final_error_carry_details(monkeypatch, tmp_path):
    async def check():
        # 重试退避 = min(2^n, 上限)；把上限压到 10ms，测试不必真等 2 秒。
        monkeypatch.setattr("codepulse.agent.STREAM_RETRY_MAX_DELAY", 0.01)
        app = make_app(monkeypatch, FailingProvider(), tmp_path)
        async with app.run_test(size=(120, 40)) as pilot:
            app.query_one("#input", InputArea).load_text("hello")
            await pilot.press("enter")
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
            assert await settle(
                pilot,
                lambda: "⟳ 网络连接失败" in _transcript_plain(app)
                and f"自动重试（第 1/{STREAM_MAX_RETRIES} 次）" in _transcript_plain(app),
            ), "重试提示没有以琥珀色警告行出现"
            assert await settle(
                pilot,
                lambda: "[NetworkError]" in _transcript_plain(app)
                and "不再重试" in _transcript_plain(app)
                and "已运行" in _transcript_plain(app),
            ), "最终错误没有带类名与诊断行"

    asyncio.run(check())


def test_environment_is_gathered_once_per_turn(monkeypatch, tmp_path):
    """多轮工具循环不重复采集环境：git status 每个回合只跑一次。"""

    async def check():
        from codepulse import agent as agent_module

        calls: list[int] = []
        original = agent_module.gather_environment

        def counting(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr(agent_module, "gather_environment", counting)
        provider = ControlledProvider(tool=True)
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(120, 40)) as pilot:
            app.query_one("#input", InputArea).load_text("list files")
            await pilot.press("enter")
            assert await settle(pilot, lambda: provider.requests == 2), "两轮请求没有发生"
            provider.send_reply.set()
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
            assert len(calls) == 1, f"gather_environment 被调用了 {len(calls)} 次，本轮应只采集一次"

    asyncio.run(check())


def test_completed_tui_turn_keeps_answered_status(monkeypatch, tmp_path):
    """正常完成的 TUI 回合不能因为提前 break 触发 GeneratorExit 而被改标为 cancelled。"""

    async def check():
        provider = ControlledProvider("done reply")
        app = make_app(monkeypatch, provider, tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            app.query_one("#input", InputArea).load_text("hello")
            await pilot.press("enter")
            provider.send_reply.set()
            provider.finish.set()
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
            last = app.conversation.history[-1]
            assert last.role == "assistant"
            assert last.content == "done reply"
            assert last.turn_status == "answered"

    asyncio.run(check())
