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
        assert message.body.isVisible()
        assert message.activity.has_reasoning()
        assert reasoning not in message.copy_text()
        assert message.activity.process_content.isHidden()
        assert not message.activity.summary_toggle.isEnabled()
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
    # 实时时间线流式输出期间不提前展示顶部「已处理」抬头，只在结束/停止后定格显示；内部计数仍照常推进。
    assert row.activity.header.isHidden() and row.activity.elapsed_label.isHidden()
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
    assert row.activity.phase_label.isHidden()
    assert row.activity.timeline.batches[0].button.text() == '正在执行 1 项操作'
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
    assert record.isHidden()
    window.transcript.activity().timeline.batches[0].button.click()
    record.toggle.click()
    assert record.details.isVisible()
    assert 'https://example.com/weather' in record.content.toPlainText()
    assert '结果不相关，已过滤' in record.content.toPlainText()
    assert '找到相关结果' in record.content.toPlainText()
    window.messages.put(Finished())
    drain(window)


def test_live_disclosure_shows_each_read_while_waiting_for_next_model_step(window, monkeypatch):
    start_turn(window, monkeypatch, '检查 item-0.py、item-1.py、item-2.py、item-3.py 四份文件')
    window.busy = True
    row = window.transcript.current
    activity = row.activity
    for i in range(4):
        path = f'item-{i}.py'
        feed(window, ToolEvent(str(i), 'read', {'path': path}, ToolPhase.START))
        feed(window, ToolEvent(str(i), 'read', {'path': path}, ToolPhase.END, Result(f'file-{i}')))
    activity.begin_waiting(2)
    activity.tick()
    batch, = activity.timeline.batches
    assert activity.header.isHidden() and activity.summary_toggle.isHidden()
    assert activity.elapsed_label.isHidden()
    assert batch.button.text() == '已完成 4 项操作'
    assert activity.timeline.intro is None and batch.button.leading_symbol == 'search'
    assert all(r.isHidden() for r in batch.records)
    QTest.mouseClick(batch.button, Qt.MouseButton.LeftButton)
    QTest.qWait(100)
    assert activity.process_content.isVisible()
    sub, = batch.explore_groups.values()
    assert sub.row.isVisible() and sub.button.text() == '已读取 4 个文件'
    assert all(r.isHidden() for r in batch.records)
    QTest.mouseClick(sub.button, Qt.MouseButton.LeftButton)
    QTest.qWait(100)
    for record in activity.records.values():
        assert record.isVisible() and not record.visibleRegion().isEmpty()
    activity.tick()
    toggle = activity.records['2'].toggle
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton, pos=toggle.interactive_rect().center())
    assert activity.records['2'].details.isVisible()
    assert 'file-2' in activity.records['2'].content.toPlainText()
    feed(window, ToolEvent('next', 'read', {'path': 'next.py'}, ToolPhase.START))
    assert activity.records['next'].isVisible()
    assert activity.records['2'].details.isVisible()
    feed(window, ToolEvent('next', 'read', {'path': 'next.py'}, ToolPhase.END, Result('last')))
    assert batch.button.text() == '已完成 5 项操作'
    assert sub.button.text() == '已读取 5 个文件'
    window.messages.put(ModelEvent(Event(text='已核对四个文件。')))
    drain(window)
    assert '已核对四个文件。' in row.body.toPlainText()
    assert activity.records['2'].details.isVisible()
    QTest.mouseClick(batch.button, Qt.MouseButton.LeftButton)
    assert all(r.isHidden() for r in batch.records) and row.body.isVisible()
    window.messages.put(Finished())
    drain(window)


def test_batch_reveals_live_command_output_and_keeps_the_same_record(window, monkeypatch):
    from PySide6.QtWidgets import QPlainTextEdit
    start_turn(window, monkeypatch, '运行检查')
    window.busy = True
    row = window.transcript.current
    activity = row.activity
    item = {'id': 'cmd', 'type': 'commandExecution', 'command': 'python check.py', 'status': 'inProgress'}

    def send(method, **params):
        row.stream.notification({'method': method, 'params': params})
        row.stream.flush()
        QApplication.processEvents()

    send('item/started', item=item)
    send('item/commandExecution/outputDelta', itemId='cmd', delta='第一步完成\n')
    batch, = activity.timeline.batches
    record, = batch.records
    assert batch.button.text() == '正在执行 1 项操作' and record.isHidden()
    QTest.mouseClick(batch.button, Qt.MouseButton.LeftButton)
    QTest.qWait(80)
    assert record.isVisible() and record.dot._symbol == 'command_line'
    QTest.mouseClick(record.toggle, Qt.MouseButton.LeftButton, pos=record.toggle.interactive_rect().center())

    def visible_output():
        editors = [w for w in record.details.findChildren(QPlainTextEdit) if w.isVisible()]
        return ''.join(editor.toPlainText() for editor in editors)

    assert '第一步完成' in visible_output()
    send('item/commandExecution/outputDelta', itemId='cmd', delta='第二步完成\n')
    QTest.qWait(420)
    assert '第一步完成\n第二步完成' in visible_output()
    send('item/completed', item={**item, 'status': 'completed', 'exitCode': 0,
                                 'aggregatedOutput': '第一步完成\n第二步完成\n'})
    assert batch.button.text() == '已完成 1 项操作'
    assert batch.records == [record] and record.details.isVisible()
    assert visible_output().count('第二步完成') == 1
    window.messages.put(Finished())
    drain(window)


def test_batched_edits_commands_and_public_summary_preserve_order(window, monkeypatch):
    start_turn(window, monkeypatch, '修复 note.txt，再测试')
    window.busy = True
    row = window.transcript.current
    activity = row.activity
    feed(window, edit_event())
    feed(window, edit_event(tool_id='edit-2'))
    feed(window, ToolEvent('a', 'run', {'command': 'python check.py'}, ToolPhase.START))
    row.stream.notification({'method': 'item/reasoning/summaryTextDelta',
                             'params': {'itemId': 'public', 'delta': '正在核对边界条件。'}})
    drain(window)
    feed(window, ToolEvent('b', 'run', {'command': 'git diff'}, ToolPhase.END, Result('diff')))
    batch, = activity.timeline.batches
    assert batch.button.text() == '已完成 3 项操作，正在执行 1 项操作'
    assert batch.button.leading_symbol == 'tool_edit'
    assert not any(r.isVisible() for r in batch.records)
    assert not batch.thoughts[0].isVisible()
    batch.button.click()
    widgets = [activity.tools.itemAt(i).widget() for i in range(activity.tools.count())]
    assert widgets[-5:] == [*batch.records[:3], batch.thoughts[0], batch.records[-1]]
    assert all(w.isVisible() for w in widgets[-5:])
    window.messages.put(ModelEvent(Event(text='文件已更新，接着核对调用处。')))
    drain(window)
    feed(window, ToolEvent('c', 'read', {'path': 'app.py'}, ToolPhase.END, Result('ok')))
    feed(window, ToolEvent('a', 'run', {}, ToolPhase.END, Result('{"exit_code":0}')))
    assert batch.button.text() == '已完成 4 项操作'
    assert batch.button.expanded and not activity.timeline.batches[1].button.expanded
    assert activity.records['a'].isVisible() and activity.records['c'].isHidden()
    assert batch.thoughts[0].isVisible()
    batch.button.click()
    assert not any(w.isVisible() for w in widgets[-5:])
    assert activity._runs[0]['browser'].isVisible()
    window.messages.put(Finished())
    drain(window)


