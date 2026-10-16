"""Process rows with line stats, and the post-turn change summary card."""
from __future__ import annotations

import queue
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from codepulse import desktop_chat, desktop_diff, desktop_glass
from codepulse.agent import Event, Phase, ToolEvent
from codepulse.tool import Result


class IdleThread:
    """Keeps the model worker out of the test (same stub the other suites use)."""

    def __init__(self, *, target, daemon):
        pass

    def start(self):
        pass


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model",
                                 protocol="openai", context_window=200_000)]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.show()
    qapp.processEvents()
    QTest.qWait(40)
    yield client
    client.close()
    client.deleteLater()
    # 立刻冲刷延迟删除，避免窗口在后续用例里被异步析构（偶发崩溃）。
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def feed(window, tool_event):
    window.messages.put(("event", Event(tool=tool_event)))
    window._drain()


def edit_event(tool_id="edit-1", path="note.txt", old="旧内容\n", new="旧内容\n新内容\n",
               phase=Phase.END, error=False):
    arguments = {"path": path, "old_string": old, "new_string": new}
    result = Result("已写入", error) if phase == Phase.END else None
    return ToolEvent(tool_id, "edit_file", arguments, phase, result)


def start_turn(window, monkeypatch, prompt="改一下 note.txt"):
    monkeypatch.setattr(desktop_glass.threading, "Thread", IdleThread)
    window.input.setPlainText(prompt)
    window.send()
    window.busy = False


# ── 过程行：编辑统计 ──────────────────────────────────────────

def test_edit_row_shows_added_and_removed_lines(window):
    record = desktop_chat.ToolRecord(edit_event(phase=Phase.START), None)
    assert (record.added, record.removed) == (0, 0)      # nothing until it finishes
    record.update_event(edit_event())
    # the row reports the tool's own fragments: 2 new lines replacing 1
    assert (record.added, record.removed) == (2, 1)
    assert "+2" in record.stats.text() and "-1" in record.stats.text()
    assert "已编辑" in record.toggle.text()


def test_write_row_counts_added_lines(window):
    event = ToolEvent("w1", "write_file", {"path": "new.txt", "content": "a\nb\nc\n"},
                      Phase.END, Result("ok", False))
    record = desktop_chat.ToolRecord(event, None)
    assert (record.added, record.removed) == (3, 0)
    assert "-0" not in record.stats.text()


def test_read_rows_have_no_stats(window):
    event = ToolEvent("r1", "read_file", {"path": "note.txt"}, Phase.END, Result("内容", False))
    record = desktop_chat.ToolRecord(event, None)
    assert (record.added, record.removed) == (0, 0)
    assert record.stats.isHidden()


def test_activity_panel_edited_files(window, monkeypatch):
    start_turn(window, monkeypatch)
    feed(window, edit_event(phase=Phase.REQUESTED))
    feed(window, edit_event())
    feed(window, ToolEvent("r1", "read_file", {"path": "note.txt"}, Phase.END, Result("x", False)))
    activity = window.transcript.activity()
    files = activity.edited_files()
    assert [item[0] for item in files] == ["note.txt"]
    assert files[0][1:] == (2, 1)


# ── 完成后：收起过程 + 变更汇总卡 ─────────────────────────────

def _prepare_change(window, tmp_path, *, before="旧内容\n", after="旧内容\n新内容\n"):
    target = tmp_path / "note.txt"
    target.write_text(before, encoding="utf-8")
    history = window.file_history
    history.track_edit("note.txt")
    history.make_snapshot([], "改一下 note.txt")
    target.write_text(after, encoding="utf-8")
    return target


def test_turn_finish_collapses_process_and_adds_change_card(window, monkeypatch, tmp_path):
    _prepare_change(window, tmp_path)
    start_turn(window, monkeypatch)
    feed(window, edit_event(phase=Phase.REQUESTED))
    feed(window, edit_event())
    window.messages.put(("finished",))
    window._drain()

    activity = window.transcript.activity()
    assert activity.process_content.isHidden()            # 过程收起来了
    assert activity.summary_toggle.text().startswith("用时")
    card = window.transcript.current.summary_card
    assert card is not None
    assert "已编辑 1 个文件" in card.heading.text()
    assert "+1" in card.stats.text()
    QApplication.processEvents()
    assert card.isVisible() and card.diff_button.isVisible() and card.undo_button.isVisible()


def test_no_card_when_nothing_was_edited(window, monkeypatch):
    start_turn(window, monkeypatch, "看一下 note.txt")
    feed(window, ToolEvent("r1", "read_file", {"path": "note.txt"}, Phase.END, Result("x", False)))
    window.messages.put(("finished",))
    window._drain()
    assert window.transcript.current.summary_card is None


