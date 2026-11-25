"""终端里的工具结果行：成功补摘要、旧工具名归一、追问行显示问题。

三件事都只在"回放"或"老会话"里才看得出来，最容易在重构中被悄悄弄丢：

- 成功的工具以前不补结果行（终端里看不到工具到底返回了什么）；
- 历史会话里存着 `read_file` / `bash` / `grep` 这些旧注册名，不归一就丢图标
  和参数摘要（命令、模式全变成空）；
- `ask_user` 的摘要落到兜底的"路径"分支上，永远显示空字符串。
"""
from __future__ import annotations

import asyncio

import pytest
from rich.console import Console
import io

from codepulse.agent import ToolPhase, ToolEvent
from codepulse.config import ProviderConfig
from codepulse.llm import ToolResultBlock, ToolUseBlock
from codepulse.tool import Result, new_default_registry
from codepulse.tui import view
from codepulse.tui.app import CodePulseApp


def _plain(renderable) -> str:
    from rich.text import Text
    if isinstance(renderable, Text):
        return renderable.plain
    console = Console(width=140, file=io.StringIO(), no_color=True, legacy_windows=False)
    console.print(renderable)
    return console.file.getvalue()


def _unwrapped(renderable):
    """结果行走打字机（TypingText），取出它包着的那份完整 Text。

    实时路径的结果行是逐字揭示的，`_plain` 只读得到当前可见的前缀；断言
    内容时看包着的原 Text，断言动画时另找 ``test_tui_typewriter``。
    """
    from codepulse.tui.typewriter import TypingText
    return renderable.content if isinstance(renderable, TypingText) else renderable


class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 100_000
        self._max_output_tokens = 4096


def _app(tmp_path, monkeypatch) -> CodePulseApp:
    monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
    return CodePulseApp(
        [ProviderConfig("one", "openai", "unused", "model-a")],
        registry=new_default_registry(tmp_path),
        preferences_path=str(tmp_path / "settings.yaml"),
    )


# ── 视图层 ────────────────────────────────────────────────

def test_ask_user_line_shows_the_question_not_a_path():
    line = _plain(view.tool_line("ask_user", {
        "question": "用哪个工作区？",
        "missing_information": "目标目录",
        "reason": "两个同名项目",
    }, width=120))
    assert "用哪个工作区？" in line
    assert view.tool_summary("ask_user", {"question": "用哪个工作区？"}) == "用哪个工作区？"
    # 只有 missing_information 时也要有话说，不能是空摘要。
    assert view.tool_summary("ask_user", {"missing_information": "目标目录"}) == "目标目录"
    assert view.tool_summary("ask_user", {"questions": [{"question": "用哪个分支？"}]}) == "用哪个分支？"


@pytest.mark.parametrize("legacy,canonical,arguments,expected", [
    ("bash", "run", {"command": "git status --short"}, "git status --short"),
    ("grep", "search", {"pattern": "TODO"}, "TODO"),
    ("glob", "find", {"pattern": "*.py"}, "*.py"),
    ("read_file", "read", {"file_path": "src/a.py"}, "src/a.py"),
])
def test_legacy_tool_names_keep_their_summary(legacy, canonical, arguments, expected):
    assert view.tool_summary(legacy, arguments) == expected
    assert view.tool_summary(canonical, arguments) == expected


def test_legacy_tool_names_keep_their_icon():
    legacy = _plain(view.tool_line("read_file", {"file_path": "src/a.py"}, width=120))
    current = _plain(view.tool_line("read", {"file_path": "src/a.py"}, width=120))
    assert view.TOOL_ICONS["read"] in legacy
    assert legacy == current


# ── 实时路径 ──────────────────────────────────────────────

def test_successful_tool_writes_a_result_summary(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.show_tool(ToolEvent("t1", "run", {"command": "echo hi"}, ToolPhase.START))
            await pilot.pause()
            app.finish_tool(ToolEvent("t1", "run", {"command": "echo hi"}, ToolPhase.END,
                                      Result('{"stdout": "hi", "stderr": "", "exit_code": 0}'), 'completed'))
            await pilot.pause()
            text = _plain(_unwrapped(app.query_one("#log").query(".transcript-block")[-1].content))
            assert "⎿ hi" in text
            # 耗时留在工具行上，结果摘要不再重复一遍。
            assert "⏱" not in text
            assert not app.current_tools

    asyncio.run(check())


def test_failed_tool_keeps_one_bounded_notice(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.show_tool(ToolEvent("t2", "read", {"path": "nope.py"}, ToolPhase.START))
            await pilot.pause()
            app.finish_tool(ToolEvent("t2", "read", {"path": "nope.py"}, ToolPhase.END,
                                      Result("文件不存在", True, "file_not_found"), 'failed'))
            await pilot.pause()
            text = _plain(_unwrapped(app.query_one("#log").query(".transcript-block")[-1].content))
            # file_not_found 属于"可重试"，状态是「未完成」而不是「执行失败」。
            assert text.startswith("  未完成 · ")
            assert "文件不存在" in text
            assert "⎿" not in text

    asyncio.run(check())


# ── 历史回放 ──────────────────────────────────────────────

def test_history_replay_shows_summary_and_normalises_legacy_names(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.conversation.add_user("看看项目")
            app.conversation.add_assistant("", tool_uses=[
                ToolUseBlock("t1", "read_file", {"file_path": "src/a.py"}),
                ToolUseBlock("t2", "bash", {"command": "git status"}),
            ])
            app.conversation.add_tool_results([
                ToolResultBlock("t1", Result("第一行内容").to_content(), False),
                ToolResultBlock("t2", Result('{"stdout": "clean", "stderr": "", "exit_code": 0}').to_content(), False),
            ])
            blocks = "\n".join(_plain(block) for block in app._history_blocks(0))
            assert "▤ read" in blocks, "旧名 read_file 没有归一成 read"
            assert "❯ run" in blocks, "旧名 bash 没有归一成 run"
            assert "git status" in blocks, "命令摘要丢了"
            assert "⎿ 第一行内容" in blocks, "成功结果没有回放"
            assert "⎿ clean" in blocks

    asyncio.run(check())


def test_history_replay_keeps_failure_notice_instead_of_summary(tmp_path, monkeypatch):
    async def check():
        app = _app(tmp_path, monkeypatch)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.conversation.add_user("读一下")
            app.conversation.add_assistant("", tool_uses=[ToolUseBlock("t1", "read", {"path": "nope.py"})])
            app.conversation.add_tool_results([
                ToolResultBlock("t1", Result("文件不存在", True, "file_not_found").to_content(), True),
            ])
            blocks = "\n".join(_plain(block) for block in app._history_blocks(0))
            assert "文件不存在" in blocks
            assert "⎿" not in blocks

    asyncio.run(check())