def test_real_compaction_breaks_the_batch_in_place_without_a_duplicate_note(window, monkeypatch):
    from codepulse.compact.manager import CompactEvent

    start_turn(window, monkeypatch, '检查 main.py 和 utils.py')
    window.busy = True
    activity = window.transcript.activity()
    feed(window, ToolEvent('one', 'read', {'path': 'main.py'}, ToolPhase.END, Result('content')))
    for event in [CompactEvent('auto', 'before', 12000), CompactEvent('auto', 'after', 12000, 3000)]:
        window.messages.put(ModelEvent(Event(compact=event)))
        drain(window)
    feed(window, ToolEvent('two', 'read', {'path': 'utils.py'}, ToolPhase.END, Result('content')))
    first, second = activity.timeline.batches
    (marker, detail), = activity.timeline.compactions
    assert activity.tools.indexOf(first.button) < activity.tools.indexOf(marker) < activity.tools.indexOf(second.button)
    assert marker.text() == '上下文已自动压缩' and marker.isVisible() and detail.isHidden()
    assert not any('压缩' in note for note in activity.notices.values())
    marker.click()
    assert detail.isVisible() and '12,000 → 3,000' in detail.text()
    assert not first.button.expanded and not second.button.expanded
    window.messages.put(Finished())
    drain(window)


def test_live_timer_and_item_count_need_no_extra_waiting_caption(window, monkeypatch):
    start_turn(window, monkeypatch, '你好')
    window.busy = True
    activity = window.transcript.activity()
    activity.begin_waiting(1)
    activity.tick()
    drain(window)
    QTest.qWait(100)
    assert activity.header.isHidden() and activity.elapsed_label.isHidden() and activity.summary_toggle.isHidden()
    assert activity.timeline.intro is None and activity.phase_label._shimmer
    assert activity.phase_label.text() == '正在思考' and activity.phase_label.isVisible()
    feed(window, ToolEvent('r', 'read', {'path': 'note.txt'}, ToolPhase.START))
    assert activity.timeline.batches[0].button._shimmer
    assert activity.phase_label.isHidden()
    feed(window, ToolEvent('r', 'read', {'path': 'note.txt'}, ToolPhase.END, Result('内容')))
    assert not activity.timeline.batches[0].button._shimmer
    activity.begin_waiting(2)
    activity.tick()
    assert activity.header.isHidden() and activity.summary_toggle.isHidden()
    assert activity.elapsed_label.isHidden()
    assert activity.timeline.batches[0].button.isVisible()
    assert not activity.phase_label.text() and activity.phase_label.isHidden()
    assert not activity.phase_label._timer.isActive()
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
    assert activity.has_reasoning()
    batch, = activity.timeline.batches
    assert record.isHidden()
    assert batch.thoughts and batch.thoughts[0].isHidden()
    assert batch.button.text().startswith('正在') and '操作详情' not in batch.button.text()
    batch.button.click()
    assert activity.process_content.isVisible()
    assert batch.thoughts[0].isVisible()
    assert not record.toggle.isChecked() and record.details.isHidden()
    assert activity.phase_label.isHidden()
    assert batch.button.isVisible()
    assert activity.process_content.isVisible()
    assert record.details.isHidden()
    record.toggle.click()
    assert record.details.isVisible()
    feed(window, ToolEvent('team', 'TeamCreate', {}, ToolPhase.END, Result('{"backend":"in-process"}', False)))
    assert record.details.isVisible()  # Respect a deliberate expansion.
    window.messages.put(Finished())
    drain(window)
    assert activity.process_content.isHidden() and activity.summary_toggle.isEnabled()
    activity.summary_toggle.click()
    assert batch.button.expanded and record.details.isVisible()
    batch.button.click()
    assert record.isHidden()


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
    batch, = activity.timeline.batches
    assert activity.process_content.isHidden()
    assert activity.summary_toggle.isVisible() and activity.summary_toggle.isEnabled()
    assert activity.summary_toggle.text().startswith('已完成')
    assert '已完成 1 项操作' in batch.button.accessibleName()
    assert '0s' not in activity.summary_toggle.text()
    assert window.transcript.current.summary_card is None
    assert not window.transcript.findChildren(desktop_chat.TurnSummaryCard)
    activity.summary_toggle.click()
    QApplication.processEvents()
    assert activity.process_content.isVisible()
    assert batch.button.isVisible() and batch.records[0].isHidden()
    batch.button.click()
    assert batch.records[0].isVisible()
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
    assert activity.has_reasoning() and len(activity._thought_rows) == 1
    batch, = activity.timeline.batches
    thought, = batch.thoughts
    assert batch.button.isHidden()
    assert thought.isHidden()
    assert thought._suppress_initial
    assert activity.phase_label.isVisible() and activity.phase_label.text() == '正在思考'
    assert activity.phase_label._shimmer
    window.messages.put(ModelEvent(Event(text='正文开始。')))
    drain(window)
    assert thought.completed
    assert batch.button.isHidden() and thought.isHidden()
    assert activity.phase_label.isHidden()
    assert window.transcript.current.body.isVisible()

    window.messages.put(("finished",))
    window._drain()
    assert activity.process_content.isHidden()
    assert window.transcript.current.body.isVisible()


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
    assert activity.has_reasoning() and activity._reasoning == "第一遍思考"

    # 流式重试：Agent 发 reset_text，界面要一并清掉重放前的思考，否则会显示两份
    window.messages.put(("event", Event(reset_text=True)))
    drain(window)
    assert not activity.has_reasoning()

    window.messages.put(("event", Event(thinking="第二遍思考")))
    drain(window)
    assert activity._reasoning == "第二遍思考"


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
        elif panel.timeline and any(widget is b.button for b in panel.timeline.batches):
            items.append("batch")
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
    first, second = activity.timeline.batches
    assert _flow(activity) == ["run", "batch", "record", "run", "batch", "record"]
    assert window.transcript.current.body.toPlainText() == '改完了。'
    window.messages.put(("finished",))
    window._drain()
    assert activity.process_content.isHidden() and activity.summary_toggle.isEnabled()
    assert window.transcript.current.body.isVisible()
    activity.summary_toggle.click()
    assert activity.process_content.isVisible()
    assert first.records[0].isHidden() and second.records[0].isHidden()
    first.button.click()
    assert first.records[0].isVisible() and second.records[0].isHidden()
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
    assert activity.phase_label.text() == '正在思考'
    assert activity.phase_label._shimmer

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


