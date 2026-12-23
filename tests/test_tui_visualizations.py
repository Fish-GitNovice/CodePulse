"""终端版补齐的桌面端可视化：上下文占用 / 编辑行数 / 回合变更汇总。

这些是「桌面端有、终端里看不到」的部分——桌面的上下文圆环、ToolRecord 的
``+A -D``、回合变更卡，在终端里各有一个等价的可视化落点。
"""

import asyncio

from rich.console import Console
from rich.text import Text
import io

from codepulse.agent import ToolPhase, ToolEvent
from codepulse.config import ProviderConfig
from codepulse.tool import Result, new_default_registry
from codepulse.tui.app import CodePulseApp
from codepulse.tui import view


def _plain(renderable) -> str:
    if isinstance(renderable, Text):
        return renderable.plain
    console = Console(width=140, file=io.StringIO(), no_color=True, legacy_windows=False)
    console.print(renderable)
    return console.file.getvalue()


def test_context_meter_thresholds_and_format():
    assert view.context_meter(0, 0) is None
    assert view.context_meter(50_000, 100_000).plain == "ctx 50% (50K/100K)"
    # 达到自动压缩阈值 → 红；阈值 80% → 琥珀。
    assert view.context_meter(80_000, 100_000, 80_000).style == view.RED
    assert view.context_meter(65_000, 100_000, 80_000).style == view.AMBER
    assert view.context_meter(10_000, 100_000, 80_000).style == view.DIM


def test_target_window_hint_does_not_predict_an_automatic_compaction():
    def render(used):
        return _plain(view.status_bar("model", "provider", context_tokens=used, context_window=1_000_000,
                                      target_window=128_000))

    assert "→ 128K" in render(75_000)
    assert "已达阈值" not in render(75_000)
    assert "→ 128K" in render(180_000)
    assert "已达阈值" not in render(180_000)
    assert "预计压缩" not in render(180_000)


def test_tool_result_summary_shows_line_delta():
    result = Result(content="ok", is_error=False, code="ok")
    text = view.tool_result_summary(result, 1.2, (3, 1)).plain
    assert "+3" in text and "-1" in text and "⏱ 1.2s" in text


def test_turn_change_block_lists_files_and_undo_hint():
    block = view.turn_change_block([("src/a.py", 3, 1), ("src/b.py", 1, 0)]).plain
    assert "已编辑 2 个文件" in block
    assert "+4" in block and "-1" in block
    assert "src/a.py" in block and "src/b.py" in block
    assert "/rewind" in block


class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 100_000
        self._max_output_tokens = 4096


def test_edit_tool_records_delta_and_turn_summary_is_written(tmp_path, monkeypatch):
    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(
            [ProviderConfig("one", "openai", "unused", "model-a")],
            registry=new_default_registry(tmp_path),
            preferences_path=str(tmp_path / "settings.yaml"),
        )
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            tool = ToolEvent(
                tool_id="t1", name="edit",
                arguments={"path": "src/a.py", "old_string": "x", "new_string": "x\ny\nz"},
                phase=ToolPhase.END,
                result=Result(content="ok", is_error=False, code="ok"),
            )
            app.finish_tool(tool)
            await pilot.pause()
            assert app._turn_edits == [("src/a.py", 3, 1)]

            app._end_turn()
            await pilot.pause()
            transcript = "\n".join(_plain(b.content) for b in app.query_one("#log").query(".transcript-block"))
            assert "已编辑 1 个文件" in transcript
            assert "/rewind" in transcript
            assert app._turn_edits == []

    asyncio.run(check())


def test_non_edit_tool_has_no_line_delta(tmp_path, monkeypatch):
    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(
            [ProviderConfig("one", "openai", "unused", "model-a")],
            registry=new_default_registry(tmp_path),
            preferences_path=str(tmp_path / "settings.yaml"),
        )
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            tool = ToolEvent(
                tool_id="t2", name="read", arguments={"path": "src/a.py"},
                phase=ToolPhase.END, result=Result(content="ok", is_error=False, code="ok"),
            )
            app.finish_tool(tool)
            await pilot.pause()
            assert app._turn_edits == []

    asyncio.run(check())


def test_failed_edit_is_not_counted_as_edited(tmp_path, monkeypatch):
    """失败 / 出错的编辑不记账也不显示 +A -D，避免变更汇总虚报。"""
    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(
            [ProviderConfig("one", "openai", "unused", "model-a")],
            registry=new_default_registry(tmp_path),
            preferences_path=str(tmp_path / "settings.yaml"),
        )
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            tool = ToolEvent(
                tool_id="t3", name="edit",
                arguments={"path": "src/a.py", "old_string": "x", "new_string": "x\ny"},
                phase=ToolPhase.END,
                result=Result(content="not found", is_error=True, code="not_found"),
            )
            app.finish_tool(tool)
            await pilot.pause()
            assert app._turn_edits == []
            summary = _plain(app.query_one("#log").query(".transcript-block")[-1].content)
            assert "+2" not in summary
    asyncio.run(check())


def test_failed_edit_is_not_counted_as_edited(tmp_path, monkeypatch):
    """失败 / 出错的编辑不记账也不显示 +A -D，避免变更汇总虚报。"""
    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(
            [ProviderConfig("one", "openai", "unused", "model-a")],
            registry=new_default_registry(tmp_path),
            preferences_path=str(tmp_path / "settings.yaml"),
        )
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            tool = ToolEvent(
                tool_id="t3", name="edit",
                arguments={"path": "src/a.py", "old_string": "x", "new_string": "x\ny"},
                phase=ToolPhase.END,
                result=Result(content="not found", is_error=True, code="not_found"),
            )
            app.finish_tool(tool)
            await pilot.pause()
            assert app._turn_edits == []
            summary = _plain(app.query_one("#log").query(".transcript-block")[-1].content)
            assert "+2" not in summary
    asyncio.run(check())
