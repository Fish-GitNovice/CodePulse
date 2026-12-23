"""Process rows with line stats, completion, and workspace change actions."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat import desktop_chat
from codepulse.desktop.workspace import desktop_diff
from codepulse.desktop import desktop_glass
from codepulse.agent import Event, ToolPhase, ToolEvent
from codepulse.desktop.desktop_events import AssistantMessage, CommandOutput, Failure, Finished, ModelEvent, TaskNotice
from codepulse.tool import Result


class IdleThread:
    """Keeps the model worker out of the test (same stub the other suites use)."""

    def __init__(self, *, target, daemon, **kwargs):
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
    drain(window)


def drain(window):
    """The UI consumes events on its scheduled batch/frame callbacks."""
    deadline = time.monotonic() + 2
    while not window.messages.empty() and time.monotonic() < deadline:
        window._drain()
        QApplication.processEvents()
    row = window.transcript.current
    while row is not None and (row.stream.pending() or row.stream.timer.isActive()) and time.monotonic() < deadline:
        QTest.qWait(5)
    QApplication.processEvents()


def edit_event(tool_id="edit-1", path="note.txt", old="旧内容\n", new="旧内容\n新内容\n",
               phase=ToolPhase.END, error=False):
    arguments = {"path": path, "old_string": old, "new_string": new}
    result = Result("已写入", error) if phase == ToolPhase.END else None
    return ToolEvent(tool_id, "edit", arguments, phase, result)


def start_turn(window, monkeypatch, prompt="改一下 note.txt"):
    monkeypatch.setattr(window, "_run_turn", lambda: None)
    window.input.setPlainText(prompt)
    window.send()
    asyncio.run(window.session_controller.flush_checkpoints())
    window.busy = False


@pytest.mark.parametrize("reasoning", ["", "先确认当前模型信息。"])
@pytest.mark.parametrize("source", [
    " 我是 CodePulse，当前运行的底层模型显示为 **gpt-5.6-sol**。",
    "第一段回答。\n\n第二段包含 **加粗** 内容。\n\n第三段仍应保留。",
])
def test_queued_stream_keeps_answer_after_finished(window, monkeypatch, qapp, source, reasoning):
    """Replay whitespace, Markdown and a finish arriving during catch-up."""
    start_turn(window, monkeypatch, "你是什么模型呀")
    window.busy = True
    message = window.transcript.current
    window.messages.put(ModelEvent(Event(text=source[:1])))
    window._drain()
    QTest.qWait(80)
    if reasoning:
        window.messages.put(ModelEvent(Event(thinking=reasoning)))
    halfway = len(source) // 2
    window.messages.put(ModelEvent(Event(text=source[1:halfway])))
    window._drain()
    QTest.qWait(100)
    assert message.body.isVisible() and message.body.toPlainText().strip()
    window.messages.put(ModelEvent(Event(text=source[halfway:])))
    window.conversation.add_assistant(source)
    window.messages.put(Finished())
    drain(window)
    QTest.qWait(350)
    expected = source.replace("**", "").strip()
    actual = message.body.toPlainText().strip()
    assert actual.replace("\n\n", "\n") == expected.replace("\n\n", "\n")
    if reasoning:
        assert message.body.isVisible() and message.activity.summary_toggle.isVisible()
        message.activity.summary_toggle.click()
    assert message.body.isVisible() and message.footer.isVisible()
    assert message.body.verticalScrollBar().value() == 0
    assert message.copy_text().strip() == actual
    assert not message.stream.pending()
    document = message.body.document()
    assert document.documentLayout().blockBoundingRect(document.firstBlock()).height() > 0
    assert document.firstBlock().layout().lineCount() > 0


def test_background_notice_keeps_the_reply_target_and_markdown(window, monkeypatch):
    start_turn(window, monkeypatch, '检查项目')
    window.busy = True
    reply = window.transcript.current
    window.messages.put(ModelEvent(Event(text='先检查项目。')))
    drain(window)
    count = len(window.transcript.messages)
    window.messages.put(TaskNotice('task-1', 'team:review:inspector'))
    window._drain()
    assert window.transcript.current is reply
    assert len(window.transcript.messages) == count
    window.messages.put(ModelEvent(Event(notice='已收到后台结果。')))
    window.messages.put(ModelEvent(Event(text='\n\n### 项目结构\n\n这是 **最终回答**。')))
    window.messages.put(Finished())
    drain(window)
    assert not reply.literal and not reply.activity.running
    assert '###' not in reply.body.toPlainText() and '**' not in reply.body.toPlainText()
    assert '最终回答' in reply.body.toPlainText()
    assert '后台任务' not in reply.body.toPlainText()
    assert '已收到后台结果' not in reply.body.toPlainText()
    assert any(reply.body.document().findBlockByNumber(i).blockFormat().headingLevel() == 3
               for i in range(reply.body.document().blockCount()))
    assert not reply.activity.phase_label._timer.isActive()
    assert all(not message.activity.running for message in window.transcript.messages if message.activity)


def test_needs_input_is_distinct_from_a_completed_reply(window, monkeypatch):
    start_turn(window, monkeypatch, '查天气')
    window.busy = True
    window.messages.put(ModelEvent(Event(text='请提供城市。', done=True,
                                        outcome='needs_input', stop_reason='needs_input')))
    window.messages.put(Finished())
    drain(window)
    window.reference_chrome.sync()
    assert not window.busy
    assert window._turn_outcome == 'needs_input'
    assert '请提供城市' in window.transcript.current.body.toPlainText()


def test_reply_done_stops_generation_before_worker_cleanup(window, monkeypatch):
    start_turn(window, monkeypatch, '你好')
    window.busy = True
    row = window.transcript.current
    answer = '你好！我是 **CodePulse**。有什么需要帮忙的？'
    window.messages.put(ModelEvent(Event(text=answer)))
    drain(window)
    assert row.activity.running and row.activity.phase_label.isHidden()
    assert not row.activity.phase_label._timer.isActive()
    window.conversation.add_assistant(answer)
    window.messages.put(ModelEvent(Event(done=True, outcome='answered', stop_reason='end_turn')))
    drain(window)
    assert window.busy  # 连接仍在清理，不能启动下一轮抢用资源。
    assert not row._generating and not row.activity.running
    assert row.activity.phase_label.isHidden() and not row.activity.phase_label._timer.isActive()
    assert row.footer.isVisible()
    assert 'CodePulse' in row.body.toPlainText()
    elapsed = row.activity.elapsed
    window.messages.put(Finished())
    drain(window)
    assert not window.busy and row.activity.elapsed == elapsed
    assert not row.stream.pending()


def test_text_done_waits_for_confirmation_without_restart_from_typewriter(window, monkeypatch):
    start_turn(window, monkeypatch, '你好')
    window.busy = True
    row = window.transcript.current
    window.messages.put(ModelEvent(Event(text='收到文字但仍需要确认最终状态。'*15)))
    window.messages.put(ModelEvent(Event(text_done=True)))
    drain(window)
    assert row.activity.running and window.busy
    assert row.activity.phase_label.isHidden()
    # 顶部总耗时在运行中照走（计时口径只剩这一份）。
    assert not row.activity.elapsed_label.isHidden()
    assert not row.activity.phase_label._shimmer
    assert not row.activity.phase_label._timer.isActive()
    assert not row.stream.adapter.stopped  # 文字块结束不等于整个 Agent 结束。
    window.messages.put(ModelEvent(Event(text='还有下一段。')))
    drain(window)
    assert not row.activity.phase_label._shimmer and row.activity.phase_label.isHidden()
    window.messages.put(Finished())
    drain(window)


def test_text_done_does_not_skip_subsequent_tools(window, monkeypatch):
    start_turn(window, monkeypatch, '检查项目')
    window.busy = True
    row = window.transcript.current
    window.messages.put(ModelEvent(Event(text='我先查看文件。')))
    window.messages.put(ModelEvent(Event(text_done=True)))
    drain(window)
    feed(window, ToolEvent('read-after-text', 'read', {'path': 'note.txt'}, ToolPhase.START))
    assert row.activity.running and window.busy
    assert row.activity.records['read-after-text'].state == 'start'
    assert '正在执行工具' in row.activity.phase_label.text()
    feed(window, ToolEvent('read-after-text', 'read', {'path': 'note.txt'}, ToolPhase.END, Result('内容')))
    window.messages.put(ModelEvent(Event(text='\n\n已检查。', done=True, outcome='answered')))
    window.messages.put(Finished())
    drain(window)
    assert '已检查' in row.body.toPlainText()
    assert row.activity.records['read-after-text'].state == 'end'


def test_cleanup_failure_after_reply_done_remains_visible(window, monkeypatch):
    start_turn(window, monkeypatch, '你好')
    window.busy = True
    row = window.transcript.current
    window.messages.put(ModelEvent(Event(text='你好！', done=True, outcome='answered')))
    drain(window)
    window.messages.put(Failure('保存会话失败：磁盘不可写'))
    window.messages.put(Finished())
    deadline = time.monotonic() + 2
    while window.busy and time.monotonic() < deadline:
        drain(window)
        QTest.qWait(5)
    assert not window.busy
    assert row.body.toPlainText() == '你好！'
    assert row.failure_card.isVisible()
    assert '保存会话失败' in row.failure_card.details.text()
    assert row.failure_card.details.isVisible()
    assert window._last_error and not row.activity.running


def test_search_process_preserves_query_and_source_count_through_canonical_stream(window, monkeypatch):
    import json
    start_turn(window, monkeypatch, '搜索明天玉林天气')
    window.busy = True
    args = {'query': '玉林 2026-10-19 天气'}
    feed(window, ToolEvent('web-test', 'web_search', args, ToolPhase.START))
    record = window.transcript.current.activity.records['web-test']
    assert record.summary() == args['query']
    payload = json.dumps({'provider': 'Bing Web', 'results': [
        {'title': '玉林天气预报', 'url': 'https://example.com/weather', 'snippet': '来源摘要'}],
        'attempts': [{'provider': '360 Search', 'query': args['query'], 'status': 'irrelevant'},
                     {'provider': 'Bing Web', 'query': args['query'], 'status': 'matched'}]}, ensure_ascii=False)
    feed(window, ToolEvent('web-test', 'web_search', args, ToolPhase.END, Result(payload)))
    assert record.kind.text() == '1 个来源'
    assert '已搜索网页' in record.toggle.text()
    assert '玉林' in record.toggle.accessibleName()
    record.toggle.click()
    assert record.details.isVisible()
    assert 'https://example.com/weather' in record.content.toPlainText()
    assert '结果不相关，已过滤' in record.content.toPlainText()
    assert '找到相关结果' in record.content.toPlainText()
    window.messages.put(Finished())
    drain(window)


def test_live_process_details_are_explicitly_expandable(window, monkeypatch):
    start_turn(window, monkeypatch, '检查项目')
    window.busy = True
    reply = window.transcript.current
    window.messages.put(ModelEvent(Event(thinking='检查目录和说明文件。')))
    feed(window, ToolEvent('team', 'TeamCreate', {'name': 'review'}, ToolPhase.START))
    activity = reply.activity
    record = activity.records['team']
    assert activity.process_content.isVisible()
    assert not record.toggle.isChecked() and record.details.isHidden()
    assert activity.phase_label.isVisible()
    assert activity.summary_toggle.isHidden()
    assert activity.process_content.isVisible()
    assert record.details.isHidden()
    record.toggle.click()
    assert record.details.isVisible()
    feed(window, ToolEvent('team', 'TeamCreate', {}, ToolPhase.END, Result('{"backend":"in-process"}', False)))
    assert record.details.isVisible()  # Respect a deliberate expansion.
    window.messages.put(Finished())
    drain(window)
    assert activity.process_content.isHidden()


def test_async_messages_and_commands_do_not_redirect_an_active_reply(window, monkeypatch):
    start_turn(window, monkeypatch)
    window.busy = True
    reply = window.transcript.current
    window.messages.put(CommandOutput('命令执行结果'))
    window.messages.put(AssistantMessage('额外的 **说明**。'))
    window._drain()
    assert window.transcript.current is reply
    window.messages.put(ModelEvent(Event(text='### 最终结论\n\n回复仍然正常。')))
    window.messages.put(Finished())
    drain(window)
    assert '最终结论' in reply.body.toPlainText() and '###' not in reply.body.toPlainText()
    assert all(not message._generating for message in window.transcript.messages)


def test_team_continuation_uses_no_literal_announcement_row(window, monkeypatch):
    start_turn(window, monkeypatch)
    window.messages.put(Finished())
    drain(window)
    before = len(window.transcript.messages)
    window._resume_turn_for_team('协作成员的检查结果。')
    assert len(window.transcript.messages) == before+1
    assert not window.transcript.current.literal
    assert window.transcript.current.activity.running
    window.messages.put(ModelEvent(Event(text='已整理协作结果。')))
    window.messages.put(Finished())
    drain(window)
    assert not window.transcript.current.activity.running


def test_end_busy_state_stops_orphaned_process_panels(qapp):
    view = desktop_chat.ChatTranscript()
    first = view.start_message('assistant')
    view.start_activity(time.monotonic()-60)
    second = view.start_message('assistant')
    view.start_activity(time.monotonic())
    view.set_busy(False)
    assert not first.activity.running and not second.activity.running
    assert not first.activity.phase_label._timer.isActive()
    view.deleteLater()


# ── 过程行：编辑统计 ──────────────────────────────────────────

def test_edit_row_shows_added_and_removed_lines(window):
    record = desktop_chat.ToolRecord(edit_event(phase=ToolPhase.START), None)
    assert (record.added, record.removed) == (0, 0)      # nothing until it finishes
    record.update_event(edit_event())
    # the row reports the tool's own fragments: 2 new lines replacing 1
    assert (record.added, record.removed) == (2, 1)
    record.toggle.click()
    assert "+2" in record.stats.text() and "-1" in record.stats.text()
    assert "已编辑" in record.toggle.text()


def test_write_row_counts_added_lines(window):
    event = ToolEvent("w1", "write", {"path": "new.txt", "content": "a\nb\nc\n"},
                      ToolPhase.END, Result("ok", False))
    record = desktop_chat.ToolRecord(event, None)
    assert (record.added, record.removed) == (3, 0)
    assert "-0" not in record.stats.text()


def test_read_rows_have_no_stats(window):
    event = ToolEvent("r1", "read", {"path": "note.txt"}, ToolPhase.END, Result("内容", False))
    record = desktop_chat.ToolRecord(event, None)
    assert (record.added, record.removed) == (0, 0)
    assert record.stats.isHidden()


def test_activity_panel_edited_files(window, monkeypatch):
    start_turn(window, monkeypatch)
    feed(window, edit_event(phase=ToolPhase.REQUESTED))
    feed(window, edit_event())
    feed(window, ToolEvent("r1", "read", {"path": "note.txt"}, ToolPhase.END, Result("x", False)))
    activity = window.transcript.activity()
    files = activity.edited_files()
    assert [item[0] for item in files] == ["note.txt"]
    assert files[0][1:] == (2, 1)


# ── 完成后：收起过程，不再显示文件编辑汇总栏 ──────────────────

def _prepare_change(window, tmp_path, *, before="旧内容\n"):
    target = tmp_path / "note.txt"
    target.write_text(before, encoding="utf-8")
    history = window.file_history
    history.track_edit("note.txt")
    return target


def test_turn_finish_collapses_process_without_change_card(window, monkeypatch, tmp_path):
    target = _prepare_change(window, tmp_path)
    start_turn(window, monkeypatch)
    target.write_text('旧内容\n新内容\n', encoding='utf-8')
    feed(window, edit_event(phase=ToolPhase.REQUESTED))
    feed(window, edit_event())
    window.messages.put(("finished",))
    window._drain()

    activity = window.transcript.activity()
    assert activity.process_content.isHidden()            # 过程收起来了
    assert activity.summary_toggle.text().startswith('已完成')
    assert '1次操作' in activity.summary_toggle.accessibleDescription()
    assert '0s' not in activity.summary_toggle.text()
    assert window.transcript.current.summary_card is None
    assert not window.transcript.findChildren(desktop_chat.TurnSummaryCard)
    QApplication.processEvents()
    activity.summary_toggle.click()
    assert not window.transcript.findChildren(desktop_chat.TurnSummaryCard)
    assert target.read_text(encoding="utf-8") == '旧内容\n新内容\n'


def test_no_card_when_nothing_was_edited(window, monkeypatch):
    start_turn(window, monkeypatch, "看一下 note.txt")
    feed(window, ToolEvent("r1", "read", {"path": "note.txt"}, ToolPhase.END, Result("x", False)))
    window.messages.put(("finished",))
    window._drain()
    assert window.transcript.current.summary_card is None


def test_undo_rewinds_to_the_turn_checkpoint(window, monkeypatch, tmp_path):
    target = _prepare_change(window, tmp_path)
    start_turn(window, monkeypatch)
    target.write_text('旧内容\n新内容\n', encoding='utf-8')
    feed(window, edit_event(phase=ToolPhase.REQUESTED))
    feed(window, edit_event())
    window.messages.put(("finished",))
    window._drain()
    calls = []
    monkeypatch.setattr(window, "_rewind_command", lambda arguments: calls.append(arguments))
    window._undo_turn_changes()
    assert calls and calls[0] == str(len(window.file_history.snapshots) - 1)


def test_view_diff_shows_the_change_in_workspace(window, monkeypatch, tmp_path):
    target = _prepare_change(window, tmp_path)
    start_turn(window, monkeypatch)
    target.write_text('旧内容\n新内容\n', encoding='utf-8')
    feed(window, edit_event(phase=ToolPhase.REQUESTED))
    feed(window, edit_event())
    window.messages.put(("finished",))
    window._drain()
    viewers_before = len(window._viewers)
    window._show_turn_diff([('note.txt', 1, 0)])
    QApplication.processEvents()
    assert len(window._viewers) == viewers_before
    workspace = window.file_workspace
    assert workspace.isVisible()
    assert workspace.pages.currentWidget() is workspace.changes_page
    assert workspace.change_source.currentIndex() == 1
    assert workspace.change_list.item(0).text() == 'note.txt'
    assert '+1' in workspace.change_totals.text()
    assert '+新内容' in workspace.diff.toPlainText()


def test_turn_diff_uses_workspace_file_list_and_filter(window, qapp):
    files = [
        ("note.txt", "一\n二\n三\n", "一\n二改\n三\n"),
        ("src/new_module.py", "", "import os\n"),
    ]
    viewer = desktop_diff.show_turn_diff(window, '本轮代码变更', files)
    assert [viewer.change_list.item(i).text() for i in range(viewer.change_list.count())] == [
        "note.txt", "src/new_module.py"]
    assert viewer.change_list.item(1).data(Qt.ItemDataRole.UserRole)[0] == 'A'
    assert viewer.change_rows[0][1:3] == (1, 1)
    assert '+2' in viewer.change_totals.text() and '-1' in viewer.change_totals.text()
    text = viewer.diff.toPlainText()
    assert "-二" in text and "+二改" in text
    viewer.change_list.setCurrentRow(1)
    qapp.processEvents()
    assert '+import os' in viewer.diff.toPlainText()
    # 变更页有自己的筛选框（右键菜单「筛选文件…」显示）；工作区标签页化之后
    # toggle_explorer 打开的是「文件」标签，不再承担变更列表的筛选入口。
    viewer.change_filter.show()
    viewer.change_filter.setText('note')
    qapp.processEvents()
    assert viewer.change_list.item(1).isHidden()
    assert not viewer.change_list.item(0).isHidden()


def test_diff_counts_helper():
    assert desktop_glass._diff_counts("a\nb\n", "a\nc\n") == (1, 1)
    assert desktop_glass._diff_counts("", "a\n") == (1, 0)
    assert desktop_glass._diff_counts("a\n", "a\n") == (0, 0)


# ── 过程区：模型思考流 ────────────────────────────────────────

def test_thinking_streams_into_activity_then_collapses(window, monkeypatch):
    start_turn(window, monkeypatch, "分析一下目录")
    window.messages.put(("event", Event(thinking="先看目录结构")))
    drain(window)
    window.messages.put(("event", Event(thinking="，再读关键文件")))
    drain(window)

    activity = window.transcript.activity()
    assert activity.has_reasoning()
    thought = next(iter(activity._thought_rows.values()))
    assert thought.text == "先看目录结构，再读关键文件"
    assert thought.toggle.isChecked()
    assert thought.browser is not None and thought.browser.toPlainText() == "先看目录结构，再读关键文件"
    assert thought.browser.isVisible()
    assert activity.process_content.isVisible()
    window.messages.put(ModelEvent(Event(text='正文开始。')))
    drain(window)
    assert thought.completed and thought.browser.isHidden()
    assert window.transcript.current.body.isVisible()

    window.messages.put(("finished",))
    window._drain()
    assert activity.process_content.isHidden()         # 完成后：随过程一起收起
    assert activity.summary_toggle.isVisible()
    activity.summary_toggle.click()
    assert activity.activities_toggle.isHidden() and activity.process_content.isVisible()


def test_thinking_ignored_when_preference_off(window, monkeypatch):
    window.show_thinking = False
    start_turn(window, monkeypatch)
    window.messages.put(("event", Event(thinking="不该显示")))
    window._drain()
    assert not window.transcript.activity().has_reasoning()


def test_open_activity_without_reasoning_stays_quiet(window, monkeypatch):
    start_turn(window, monkeypatch)
    feed(window, ToolEvent("r1", "read", {"path": "note.txt"}, ToolPhase.END, Result("x", False)))
    activity = window.transcript.activity()
    assert not activity.has_reasoning() and not activity._thought_rows


def test_reasoning_is_reset_on_stream_retry(window, monkeypatch):
    start_turn(window, monkeypatch, "分析一下")
    window.messages.put(("event", Event(thinking="第一遍思考")))
    drain(window)
    activity = window.transcript.activity()
    assert activity.has_reasoning()

    # 流式重试：Agent 发 reset_text，界面要一并清掉重放前的思考，否则会显示两份
    window.messages.put(("event", Event(reset_text=True)))
    drain(window)
    assert not activity.has_reasoning()

    window.messages.put(("event", Event(thinking="第二遍思考")))
    drain(window)
    text = activity._reasoning
    assert "第一遍思考" not in text and "第二遍思考" in text


# ── 过程区：叙述段落与工具胶囊按发生顺序交错 ──────────────────
#
# 版式参考「正文段落 ↔ 工具胶囊」交错的阅读样式：工具调用前写下的正文封存
# 成过程流里的一段（seal_run），与工具胶囊按发生顺序排列；思考和等待提示
# 始终跟在下方。思考浏览器仍然惰性：没有思考就不建。

def _process_order(panel):
    layout = panel.process_content.layout()
    names = []
    for index in range(layout.count()):
        widget = layout.itemAt(index).widget()
        if widget is None:
            names.append("tools")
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
    assert panel._thought_rows == {} and panel._runs == []
    assert _process_order(panel) == ["tools"]

    panel.tool_event(ToolEvent("t1", "read", {"path": "a"}, ToolPhase.END, Result("ok", False)))
    assert panel._thought_rows == {} and panel._runs == [], \
        "只有工具记录时不该把思考块或叙述段落造出来"


def test_sealed_runs_interleave_with_tool_chips_in_reading_order(qapp):
    panel = desktop_chat.ActivityPanel()
    panel.seal_run("先说明")
    panel.tool_event(ToolEvent("t1", "read", {"path": "a"}, ToolPhase.END, Result("ok", False)))
    panel.seal_run("再说明")
    panel.tool_event(ToolEvent("t2", "run", {"command": "ls"}, ToolPhase.END, Result("ok", False)))

    assert [run["text"] for run in panel._runs] == ["先说明", "再说明"]
    # 过程流里的阅读顺序就是发生顺序：叙述、胶囊、叙述、胶囊。
    assert _flow(panel) == ["run", "record", "run", "record"]
    assert _process_order(panel) == ["tools"]
    # 思考块也只落在它发生的位置（这里是末尾），不再被抬到过程区顶部。
    panel.add_reasoning("后补的思考")
    assert _process_order(panel) == ["tools"]
    assert panel.tools.itemAt(panel.tools.count()-1).widget() is next(iter(panel._thought_rows.values()))


def test_live_turn_keeps_narration_in_process_and_final_answer_outside(window, monkeypatch):
    """叙述与工具按顺序收起，最终回答和全文复制保持可用。"""
    start_turn(window, monkeypatch, "先读再改")
    window.messages.put(("event", Event(text="先看下文件。")))
    window._drain()
    feed(window, ToolEvent("r1", "read", {"path": "note.txt"}, ToolPhase.START))
    window.messages.put(("event", Event(text="再写下新内容。")))
    window._drain()
    feed(window, edit_event(phase=ToolPhase.START))
    window.messages.put(("event", Event(text="改完了。")))
    window._drain()

    activity = window.transcript.activity()
    window.transcript.current.stream.flush()
    assert [run['text'] for run in activity._runs] == ['先看下文件。', '再写下新内容。']
    assert _flow(activity) == ["run", "record", "run", "record"]
    assert window.transcript.current.body.toPlainText() == '改完了。'
    # 完成后整段过程照旧收起，只留"已完成 X"入口。
    window.messages.put(("finished",))
    window._drain()
    assert activity.process_content.isHidden()
    assert window.transcript.current.body.isVisible()
    activity.summary_toggle.click()
    assert window.transcript.current.body.isVisible()
    assert window.transcript.current.body.toPlainText() == '改完了。'
    assert window.transcript.current.copy_text() == '先看下文件。\n\n再写下新内容。\n\n改完了。'
    assert all(run['browser'].isVisible() for run in activity._runs)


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


def test_materialize_history_preserves_original_error_when_activity_is_none(qapp, monkeypatch):
    transcript = desktop_chat.ChatTranscript()
    message = desktop_chat.ChatMessage("assistant", None, transcript.content)
    transcript.messages.append(message)
    transcript.rows.addWidget(message)
    stream = message.stream
    stream.defer_history_details = True
    assert message.activity is None

    def boom(*args, **kwargs):
        raise RuntimeError("boom during flush")

    monkeypatch.setattr(stream, "flush", boom)
    try:
        with pytest.raises(RuntimeError, match="boom during flush"):
            stream.materialize_history()
        assert stream._hydrate_state is None
        assert stream._hydrating is False
    finally:
        transcript.close()


def test_tool_stream_progress_and_silent_text_pause_show_live_indicator(window, monkeypatch):
    start_turn(window, monkeypatch, '创建一个动画页面')
    window.busy = True
    row = window.transcript.current
    activity = row.activity
    window.messages.put(ModelEvent(Event(iteration=1)))
    window.messages.put(ModelEvent(Event(text='准备写入文件。', stream_output_tokens=12, stream_elapsed_ms=400.0, ttft_ms=100.0)))
    drain(window)
    assert activity.phase_label.isHidden()

    # Pure tool-argument progress events (ToolCallDelta before ToolCallStart) revive indicator.
    window.messages.put(ModelEvent(Event(stream_output_tokens=48, stream_elapsed_ms=1200.0, ttft_ms=100.0)))
    drain(window)
    assert not activity.phase_label.isHidden()
    assert '正在生成工具参数' in activity.phase_label.text()

    # Resuming text hides it again.
    window.messages.put(ModelEvent(Event(text='继续说明。', stream_output_tokens=60, stream_elapsed_ms=1500.0, ttft_ms=100.0)))
    drain(window)
    assert activity.phase_label.isHidden()

    # Silent pause after text (e.g., upstream buffers full tool call) surfaces a gentle waiting hint on tick.
    activity._last_stream_activity_mono = time.monotonic() - (activity._STREAM_STALL_HINT_SECONDS + 0.5)
    activity.tick()
    assert not activity.phase_label.isHidden()
    assert '等待模型继续输出' in activity.phase_label.text()

    # Text resuming hides the waiting hint cleanly.
    window.messages.put(ModelEvent(Event(text='收尾。', stream_output_tokens=65, stream_elapsed_ms=5000.0, ttft_ms=100.0)))
    drain(window)
    assert activity.phase_label.isHidden()

    window.messages.put(Finished())
    drain(window)


def test_long_pre_tool_prose_preserves_full_text_on_history_restore(window):
    """普通工具轮超过预览上限的正文在历史恢复封存时不能丢尾，必须保留完整原文与展开按钮。"""
    from codepulse.conversation import Conversation
    from codepulse.history_window import ASSISTANT_PREVIEW_CHARS
    from codepulse.llm import ToolResultBlock, ToolUseBlock
    from codepulse.sessions import save_session

    long_prose = '长分析开头。\n\n' + ('- 分析条目 detail item\n' * 700) + '\n长分析结尾标识。'
    assert len(long_prose) > ASSISTANT_PREVIEW_CHARS
    conv = Conversation()
    conv.add_user('帮我做长分析并执行')
    conv.add_assistant(long_prose, tool_uses=[ToolUseBlock('r1', 'run', {'command': 'echo ok'})])
    conv.add_tool_results([ToolResultBlock('r1', '{"stdout":"ok","exit_code":0}', False)])
    conv.add_assistant('执行完成。')

    sid = 'long-pre-tool-prose'
    save_session(str(window.project), sid, conv)
    window.new_chat()
    window._open_session_by_id(sid)
    QApplication.processEvents()

    row = window.transcript.messages[-1]
    assert row.activity is not None
    assert '长分析开头' in row.activity.sealed_text()
    assert '长分析结尾标识' in row.activity.sealed_text()
    assert '执行完成' in row.body.toPlainText()
    row.activity.ensure_history_details()
    QApplication.processEvents()
    assert '长分析开头' in row.activity.sealed_text()
    assert '长分析结尾标识' in row.activity.sealed_text()
    assert any(run['button'] is not None for run in row.activity._runs)
    assert '执行完成' in row.body.toPlainText()


def test_hydrating_blocked_cold_history_preserves_incomplete_outcome(window):
    """展开冷历史里「未完成」回合的过程区后，状态抬头必须继续保持「未完成」。"""
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolResultBlock, ToolUseBlock
    from codepulse.sessions import save_session

    conv = Conversation()
    conv.add_user('先做第一步')
    conv.add_assistant('尝试执行。', tool_uses=[ToolUseBlock('b0', 'run', {'command': 'echo fail'})])
    conv.add_tool_results([ToolResultBlock('b0', '{"stdout":"","exit_code":1}', True)])
    conv.add_assistant('任务受阻，未完成。', turn_status='blocked')
    # 追加足够多后续轮次，确保第一轮落入 defer_before 冷历史区。
    for idx in range(10):
        conv.add_user(f'后续问题 {idx}')
        conv.add_assistant(f'后续回复 {idx}', tool_uses=[ToolUseBlock(f's-{idx}', 'run', {'command': 'echo ok'})])
        conv.add_tool_results([ToolResultBlock(f's-{idx}', '{"stdout":"ok","exit_code":0}', False)])
        conv.add_assistant(f'已完成 {idx}。')

    sid = 'blocked-cold-hydration'
    save_session(str(window.project), sid, conv)
    window.new_chat()
    window._open_session_by_id(sid)
    QApplication.processEvents()

    first_assistant = next(m for m in window.transcript.messages if m.role == 'assistant')
    assert first_assistant.activity is not None
    assert first_assistant.activity._deferred_stream is not None
    assert first_assistant.activity._outcome == '未完成'

    first_assistant.activity.ensure_history_details()
    QApplication.processEvents()
    assert first_assistant.activity._outcome == '未完成'
    assert first_assistant.activity.summary_toggle.text().startswith('未完成')


def test_quiet_tools_keep_final_prose_visible_in_body(window, monkeypatch):
    """deliver / open_preview / browser(close) 不得把前置正文封进过程区；browser(open) 仍照常封存。"""
    from codepulse.desktop.chat.desktop_stream import is_non_sealing_tool
    from codepulse.tool import Result

    assert is_non_sealing_tool('deliver', {'path': 'a.html'})
    assert is_non_sealing_tool('open_preview', {'path': 'a.html'})
    assert is_non_sealing_tool('browser', {'action': 'close'})
    assert not is_non_sealing_tool('browser', {'action': 'open', 'url': 'https://example.com'})

    for name, args, text in (
        ('deliver', {'path': 'index.html'}, '网页已完成交付，主要功能如下。'),
        ('open_preview', {'path': 'index.html'}, '已生成页面，可在右侧预览。'),
        ('browser', {'action': 'close'}, '浏览器核验已完成，结果正常。'),
    ):
        start_turn(window, monkeypatch, f'测试 {name}')
        window.busy = True
        row = window.transcript.current
        window.messages.put(ModelEvent(Event(text=text)))
        window.messages.put(ModelEvent(Event(tool=ToolEvent(f'{name}-1', name, args, ToolPhase.REQUESTED))))
        window.messages.put(ModelEvent(Event(tool=ToolEvent(f'{name}-1', name, args, ToolPhase.END, Result('ok', False, 'ok')))))
        window.messages.put(ModelEvent(Event(done=True, outcome='answered', stop_reason='end_turn')))
        window.messages.put(Finished())
        drain(window)
        assert row.body.isVisible(), f'{name} 不应隐藏前置正文'
        assert text in row.body.toPlainText(), f'{name} 前置正文应保留在正文区'
        assert text not in row.activity.sealed_text(), f'{name} 前置正文不应封进过程区'


def test_mid_turn_reset_text_preserves_earlier_tool_stream_state(window, monkeypatch):
    """工具已执行后收到 reset_text 重试时，只丢弃未封存的新正文，不清空既有工具流状态。"""
    from codepulse.tool import Result

    start_turn(window, monkeypatch, '跑命令并重试')
    window.busy = True
    row = window.transcript.current
    window.messages.put(ModelEvent(Event(iteration=1)))
    window.messages.put(ModelEvent(Event(text='先查一下环境。')))
    window.messages.put(ModelEvent(Event(tool=ToolEvent('cmd-1', 'run', {'command': 'echo ok'}, ToolPhase.REQUESTED))))
    window.messages.put(ModelEvent(Event(tool=ToolEvent('cmd-1', 'run', {'command': 'echo ok'}, ToolPhase.END, Result('ok', False, 'ok')))))
    window.messages.put(ModelEvent(Event(iteration=2)))
    window.messages.put(ModelEvent(Event(text='<tool_call>broken</tool_call>')))
    drain(window)
    window.messages.put(ModelEvent(Event(reset_text=True)))
    window.messages.put(ModelEvent(Event(text='重试后的正式回复。')))
    window.messages.put(ModelEvent(Event(done=True, outcome='answered', stop_reason='end_turn')))
    window.messages.put(Finished())
    drain(window)

    assert 'cmd-1' in row.stream.native_tools
    assert any(b.kind == 'tool' and b.id == 'cmd-1' for b in row.stream.state.blocks)
    assert '先查一下环境' in row.activity.sealed_text()
    assert 'broken' not in row.body.toPlainText()
    assert not any('broken' in b.buf for b in row.stream.state.blocks if b.kind == 'text')
    assert '重试后的正式回复' in row.body.toPlainText()


def test_is_blank_treats_sealed_prose_as_non_blank(window, monkeypatch):
    """仅包含过程封存正文、无工具记录的消息行不应被 is_blank() 判成空壳。"""
    start_turn(window, monkeypatch, '测试空壳判断')
    row = window.transcript.current
    row.add_activity().seal_run('这段封存说明必须保留。')
    assert row.activity.has_sealed_text()
    assert not row.is_blank()
    window.messages.put(Finished())
    drain(window)


def test_partial_outcome_and_repair_retry_notice_stay_separate_from_body(window, monkeypatch):
    """partial 应显示「部分完成」，补验收提示应进入过程区旁注而非粘连在正式正文里（含旧会话兼容）。"""
    from codepulse.conversation import Conversation
    from codepulse.sessions import save_session

    start_turn(window, monkeypatch, '修一个交互问题')
    window.busy = True
    row = window.transcript.current
    window.messages.put(ModelEvent(Event(iteration=1)))
    window.messages.put(ModelEvent(Event(reset_text=True)))
    window.messages.put(ModelEvent(Event(notice='正在补充交互成品验收：测试截图缺失。', notice_kind='repair_retry')))
    window.messages.put(ModelEvent(Event(commit=True)))
    window.messages.put(ModelEvent(Event(text='已经修了。')))
    window.messages.put(ModelEvent(Event(done=True, outcome='answered', task_status='partial', stop_reason='stop')))
    window.messages.put(Finished())
    drain(window)

    assert row.activity._outcome == '部分完成'
    assert '已经修了。' in row.body.toPlainText()
    assert '正在补充交互成品验收' not in row.body.toPlainText()
    assert any('正在补充交互成品验收' in text for text in row.activity.notices.values())

    # 旧会话回放兼容：无 repair_retry 标记的历史占位语也不得拼进正式正文。
    conv = Conversation()
    conv.add_user('帮我修复了吗？')
    conv.add_assistant('正在补充交互成品验收：本次测试截图已改变或缺失，需要重新运行测试并查看最新截图。')
    conv.add_assistant(
        '已经修了。',
        turn_status='answered',
        completion_report={'status': 'partial', 'ui_quality': {'status': 'partial', 'missing': ['截图缺失']}},
    )
    sid = 'partial-repair-compat'
    save_session(str(window.project), sid, conv)
    window.new_chat()
    window._open_session_by_id(sid)
    QApplication.processEvents()

    restored = next(m for m in window.transcript.messages if m.role == 'assistant')
    assert restored.activity._outcome == '部分完成'
    assert '已经修了。' in restored.body.toPlainText()
    assert '正在补充交互成品验收' not in restored.body.toPlainText()
    assert any('正在补充交互成品验收' in text for text in restored.activity.notices.values())