def test_hydrating_blocked_cold_history_preserves_completed_label(window):
    """展开冷历史里 blocked 回合的过程区后，状态抬头继续显示「已完成」。"""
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
    assert first_assistant.activity._outcome == '已完成'

    first_assistant.activity.ensure_history_details()
    QApplication.processEvents()
    assert first_assistant.activity._outcome == '已完成'
    assert first_assistant.activity.summary_toggle.text() == '已完成' or first_assistant.activity.summary_toggle.text().startswith('用时 ')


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
    """顶部栏沿用旧版「已完成」，补验收提示和验收记录仍留在过程区旁注而非粘连正文（含旧会话兼容）。"""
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

    assert row.activity._outcome == '已完成'
    assert '已经修了。' in row.body.toPlainText()
    assert '正在补充交互成品验收' not in row.body.toPlainText()
    assert any('正在补充交互成品验收' in text for text in row.activity.notices.values())
    assert row.activity._notes_button is None
    assert row.activity._notices_label is not None and row.activity._notices_label.isHidden()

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
    assert restored.activity._outcome == '已完成'
    assert '已经修了。' in restored.body.toPlainText()
    assert '正在补充交互成品验收' not in restored.body.toPlainText()
    assert any('正在补充交互成品验收' in text for text in restored.activity.notices.values())


def test_evaluation_prompt_shows_opening_thoughts_and_master_toggle_keeps_answer(window, monkeypatch):
    """评价项目类任务：无模板开场、不显示原始思考块、连续静默批次自然合并，收起后保留真实开场与最终回答。"""
    from codepulse.conversation import Conversation
    from codepulse.desktop.chat.desktop_activity_records import ActivityThought
    from codepulse.desktop.chat.desktop_batches import BatchDisclosure
    from codepulse.llm import ThinkingBlock, ToolUseBlock
    from codepulse.sessions import save_session

    prompt = '评价一下项目'
    conv = Conversation()
    conv.add_user(prompt)
    real_opening = '我先查看 RiskGuard 项目的整体结构和关键文件，再给出评估。'
    for step in range(3):
        conv.add_assistant(
            real_opening if step == 0 else '',
            thinking_blocks=[ThinkingBlock(f'第 {step + 1} 轮思考。')],
            tool_uses=[ToolUseBlock(f'eval-{step}', 'read', {'path': f'mod{step}.py'})],
        )
        conv.add_tool_result(f'eval-{step}', f'content {step}')
    final_answer = '这是最终评价结论。' * 120
    conv.add_assistant(final_answer, thinking_blocks=[ThinkingBlock('第 4 轮综合思考。')])

    sid = 'eval-master-toggle'
    save_session(str(window.project), sid, conv, title=sid)
    window.show_thinking = True
    window.new_chat()
    window._open_session_by_id(sid)
    QApplication.processEvents()

    row = window.transcript.messages[-1]
    activity = row.activity
    assert activity.summary_toggle.isVisible() and activity.summary_toggle.isEnabled()
    assert activity.process_content.isHidden()
    assert activity._collapsed_opening is None or activity._collapsed_opening.isHidden()
    assert activity.isHidden()
    # Layout may split long prose visually. The original answer must stay intact.
    assert row.body.isVisible() and row.plain_text() == final_answer
    rendered = row.body.toPlainText()

    activity.summary_toggle.click()
    QApplication.processEvents()
    assert activity._collapsed_opening is None or activity._collapsed_opening.isHidden()
    deadline = time.monotonic() + 3
    while activity._deferred_stream is not None and time.monotonic() < deadline:
        QTest.qWait(10)
        QApplication.processEvents()
    assert activity._deferred_stream is None
    assert activity.timeline is not None and activity.timeline.intro is None
    assert activity.has_reasoning() and len(activity._thought_rows) == 4
    widgets = [activity.tools.itemAt(i).widget() for i in range(activity.tools.count())]
    batch_buttons = {b.button for b in activity.timeline.batches}
    kinds = [
        'thought' if isinstance(w, ActivityThought)
        else 'batch' if w in batch_buttons
        else 'sub' if isinstance(w, BatchDisclosure)
        else 'run' if any(w is r['browser'] for r in activity._runs)
        else 'item'
        for w in widgets
    ]
    assert 'run' in kinds and activity._runs[0]['text'] == real_opening
    # Round-1 opening thinking stays hidden so the timeline starts directly with opening prose;
    # subsequent reads and interleaved thoughts stay grouped inside the tool batch.
    assert kinds.count('thought') == 4 and kinds.count('batch') == 2
    first_batch, tool_batch = activity.timeline.batches
    assert first_batch.button.isHidden() and first_batch.thoughts[0].isHidden()
    assert first_batch.thoughts[0]._suppress_initial
    assert tool_batch.button.isVisible() and all(t.isHidden() for t in tool_batch.thoughts)
    assert row.body.isVisible() and row.body.toPlainText() == rendered
    assert row.plain_text() == final_answer

    activity.summary_toggle.click()
    QApplication.processEvents()
    assert activity.process_content.isHidden() and row.body.isVisible()
    assert activity._collapsed_opening is None or activity._collapsed_opening.isHidden()
    assert activity.isHidden()
    assert row.body.toPlainText() == rendered and row.plain_text() == final_answer


