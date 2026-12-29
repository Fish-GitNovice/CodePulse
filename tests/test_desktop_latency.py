"""Regression coverage for large reply commits and slow model responses."""
import time

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtTest import QTest

from codepulse.agent import ToolEvent, ToolPhase
from codepulse.tool import Result
import test_message_content_layout as layout_fixtures


qapp = layout_fixtures.qapp
window = layout_fixtures.window


def _start(window):
    view = window.transcript
    view.set_busy(True)
    row = view.start_message('assistant')
    view.start_activity(time.monotonic(), prompt='检查项目')
    return row


def _receipt(index):
    return ToolEvent(str(index), 'read', {'path': f'{index}.py'}, ToolPhase.END,
                     Result(f'content-{index}'))


def test_collapsed_burst_keeps_prose_and_replays_only_unseen_receipts(window, qapp):
    row = _start(window)
    activity = row.activity
    row.stream.text('**先读取文件**。')
    row.stream.tool(_receipt(0), immediate=True)
    first = activity._records['0']
    for index in range(1, 41):
        row.stream.tool(_receipt(index))
    row.stream.text('读取完成。')
    window.conversation_view._finish_reply()
    assert list(activity._records) == ['0']
    assert len(activity._history_tool_names()) == 41
    assert row.body.toPlainText() == '读取完成。'
    assert row.copy_text() == '先读取文件。\n\n读取完成。'
    assert activity.summary_toggle.isEnabled()
    assert not activity._history_expanded
    activity._toggle_history()
    assert 1 < len(activity._records) < 41
    # A settle frame in the middle of disclosure must not skip the rest.
    row.stream.flush(animate=True)
    loop = QEventLoop()
    check = QTimer()
    check.timeout.connect(lambda: loop.quit() if activity._deferred_stream is None else None)
    check.start(10)
    QTimer.singleShot(5000, loop, loop.quit)
    loop.exec()
    check.stop()
    assert activity._deferred_stream is None
    assert list(activity._records) == [str(i) for i in range(41)]
    assert activity._records['0'] is first
    assert activity._records['40'].output == 'content-40'
    assert row.copy_text() == '先读取文件。\n\n读取完成。'
    assert activity._history_expanded
    assert activity._outcome == '已完成'
    assert not row.stream.pending()


@pytest.mark.parametrize('mode', ['expanded', 'stopped', 'error', 'paused'])
def test_burst_preserves_explicit_finish_modes(window, mode):
    row = _start(window)
    window.expand_activity_details = mode == 'expanded'
    for index in range(8):
        row.stream.tool(_receipt(index))
    row.activity.finish(error='断开' if mode == 'error' else '',
                        stopped=mode == 'stopped', needs_input=mode == 'paused')
    if mode == 'expanded':
        assert row.activity._history_expanded
        assert 0 < len(row.activity._records) < 8
        assert len(row.activity.records) == 8
    else:
        assert not row.stream.deferred_tool_ids
        assert len(row.activity._records) == 8


def test_first_response_hint_yields_to_text_and_does_not_cover_permission(window):
    row = _start(window)
    activity = row.activity
    activity.begin_waiting(1)
    activity._request_started -= 15
    activity._waiting_tools.add('1')
    activity.tick()
    assert '等待模型返回' not in activity.phase_label.text()
    activity._waiting_tools.clear()
    activity.tick()
    assert '等待模型返回' in activity.phase_label.text()
    assert activity.phase_label._wait_started == activity._request_started
    activity.note_text_queued()
    row.stream.text('完成')
    row.stream.flush()
    assert activity.phase_label.isHidden()
    assert activity.phase_label._wait_started is None


@pytest.mark.parametrize('split', [0, 5000])
def test_large_final_fence_after_prose_preserves_copy_and_later_markdown(window, split):
    row = _start(window)
    row.stream.text('下面是结果。\n\n')
    row.stream.flush()
    code = ''.join(f'return calculate({i})\n' for i in range(700))
    card = '```python\n' + code + '```\n'
    if split:
        row.stream.text(card[:split])
        row.stream.flush()
    row.stream.text(card[split:])
    row.stream.flush()
    assert row._code_buttons[0]._code_text == code.rstrip()
    assert row.body.toPlainText() == '下面是结果。\n' + code.rstrip()
    row.stream.text('\n**结束**')
    window.conversation_view._finish_reply()
    assert row.body.toPlainText().endswith('结束')
    assert row._code_buttons[0]._code_text == code.rstrip()


@pytest.mark.parametrize("unit", ["春天的文字", "汉字Englishالعربية"])
def test_long_paragraph_expansion_preserves_text_selection_and_script_shaping(window, unit):
    from PySide6.QtGui import QFont, QTextCursor

    text = unit * (240_000 // len(unit))
    row = window.transcript.start_message('assistant', text[:12000], historical=True)
    row.set_body_preview(text)
    assert row.copy_text() == text
    row.body_expand_button.click()
    assert row.body_expand_button.isHidden()
    assert row.body.toPlainText() == row.copy_text() == text
    cursor = row.body.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    assert cursor.selectedText() == text
    fmt = row.body.document().firstBlock().begin().fragment().charFormat()
    assert fmt.font().families() == row._body_font().families()
    if "العربية" in unit:
        assert not (fmt.font().styleStrategy() & QFont.StyleStrategy.PreferNoShaping)


def test_long_preview_expansion_keeps_markdown_and_full_copy(window):
    text = '长' * 16000 + '\n\n**结尾**'
    row = window.transcript.start_message('assistant', '长' * 12, historical=True)
    row.set_body_preview(text)
    row.expand_body()
    assert row.body.toPlainText().endswith('结尾')
    assert row.copy_text() == text
    assert row.body_expand_button.isHidden()


@pytest.mark.parametrize('reset', [False, True])
def test_final_highlighting_is_sliced_and_cannot_modify_a_new_reply(window, monkeypatch, reset):
    row = _start(window)
    row.stream.text('说明。\n\n')
    row.stream.flush()
    code = ''.join(f'return calculate({i})\n' for i in range(1600)).rstrip()
    calls = []
    original = row._highlight_code_blocks

    def record(ranges, **kwargs):
        if 'literal' in kwargs:
            calls.extend(ranges)
        return original(ranges, **kwargs)

    monkeypatch.setattr(row, '_highlight_code_blocks', record)
    row.stream.text('```python\n' + code + '\n```\n')
    window.conversation_view._finish_reply()
    assert row._code_buttons[0]._code_text == code
    assert len(calls) == 2
    assert calls[0][1] < calls[1][0]
    if reset:
        row.reset_body()
        row.append('新回复')
        QTest.qWait(60)
        assert len(calls) == 2
        assert row.body.toPlainText() == '新回复'
        return
    deadline = time.monotonic() + 3
    while len(calls) < 13 and time.monotonic() < deadline:
        QTest.qWait(10)
    calls.sort()
    assert all(prev[1] == curr[0] for prev, curr in zip(calls, calls[1:]))
    assert calls[-1][1] - calls[0][0] == len(code) + 1
    assert row.body.document().findBlockByNumber(800).begin().fragment().text() == 'return'
    assert row._code_buttons[0]._code_text == code