def test_card_undo_rewinds_to_the_turn_checkpoint(window, monkeypatch, tmp_path):
    _prepare_change(window, tmp_path)
    start_turn(window, monkeypatch)
    feed(window, edit_event(phase=Phase.REQUESTED))
    feed(window, edit_event())
    window.messages.put(("finished",))
    window._drain()
    calls = []
    monkeypatch.setattr(window, "_rewind_command", lambda arguments: calls.append(arguments))
    window.transcript.current.summary_card.undo_button.click()
    assert calls and calls[0] == str(len(window.file_history.snapshots) - 1)


def test_card_view_diff_shows_the_change(window, monkeypatch, tmp_path):
    _prepare_change(window, tmp_path)
    start_turn(window, monkeypatch)
    feed(window, edit_event(phase=Phase.REQUESTED))
    feed(window, edit_event())
    window.messages.put(("finished",))
    window._drain()
    viewers_before = len(window._viewers)
    window.transcript.current.summary_card.diff_button.click()
    QApplication.processEvents()
    assert len(window._viewers) == viewers_before + 1
    viewer = window._viewers[-1]
    assert viewer.file_list.item(0).text() == "note.txt"
    assert "+1" in viewer.totals_label.text()
    text = "\n".join(widget.toPlainText() for widget in viewer.findChildren(desktop_glass.ChatPlainTextEdit))
    assert "+新内容" in text
    viewer.close()


def test_diff_viewer_lists_files_with_badges_and_switches(qapp):
    files = [
        ("note.txt", "一\n二\n三\n", "一\n二改\n三\n"),
        ("src/new_module.py", "", "import os\n"),
    ]
    viewer = desktop_diff.TurnDiffViewer(None, "本轮代码变更", files)
    assert [viewer.file_list.item(i).text() for i in range(viewer.file_list.count())] == [
        "note.txt", "src/new_module.py"]
    assert viewer.file_list.item(1).data(Qt.ItemDataRole.UserRole)[0] == "A"
    assert viewer.rows[0][3] == "M" and viewer.rows[1][3] == "A"
    assert "+2" in viewer.totals_label.text() and "-1" in viewer.totals_label.text()
    text = viewer.body.toPlainText()
    assert "-二" in text and "+二改" in text
    viewer.file_list.setCurrentRow(1)
    qapp.processEvents()
    assert "+import os" in viewer.body.toPlainText()
    viewer.filter.setText("note")
    qapp.processEvents()
    assert viewer.file_list.item(1).isHidden()
    assert not viewer.file_list.item(0).isHidden()
    viewer.close()


def test_diff_counts_helper():
    assert desktop_glass._diff_counts("a\nb\n", "a\nc\n") == (1, 1)
    assert desktop_glass._diff_counts("", "a\n") == (1, 0)
    assert desktop_glass._diff_counts("a\n", "a\n") == (0, 0)


# ── 过程区：模型思考流 ────────────────────────────────────────

def test_thinking_streams_into_activity_then_collapses(window, monkeypatch):
    start_turn(window, monkeypatch, "分析一下目录")
    window.messages.put(("event", Event(thinking="先看目录结构")))
    window._drain()
    window.messages.put(("event", Event(thinking="，再读关键文件")))
    window._drain()

    activity = window.transcript.activity()
    assert activity.has_reasoning()
    assert "先看目录结构，再读关键文件" in activity.reasoning.toPlainText()
    assert not activity.reasoning.isHidden()          # 处理中：思考可见
    assert not activity.process_content.isHidden()

    window.messages.put(("finished",))
    window._drain()
    assert activity.process_content.isHidden()         # 完成后：随过程一起收起
    assert activity.summary_toggle.text().startswith("用时")


def test_thinking_ignored_when_preference_off(window, monkeypatch):
    window.show_thinking = False
    start_turn(window, monkeypatch)
    window.messages.put(("event", Event(thinking="不该显示")))
    window._drain()
    assert not window.transcript.activity().has_reasoning()


def test_open_activity_without_reasoning_stays_quiet(window, monkeypatch):
    start_turn(window, monkeypatch)
    feed(window, ToolEvent("r1", "read_file", {"path": "note.txt"}, Phase.END, Result("x", False)))
    activity = window.transcript.activity()
    assert not activity.has_reasoning() and activity.reasoning.isHidden()


def test_reasoning_is_reset_on_stream_retry(window, monkeypatch):
    start_turn(window, monkeypatch, "分析一下")
    window.messages.put(("event", Event(thinking="第一遍思考")))
    window._drain()
    activity = window.transcript.activity()
    assert activity.has_reasoning()

    # 流式重试：Agent 发 reset_text，界面要一并清掉重放前的思考，否则会显示两份
    window.messages.put(("event", Event(reset_text=True)))
    window._drain()
    assert not activity.has_reasoning()

    window.messages.put(("event", Event(thinking="第二遍思考")))
    window._drain()
    text = activity.reasoning.toPlainText()
    assert "第一遍思考" not in text and "第二遍思考" in text