def test_collapsed_opening_stays_visible_without_completed_execution(window, monkeypatch):
    prompt = '评价一下这个项目'
    real_opening = '我先查看项目结构，再给出评估。'

    def run_case(*, tool_event, stopped=False):
        start_turn(window, monkeypatch, prompt)
        window.busy = True
        row = window.transcript.current
        window.messages.put(ModelEvent(Event(text=real_opening)))
        window.messages.put(ModelEvent(Event(text_done=True)))
        drain(window)
        feed(window, tool_event)
        row.activity.finish(stopped=stopped, elapsed_seconds=12)
        window.busy = False
        QApplication.processEvents()
        return row.activity

    # Case 1: stopped turn without final answer keeps the timeline open on stop,
    # and still keeps the real opening visible if manually collapsed.
    act = run_case(tool_event=ToolEvent('t1', 'read', {'path': 'a.py'}, ToolPhase.END, Result('ok')), stopped=True)
    assert act.process_content.isVisible() and act.summary_toggle.isVisible()
    assert act.summary_toggle.text() == '已停止，用时 12s'
    act.summary_toggle.click()
    QApplication.processEvents()
    assert act.process_content.isHidden()
    assert act._collapsed_opening is not None and act._collapsed_opening.isVisible()
    assert act._collapsed_opening.text() == real_opening

    # Case 2: finished turn with no succeeded tool execution also keeps it visible.
    act2 = run_case(tool_event=ToolEvent('t2', 'run', {'command': 'bad'}, ToolPhase.END, Result('fail', True)))
    assert act2.process_content.isHidden()
    assert act2._collapsed_opening is not None and act2._collapsed_opening.isVisible()
    assert act2._collapsed_opening.text() == real_opening

    # Case 3: completed turn with real succeeded execution hides it when collapsed.
    act3 = run_case(tool_event=ToolEvent('t3', 'read', {'path': 'b.py'}, ToolPhase.END, Result('ok')))
    assert act3.process_content.isHidden()
    assert act3._collapsed_opening is None or act3._collapsed_opening.isHidden()
    assert act3.isHidden()

    # Case 4: blocked turn that executed tools AND produced a final answer body
    # renders neutral elapsed time ('用时 1m 21s') and hides the opening sentence when collapsed.
    start_turn(window, monkeypatch, prompt)
    window.busy = True
    row4 = window.transcript.current
    window.messages.put(ModelEvent(Event(text=real_opening)))
    window.messages.put(ModelEvent(Event(text_done=True)))
    drain(window)
    feed(window, ToolEvent('t4', 'read', {'path': 'c.py'}, ToolPhase.END, Result('ok')))
    window.messages.put(ModelEvent(Event(text='结论：核心实现已核查完毕。')))
    drain(window)
    row4.activity.finish(blocked=True, task_outcome='blocked', elapsed_seconds=81)
    window.busy = False
    QApplication.processEvents()
    assert row4.activity.summary_toggle.text() == '用时 1m 21s'
    assert row4.activity.process_content.isHidden()
    assert row4.activity._collapsed_opening is None or row4.activity._collapsed_opening.isHidden()
    assert row4.activity.isHidden()
    assert row4.body.isVisible() and '结论：核心实现已核查完毕。' in row4.body.toPlainText()


def test_live_process_stays_open_during_prose_and_closes_only_on_turn_finish(window, monkeypatch):
    """Process stream stays open while prose streams mid-turn, and closes only when the turn completely finishes."""
    opening = '我会先实际查看项目结构、代码和配置，再给出有依据的评价。'
    start_turn(window, monkeypatch, '评价一下项目')
    window.busy = True
    row = window.transcript.current
    act = row.activity

    # Opening prose -> tool batch executes and completes.
    window.messages.put(ModelEvent(Event(text=opening)))
    window.messages.put(ModelEvent(Event(text_done=True)))
    drain(window)
    feed(window, ToolEvent('r1', 'read', {'path': 'README.md'}, ToolPhase.START))
    feed(window, ToolEvent('r1', 'read', {'path': 'README.md'}, ToolPhase.END, Result('# Demo')))
    assert act.process_content.isVisible()
    assert act.header.isHidden()

    # Mid-turn prose streams after tools: process stream must NOT collapse prematurely.
    window.messages.put(ModelEvent(Event(text='我继续核查核心实现。')))
    drain(window)
    assert act.running and not act._finished
    assert act.process_content.isVisible() and act.isVisible()
    assert act.header.isHidden() and act.summary_toggle.isHidden()
    assert row.body.isVisible() and '我继续核查核心实现。' in row.body.toPlainText()

    # Subsequent tool batch executes and finishes.
    feed(window, ToolEvent('r2', 'read', {'path': 'app.py'}, ToolPhase.START))
    feed(window, ToolEvent('r2', 'read', {'path': 'app.py'}, ToolPhase.END, Result('print(1)')))
    assert act.process_content.isVisible() and act.header.isHidden()

    # Final answer prose streams BEFORE turn completion: process stream STILL stays open.
    window.messages.put(ModelEvent(Event(text='### 结论\n\n整体工程完整，可以进一步完善测试。')))
    drain(window)
    assert act.running and not act._finished
    assert act.process_content.isVisible() and act.isVisible()
    assert act.header.isHidden() and act.summary_toggle.isHidden()
    assert row.body.isVisible() and '整体工程完整' in row.body.toPlainText()

    # Only when the turn completely ends does the process stream close and flush all live output.
    window._turn_started = time.monotonic() - 22.2
    act.started = window._turn_started
    window.messages.put(ModelEvent(Event(done=True, outcome='answered', stop_reason='end_turn')))
    window.messages.put(Finished())
    drain(window)
    assert not act.running and act._finished
    assert not row.stream.pending()
    assert act.process_content.isHidden() and act.isHidden()
    assert act._collapsed_opening is None or act._collapsed_opening.isHidden()
    assert act.phase_label.isHidden() and not act.phase_label._timer.isActive()
    assert all(not b.button._shimmer for b in act.timeline.batches)
    assert act.header.isVisible() and act.summary_toggle.isVisible() and act.summary_toggle.isEnabled()
    assert act.summary_toggle.text().startswith('用时 2')
    assert row.body.isVisible() and '整体工程完整' in row.body.toPlainText()


def test_live_streaming_suppresses_flicker_from_thinking_ticks_and_queued_tools(window, monkeypatch):
    """Repeated thinking deltas, hidden header ticks, and queued tools must not flicker or trigger layout churn."""
    start_turn(window, monkeypatch, '评价一下我这个项目')
    window.busy = True
    row = window.transcript.current
    act = row.activity
    QApplication.processEvents()
    assert act.phase_label.isVisible() and act.phase_label.text() == '正在思考'

    # 1. Repeated thinking deltas & 1Hz tick on hidden live header must emit zero redundant changed/width churn.
    changed_count = 0
    width_count = 0

    def on_changed():
        nonlocal changed_count
        changed_count += 1

    orig_apply_width = row._apply_width

    def tracked_apply_width(avail):
        nonlocal width_count
        width_count += 1
        return orig_apply_width(avail)

    act.changed.connect(on_changed)
    monkeypatch.setattr(row, '_apply_width', tracked_apply_width)
    for idx in range(8):
        window.messages.put(ModelEvent(Event(thinking=f'思考片段 {idx}')))
        window._drain()
        if idx in (2, 5):
            act.started -= 1.2
            act.tick()
    assert changed_count == 0
    assert width_count == 0
    assert act.layout().contentsMargins().bottom() == 4

    # 2. Queued tool followed immediately by tool_stream_progress must NOT flash '正在思考'.
    opening = '我会先实际查看项目结构，再给出评估。'
    window.messages.put(ModelEvent(Event(text=opening)))
    window.messages.put(ModelEvent(Event(text_done=True)))
    drain(window)
    assert act.phase_label.isHidden()
    assert act.layout().contentsMargins().bottom() == 4

    window.messages.put(ModelEvent(Event(tool=ToolEvent('f1', 'find', {}, ToolPhase.REQUESTED))))
    window.messages.put(ModelEvent(Event(stream_output_tokens=48, stream_elapsed_ms=500.0, ttft_ms=100.0)))
    window._drain()
    # Before FrameBatcher flushes f1, phase_label must stay hidden (no 16ms '正在思考' flash).
    assert act.phase_label.isHidden()
    drain(window)
    batch = act.timeline.batches[-1]
    assert batch.button.text() == '正在执行 1 项操作' and batch.button._shimmer
    assert act.phase_label.isHidden()

    # 2b. Streaming ToolPhase.REQUESTED argument previews for a collapsed batch must emit zero layout churn.
    changed_count = 0
    width_count = 0
    for partial in ('*', '*.p', '*.py'):
        window.messages.put(ModelEvent(Event(tool=ToolEvent('f1', 'find', {'pattern': partial}, ToolPhase.REQUESTED))))
        drain(window)
    assert changed_count == 0
    assert width_count == 0
    assert batch.button.text() == '正在执行 1 项操作' and batch.button._shimmer

    # 3. Tool finishes, plan/presentation updates after Round-1 prose must NOT flash '生成回复中',
    # and prose streams + hidden header ticks produce zero layout churn or margin jumps.
    from codepulse.agent.plan import PlanDoc
    feed(window, ToolEvent('f1', 'find', {'pattern': '*.py'}, ToolPhase.END, Result('a.py')))
    assert batch.button.text() == '已完成 1 项操作' and not batch.button._shimmer
    plan = PlanDoc.parse({'steps': [{'title': '检查代码', 'status': 'in_progress'}]})
    feed(window, ToolEvent('p1', 'update_plan', {}, ToolPhase.END, Result(plan.render())))
    assert act.phase_label.isHidden() and act.phase_label.text() != '生成回复中'
    act.status('等待模型响应')
    assert act.phase_label.isHidden() and act.phase_label.text() != '等待模型响应'
    width_count = 0
    for chunk in ('### 结论\n\n', '结构清晰，', '主链路完整。'):
        window.messages.put(ModelEvent(Event(text=chunk)))
        act.started -= 1.1
        act.tick()
        drain(window)
        assert act.layout().contentsMargins().bottom() == 4
    assert width_count == 0
    window.messages.put(ModelEvent(Event(done=True, outcome='answered', stop_reason='end_turn')))
    window.messages.put(Finished())
    drain(window)
    assert act.process_content.isHidden() and not act.running


def test_codex_style_live_streaming_flow_and_stop(window, monkeypatch):
    """Live stream: 正在思考 -> opening -> 正在思考 -> running shimmer -> done -> round2 正在思考 -> cmd2 -> stop."""
    prompt = '评价一下我这个项目，严肃点不要敷衍我'
    opening = '我会先看项目目标和代码结构，再沿核心业务链核对实现、测试和运行结果。'
    start_turn(window, monkeypatch, prompt)
    window.busy = True
    QApplication.processEvents()
    row = window.transcript.current
    act = row.activity

    # 1. Immediately after send: no top header, single bottom shimmer "正在思考".
    assert act.header.isHidden()
    assert act.phase_label.isVisible() and act.phase_label.text() == '正在思考' and act.phase_label._shimmer

    # 2. Opening prose streams: "正在思考" hides cleanly, still no top header.
    window.messages.put(ModelEvent(Event(text=opening)))
    drain(window)
    assert act.header.isHidden()
    assert act.phase_label.isHidden()
    assert row.body.isVisible() and opening in row.body.toPlainText()

    # 3. Post-prose thinking: opening seals cleanly and the inline thought row appears directly beneath it.
    window.messages.put(ModelEvent(Event(text_done=True)))
    window.messages.put(ModelEvent(Event(thinking='先看仓库结构。')))
    drain(window)
    batch, = act.timeline.batches
    assert act.header.isHidden()
    assert act.phase_label.isHidden()
    assert act._runs and act._runs[0]['text'] == opening
    assert batch.button.isHidden()
    assert batch.thoughts and batch.thoughts[0].isVisible()
    assert batch.thoughts[0].toggle.preview == '先看仓库结构。'
    assert act.tools.indexOf(act._runs[0]['browser']) < act.tools.indexOf(batch.thoughts[0])

    # 4. Command #1 starts: batch updates in-place to running shimmer.
    feed(window, ToolEvent('c1', 'run', {'command': 'git status'}, ToolPhase.START))
    assert act.timeline.batches == [batch]
    assert act.header.isHidden()
    assert act.phase_label.isHidden()
    assert act._runs and act._runs[0]['text'] == opening
    assert batch.button.isVisible() and batch.button.text() == '正在执行 1 项操作' and batch.button._shimmer

    # 5. Command #1 finishes: shimmer stops, settled summary stays visible.
    feed(window, ToolEvent('c1', 'run', {'command': 'git status'}, ToolPhase.END, Result('clean')))
    assert batch.button.isVisible() and batch.button.text() == '已完成 1 项操作' and not batch.button._shimmer
    y_batch_settled = batch.button.mapTo(act, batch.button.rect().topLeft()).y()

    # 6. Round 2 thinking: batch button itself becomes shimmering "正在思考" in-place,
    # keeping exact y position and staying clickable/expandable!
    window.messages.put(ModelEvent(Event(iteration=2)))
    window.messages.put(ModelEvent(Event(thinking='再跑一下测试看看。')))
    drain(window)
    assert act.header.isHidden()
    assert act.phase_label.isHidden()
    assert batch.button.isVisible() and batch.button.text() == '正在思考'
    assert batch.button.leading_symbol is None and batch.button._shimmer
    assert batch.button.mapTo(act, batch.button.rect().topLeft()).y() == y_batch_settled
    batch.button.click()
    QApplication.processEvents()
    assert batch.button.expanded and batch.button.text() == '正在思考' and batch.button._shimmer
    assert act.records['c1'].isVisible()
    batch.button.click()
    QApplication.processEvents()
    assert not batch.button.expanded and act.records['c1'].isHidden()

    # 7. Command #2 runs and finishes: batch updates in-place with same y position.
    feed(window, ToolEvent('c2', 'run', {'command': 'pytest -q'}, ToolPhase.START))
    assert batch.button.isVisible() and batch.button.text() == '已完成 1 项操作，正在执行 1 项操作' and batch.button._shimmer
    assert batch.button.mapTo(act, batch.button.rect().topLeft()).y() == y_batch_settled
    assert act.phase_label.isHidden()
    feed(window, ToolEvent('c2', 'run', {'command': 'pytest -q'}, ToolPhase.END, Result('ok')))
    assert batch.button.isVisible() and batch.button.text() == '已完成 2 项操作' and not batch.button._shimmer

    # 8. User stops before final answer: top header appears and timeline stays expanded;
    # toggling collapse/expand keeps opening sentence at exact same vertical offset!
    act.finish(stopped=True, elapsed_seconds=12)
    row.set_generating(False)
    window.busy = False
    QApplication.processEvents()
    assert act.header.isVisible() and act.summary_toggle.isVisible()
    assert act.summary_toggle.text() == '已停止，用时 12s'
    assert act.process_content.isVisible()
    assert act._runs[0]['browser'].isVisible()
    assert batch.button.isVisible() and batch.button.text() == '已完成 2 项操作'
    assert act.phase_label.isHidden()
    header_bottom = act.header.mapTo(row, act.header.rect().bottomLeft()).y()
    open_y = act._runs[0]['browser'].mapTo(row, act._runs[0]['browser'].rect().topLeft()).y()
    open_h = act._runs[0]['browser'].height()
    act.summary_toggle.click()
    QApplication.processEvents()
    assert act.process_content.isHidden()
    assert act._collapsed_opening is not None and act._collapsed_opening.isVisible()
    collapsed_y = act._collapsed_opening.mapTo(row, act._collapsed_opening.rect().topLeft()).y()
    collapsed_h = act._collapsed_opening.height()
    assert collapsed_y - header_bottom == open_y - header_bottom
    assert collapsed_h == open_h