# ── 过程区：叙述段落与工具胶囊按发生顺序交错 ──────────────────
#
# 版式参考「正文段落 ↔ 工具胶囊」交错的阅读样式：工具调用前写下的正文封存
# 成过程流里的一段（seal_run），与工具胶囊按发生顺序排列；思考区永远在最
# 上方。思考浏览器仍然惰性：没有思考就不建。

def _process_order(panel):
    layout = panel.process_content.layout()
    names = []
    for index in range(layout.count()):
        widget = layout.itemAt(index).widget()
        if widget is None:
            names.append("tools")
        elif widget is panel.reasoning_label:
            names.append("reasoning_label")
        elif widget is panel._reasoning_browser:
            names.append("reasoning")
        elif widget is panel._reasoning_expand_button:
            names.append("reasoning_button")
        elif widget is panel.phase_label:
            names.append("phase_label")
        else:
            names.append("?")
    return names


def _flow(panel):
    """过程流内的交错顺序：叙述段落记「run」，工具胶囊记「record」。"""
    layout = panel.tools
    items = []
    for index in range(layout.count()):
        widget = layout.itemAt(index).widget()
        if any(widget is run["browser"] for run in panel._runs):
            items.append("run")
        else:
            items.append("record")
    return items


def test_a_quiet_panel_does_not_build_its_heavy_children(qapp):
    panel = desktop_chat.ActivityPanel()
    assert panel._reasoning_browser is None and panel._runs == []
    assert _process_order(panel) == ["reasoning_label", "phase_label", "tools"]

    panel.tool_event(ToolEvent("t1", "read_file", {"path": "a"}, Phase.END, Result("ok", False)))
    assert panel._reasoning_browser is None and panel._runs == [], \
        "只有工具记录时也不该把思考浏览器或叙述段落造出来"


def test_sealed_runs_interleave_with_tool_chips_in_reading_order(qapp):
    panel = desktop_chat.ActivityPanel()
    panel.seal_run("先说明")
    panel.tool_event(ToolEvent("t1", "read_file", {"path": "a"}, Phase.END, Result("ok", False)))
    panel.seal_run("再说明")
    panel.tool_event(ToolEvent("t2", "bash", {"command": "ls"}, Phase.END, Result("ok", False)))

    assert [run["text"] for run in panel._runs] == ["先说明", "再说明"]
    # 过程流里的阅读顺序就是发生顺序：叙述、胶囊、叙述、胶囊。
    assert _flow(panel) == ["run", "record", "run", "record"]
    assert _process_order(panel) == ["reasoning_label", "phase_label", "tools"]
    # 思考区永远压在最上方，即使它比叙述来得晚。
    panel.add_reasoning("后补的思考")
    assert _process_order(panel) == [
        "reasoning_label", "reasoning", "reasoning_button", "phase_label", "tools"]


def test_live_turn_interleaves_narration_and_tool_chips(window, monkeypatch):
    """流式正文遇到工具调用就封存成一段，与胶囊交替着往下长。"""
    start_turn(window, monkeypatch, "先读再改")
    window.messages.put(("event", Event(text="先看下文件。")))
    window._drain()
    feed(window, ToolEvent("r1", "read_file", {"path": "note.txt"}, Phase.START))
    window.messages.put(("event", Event(text="再写下新内容。")))
    window._drain()
    feed(window, edit_event(phase=Phase.START))
    window.messages.put(("event", Event(text="改完了。")))
    window._drain()

    activity = window.transcript.activity()
    assert [run["text"] for run in activity._runs] == ["先看下文件。", "再写下新内容。"]
    assert _flow(activity) == ["run", "record", "run", "record"]
    # 最后一段还没有工具来封存，留在正文里（正文就接在过程区下面）。
    assert window.transcript.current.body.toPlainText() == "改完了。"
    # 完成后整段过程照旧收起，只留"用时 X"入口。
    window.messages.put(("finished",))
    window._drain()
    assert activity.process_content.isHidden()


def test_a_restore_batch_owns_the_width_pass(qapp):
    """批量恢复期间 resize 不再逐条重算宽度——收尾会统一算一次。"""
    transcript = desktop_chat.ChatTranscript()
    transcript.show()
    qapp.processEvents()
    message = desktop_chat.ChatMessage("assistant", None, transcript.content)
    transcript.messages.append(message)
    transcript.rows.addWidget(message)

    calls = []
    original = desktop_chat.ChatMessage.set_width
    desktop_chat.ChatMessage.set_width = lambda self, available: calls.append(available)
    try:
        with transcript.restore_batch():
            calls.clear()
            transcript.resize(400, 300)
            assert calls == [], "批次内 resize 不该逐条重算宽度"
        assert calls, "批次收尾仍要算一次宽度"
        calls.clear()
        transcript.resize(520, 300)
        assert calls, "批次之外 resize 仍要跟着尺寸重算"
    finally:
        desktop_chat.ChatMessage.set_width = original
        transcript.close()