def test_outer_batch_summary_and_inner_explore_group_hierarchy(window, monkeypatch):
    """Outer batch shows unified '已完成 N 项操作'; expanding reveals grouped find/read alongside run/edit."""
    start_turn(window, monkeypatch, '核查并修复配置')
    window.busy = True
    row = window.transcript.current
    act = row.activity

    feed(window, ToolEvent('f1', 'find', {'pattern': '*.py'}, ToolPhase.END, Result('a.py')))
    feed(window, ToolEvent('f2', 'find', {'pattern': '*.toml'}, ToolPhase.END, Result('pyproject.toml')))
    feed(window, ToolEvent('f3', 'find', {'pattern': '*.md'}, ToolPhase.END, Result('README.md')))
    feed(window, ToolEvent('r1', 'read', {'path': 'a.py'}, ToolPhase.END, Result('x = 1')))
    feed(window, ToolEvent('cmd1', 'run', {'command': 'pytest -q'}, ToolPhase.END, Result('ok')))
    feed(window, edit_event(tool_id='ed1', path='a.py'))

    batch, = act.timeline.batches
    assert batch.button.text() == '已完成 6 项操作'
    assert batch.button.leading_symbol == 'tool_edit'
    sub, = batch.explore_groups.values()
    assert sub.row.isHidden()
    assert all(r.isHidden() for r in batch.records)

    batch.button.click()
    QApplication.processEvents()
    assert sub.row.isVisible() and sub.button.text() == '已查找 3 次，已读取 1 个文件'
    assert act.records['cmd1'].isVisible() and act.records['ed1'].isVisible()
    assert all(act.records[k].isHidden() for k in ('f1', 'f2', 'f3', 'r1'))

    sub.button.click()
    QApplication.processEvents()
    assert all(act.records[k].isVisible() for k in ('f1', 'f2', 'f3', 'r1'))
    assert not sub.button._shimmer
    assert act.records['f1'].layout().contentsMargins().left() == 0
    assert act.records['cmd1'].layout().contentsMargins().left() == 0
    act.records['f1'].toggle.click()
    act.records['cmd1'].toggle.click()
    QApplication.processEvents()
    assert act.records['f1']._detail_layout.contentsMargins().left() == 0
    assert act.records['cmd1']._detail_layout.contentsMargins().left() == 0

    batch.button.click()
    QApplication.processEvents()
    assert sub.row.isHidden()
    assert all(r.isHidden() for r in batch.records)
    window.messages.put(Finished())
    drain(window)


def test_opening_text_with_immediate_text_done_clears_thinking_before_tools(window, monkeypatch):
    """Text + text_done + ToolEvent arriving in the same drain tick must clear '正在思考' and seal opening cleanly."""
    start_turn(window, monkeypatch, '帮我把这些测试空间去掉')
    window.busy = True
    row = window.transcript.current
    act = row.activity
    opening = '我会先核查这几个测试空间目录的位置和配置状态，确认范围后再清理。'
    QApplication.processEvents()

    assert act.phase_label.isVisible() and act.phase_label.text() == '正在思考'
    window.messages.put(ModelEvent(Event(thinking='先确认目录归属。')))
    window.messages.put(ModelEvent(Event(text=opening)))
    window.messages.put(ModelEvent(Event(text_done=True)))
    window.messages.put(ModelEvent(Event(tool=ToolEvent('c1', 'find', {'pattern': '*'}, ToolPhase.START))))
    drain(window)

    assert not act._thinking_active
    assert act.phase_label.isHidden()
    assert act._runs and act._runs[0]['text'] == opening
    assert act._runs[0]['browser'].isVisible()
    thought_batch, batch = act.timeline.batches
    assert thought_batch.thoughts and not thought_batch.records
    assert thought_batch.button.isHidden() and thought_batch.thoughts[0].isHidden()
    assert thought_batch.thoughts[0]._suppress_initial
    assert batch.button.isVisible() and batch.button.text() == '正在执行 1 项操作' and batch.button._shimmer
    assert act.tools.indexOf(act._runs[0]['browser']) < act.tools.indexOf(batch.button)

    feed(window, ToolEvent('c1', 'find', {'pattern': '*'}, ToolPhase.END, Result('ok')))
    window.messages.put(ModelEvent(Event(text='已完成核查。', done=True, outcome='answered', stop_reason='end_turn')))
    window.messages.put(Finished())
    drain(window)
    assert not act.running and '已完成核查。' in row.body.toPlainText()


def test_expanded_batch_inline_streaming_thoughts_and_mono_command_rows(window, monkeypatch):
    """Outer batch stays collapsed; expanding shows chronological timed thoughts and mono command rows."""
    import json
    from codepulse.desktop.chat import desktop_activity_records as records_mod

    clock = [2000.0]
    monkeypatch.setattr(records_mod.time, 'monotonic', lambda: clock[0])

    start_turn(window, monkeypatch, '写一个鹈鹕骑自行车的 SVG 动画 HTML')
    window.busy = True
    row = window.transcript.current
    act = row.activity

    # Round 1 thinking (~1.2s)
    first_thought_text = (
        'The user wants an HTML file with an SVG 2D animation of a pelican riding a bicycle. '
        'This should be clean and self-contained.'
    )
    window.messages.put(ModelEvent(Event(iteration=1)))
    window.messages.put(ModelEvent(Event(thinking=first_thought_text)))
    drain(window)
    clock[0] += 1.2

    # Round 1 command exiting with exit code 2
    cmd_str = 'ls -la /d/tianshu/ 2>/dev/null | head -30; ls /d/tianshu/*.html 2>/dev/null'
    feed(window, ToolEvent('cmd-1', 'run', {'command': cmd_str}, ToolPhase.START))
    feed(
        window,
        ToolEvent(
            'cmd-1',
            'run',
            {'command': cmd_str},
            ToolPhase.END,
            Result(json.dumps({'stdout': '', 'stderr': '', 'exit_code': 2}), True, 'nonzero_exit'),
        ),
    )

    # Round 2 live thinking ticking to 14s with latest line "Crank:"
    window.messages.put(ModelEvent(Event(iteration=2)))
    window.messages.put(ModelEvent(Event(thinking='Let us design the SVG layers.\nWheels: two circles.\nCrank:')))
    drain(window)
    clock[0] += 14.0

    batch, = act.timeline.batches
    assert batch.button.isVisible() and batch.button.text() == '正在思考' and batch.button._shimmer
    assert not batch.button.expanded
    assert all(t.isHidden() for t in batch.thoughts)
    assert all(r.isHidden() for r in batch.records)

    # Expand outer batch -> exact chronological rows: thought 1 -> run exit 2 -> live thought 2.
    batch.button.click()
    QApplication.processEvents()
    t1, t2 = batch.thoughts
    cmd_rec = act.records['cmd-1']
    assert t1.isVisible() and cmd_rec.isVisible() and t2.isVisible()
    assert act.tools.indexOf(t1) < act.tools.indexOf(cmd_rec) < act.tools.indexOf(t2)

    # Row 1: completed thought with frozen duration and opening preview
    assert t1.completed and t1.browser is None
    assert t1.toggle.inline_thought_style is True
    assert t1.toggle.text() == '思考了 1秒'
    assert t1.toggle.preview.startswith('The user wants an HTML file with an SVG 2D animation')

    # Row 2: command with exit code 2 and monospace arguments
    assert cmd_rec.toggle.verb == '已运行 · 退出码 2'
    assert cmd_rec.toggle._mono_arguments is True
    assert cmd_rec.toggle.arguments == cmd_str

    # Row 3: actively streaming thought with ticking duration and latest-line preview
    assert not t2.completed and t2.browser is None
    assert t2.toggle.text() == '思考中... 14秒'
    assert t2.toggle.preview == 'Crank:'

    # Live delta updates single-line preview without emitting layout churn
    changed_events = []
    act.changed.connect(lambda: changed_events.append(True))
    window.messages.put(ModelEvent(Event(thinking=' center at (200, 310)')))
    drain(window)
    assert t2.toggle.preview == 'Crank: center at (200, 310)'
    assert changed_events == []

    # Clicking a thought opens its full scrollable markdown
    t1.toggle.click()
    QApplication.processEvents()
    assert t1.browser is not None and t1.browser.isVisible()
    assert 'pelican riding a bicycle' in t1.browser.toPlainText()

    # Final answer settles Round 2 thought with frozen 14s duration and opening preview
    window.messages.put(ModelEvent(Event(text='已生成动画页面。', done=True, outcome='answered', stop_reason='end_turn')))
    window.messages.put(Finished())
    drain(window)
    assert t2.completed
    assert t2.toggle.text() == '思考了 14秒'
    assert t2.toggle.preview.startswith('Let us design the SVG layers.')


@pytest.mark.parametrize('font_size', [14, 16, 18])
def test_timeline_outer_and_inner_typography_matches_body_font_size(window, monkeypatch, font_size):
    """Outer batch header, inner explore sub-group, tool rows, thought rows and phase bar all match body size."""
    from dataclasses import replace as dc_replace

    window._apply_settings(
        dc_replace(window.preferences, chat_font_size=font_size),
        changed_fields={'chat_font_size'},
    )
    QApplication.processEvents()

    start_turn(window, monkeypatch, '核查文件并运行测试')
    window.busy = True
    row = window.transcript.current
    act = row.activity

    window.messages.put(ModelEvent(Event(thinking='先核对关键模块。')))
    drain(window)
    feed(window, ToolEvent('r1', 'read', {'path': 'a.py'}, ToolPhase.END, Result('x = 1')))
    feed(window, ToolEvent('r2', 'read', {'path': 'b.py'}, ToolPhase.END, Result('y = 2')))
    feed(window, ToolEvent('c1', 'run', {'command': 'pytest -q'}, ToolPhase.END, Result('{"exit_code": 0}')))

    batch, = act.timeline.batches
    sub, = batch.explore_groups.values()
    thought, = batch.thoughts
    read_rec = act.records['r1']
    run_rec = act.records['c1']

    assert row.body.font().pixelSize() == font_size
    assert batch.button.label_font.pixelSize() == font_size
    assert sub.button.label_font.pixelSize() == font_size
    assert thought.toggle.label_font.pixelSize() == font_size
    assert read_rec.toggle.verb_font.pixelSize() == font_size
    assert read_rec.toggle._regular_argument_font.pixelSize() == font_size
    assert run_rec.toggle.verb_font.pixelSize() == font_size
    assert act.phase_label.font().pixelSize() == font_size
    assert act.summary_toggle.font().pixelSize() == font_size

    window.messages.put(Finished())
    drain(window)


def test_thinking_duration_persists_through_session_codec_and_history_restore(window):
    """Saved ThinkingBlock.duration_ms restores as '思考了 N秒'; legacy blocks without duration show '已思考'."""
    from codepulse.conversation import Conversation
    from codepulse.llm import ThinkingBlock, ToolResultBlock, ToolUseBlock
    from codepulse.sessions import load_session, save_session

    conv = Conversation()
    conv.add_user('帮我跑一下脚本')
    conv.add_assistant(
        '',
        thinking_blocks=[ThinkingBlock('第一轮思考，检查脚本入口。', duration_ms=1350.0)],
        tool_uses=[ToolUseBlock('run-1', 'run', {'command': 'python check.py'})],
    )
    conv.add_tool_results([ToolResultBlock('run-1', '{"stdout":"","exit_code":2}', False)])
    conv.add_assistant(
        '已完成检查。',
        thinking_blocks=[ThinkingBlock('第二轮旧历史思考，没有保存耗时。')],
    )

    sid = 'thinking-duration-roundtrip'
    save_session(str(window.project), sid, conv, title=sid)
    _, loaded = load_session(str(window.project), sid)
    assert loaded.history[1].thinking_blocks[0].duration_ms == 1350.0
    assert loaded.history[3].thinking_blocks[0].duration_ms is None

    window.show_thinking = True
    window.new_chat()
    window._open_session_by_id(sid)
    QApplication.processEvents()

    row = window.transcript.messages[-1]
    act = row.activity
    act.summary_toggle.click()
    deadline = time.monotonic() + 3
    while act._deferred_stream is not None and time.monotonic() < deadline:
        QTest.qWait(10)
        QApplication.processEvents()

    batch, = act.timeline.batches
    batch.button.click()
    QApplication.processEvents()
    t1, t2 = batch.thoughts
    assert t1.toggle.text() == '思考了 1秒'
    assert t1.toggle.preview.startswith('第一轮思考')
    assert t2.toggle.text() == '已思考'
    assert t2.toggle.preview.startswith('第二轮旧历史思考')
    assert act.records['run-1'].toggle.verb == '已运行 · 退出码 2'
    assert act.records['run-1'].toggle._mono_arguments is True


def test_closed_batch_stops_shimmer_immediately_even_with_pending_record(window, monkeypatch):
    """Commentary/compaction closing an earlier batch must stop its shimmer and suppress '正在思考'."""
    start_turn(window, monkeypatch, '核查项目')
    window.busy = True
    act = window.transcript.activity()

    feed(window, ToolEvent('r1-err', 'read', {'path': 'missing.py'}, ToolPhase.END, Result('not found', True, 'execution_error')))
    feed(window, ToolEvent('r1-orphan', 'search', {'pattern': 'foo'}, ToolPhase.REQUESTED))
    b1, = act.timeline.batches
    assert b1.button.text() == '正在执行 1 项操作，1 项未确认成功'
    assert b1.button._shimmer

    # Commentary followed by the next batch seals b1 via _seal_before_tool() -> commentary(),
    # stopping b1's shimmer even though r1-orphan never received END and _thinking_mode was False.
    window.messages.put(ModelEvent(Event(text='项目规模比预想大，继续核查。')))
    drain(window)
    feed(window, ToolEvent('r2-run', 'run', {'command': 'pytest -q'}, ToolPhase.START))
    b2 = act.timeline.batches[1]
    assert b1.closed
    assert not b1.button._shimmer
    assert b2.button.text() == '正在执行 1 项操作' and b2.button._shimmer

    # Even a new uncompleted thought inside closed b1 cannot resurrect '正在思考' shimmer on b1.
    from codepulse.desktop.chat.desktop_activity_records import ActivityThought
    stray_thought = ActivityThought(act.process_content)
    stray_thought.set_streaming(True)
    b1.add_thought(stray_thought)
    assert not b1.button._shimmer
    assert b1.button.text() != '正在思考'

    # Compaction closing an active batch with a pending record also stops its shimmer immediately.
    act.timeline.add_compaction('自动', '10,000 → 3,000')
    assert b2.closed
    assert not b2.button._shimmer

    window.messages.put(Finished())
    drain(window)


def test_sealed_runs_stay_visible_after_chat_font_size_change_and_expand(qapp):
    """Changing chat_font_size or expanding a sealed run must not leave blocks at lineCount() == 0."""
    from dataclasses import replace

    from codepulse.preferences import Preferences
    from codepulse.desktop.theme import desktop_typography as typography

    typography.load_bundled_fonts()
    prefs = Preferences(chat_font_size=16, ui_font_size=14)
    row = desktop_chat.ChatMessage('assistant', '', appearance=prefs)
    row.resize(800, 600)
    row.set_width(700)
    row.show()
    try:
        panel = row.add_activity(started=0.0)
        panel._history_expanded = True
        panel.process_content.show()
        panel.show()

        row._append_markdown('已完成检查，**重点**看 `start.bat` 并继续排查。', done=True)
        row.seal_before_tool()
        panel.seal_run(
            '这是一段较长的过程说明文字。' * 10,
            preview_limit=panel._runs_visible_length + 20,
        )
        qapp.processEvents()

        def assert_runs_painted():
            from codepulse.desktop.theme import desktop_theme as theme

            is_dark = theme.is_dark()
            for run in panel._runs:
                browser = run['browser']
                doc = browser.document()
                block = doc.firstBlock()
                while block.isValid():
                    if block.text().strip():
                        assert block.layout().lineCount() > 0, (
                            f'sealed run lost layout lines: {block.text()!r}'
                        )
                    block = block.next()
                bold = doc.find('重点')
                if not bold.isNull():
                    assert bold.charFormat().fontWeight() == 400
                img = browser.viewport().grab().toImage()
                ink_px = sum(
                    1
                    for y in range(0, img.height(), 2)
                    for x in range(0, img.width(), 2)
                    if img.pixelColor(x, y).alpha() > 10
                    and (
                        img.pixelColor(x, y).lightness() > 55
                        if is_dark
                        else img.pixelColor(x, y).lightness() < 200
                    )
                )
                assert ink_px > 0, f'sealed run painted blank: {browser.toPlainText()!r}'

        assert_runs_painted()
        panel._expand_run(panel._runs[1])
        qapp.processEvents()
        assert_runs_painted()

        for size in (14, 15, 18, 13, 16):
            row.apply_appearance(replace(prefs, chat_font_size=size), {'chat_font_size'})
            qapp.processEvents()
            assert_runs_painted()
    finally:
        row.close()
        row.deleteLater()
