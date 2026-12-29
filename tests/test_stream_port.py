"""PORT-SPEC section 6: native Qt equivalents of all ten acceptance items."""
import random
import time
from html.parser import HTMLParser

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.chat.desktop_chat import ChatMessage, ChatTranscript
from codepulse.desktop.chat.desktop_stream import StreamAdapter
from codepulse.stream_contract import initialState, reduce
from codepulse.stream_markdown import UTF8Stream


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def rows(app):
    hosts = []
    def make(live=True, scroll=False):
        host = QWidget()
        host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        layout = QVBoxLayout(host)
        if scroll:
            transcript = ChatTranscript()
            layout.addWidget(transcript)
            row = transcript.start_message('assistant', created_at=1)
            row._scroll_view = transcript
        else:
            row = ChatMessage('assistant', '', created_at=1)
            layout.addWidget(row)
            layout.addStretch()
        row.set_width(640)
        row.set_generating(live)
        host.resize(660, 700)
        host.show()
        hosts.append(host)
        return row
    yield make
    for host in hosts:
        host.close()
        host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def settle(app):
    for _ in range(4):
        app.processEvents()


@pytest.mark.parametrize('code,status,title', [
    ('nonzero_exit', 'uncertain', '尝试运行'),
    ('file_not_found', 'failed', '未完成 · 运行'),
    ('automation_error', 'uncertain', '结果不确定 · 运行'),
    ('permission_denied', 'failed', '执行失败 · 运行'),
])
def test_native_stream_preserves_error_code_and_execution_status(rows, app, code, status, title):
    from codepulse.agent import ToolPhase, ToolEvent
    from codepulse.tool import Result
    row = rows()
    result = Result('diagnostic output', True, code)
    event = ToolEvent('native-error', 'run', {'command': 'check'}, ToolPhase.END, result, status)
    row.stream.tool(event)
    row.stream.flush()
    settle(app)
    record = row.activity.records['native-error']
    assert record.failed and record.execution_status == status
    assert record.toggle.verb.startswith(title)
    assert record.quiet_failure == (code == 'file_not_found')
    assert not record.isHidden()
    assert record.output == result.content and result.is_error


def test_stream_frame_commits_height_and_scroll_before_paint(rows, app):
    from codepulse.agent import ToolPhase, ToolEvent
    row = rows(scroll=True)
    view = row._scroll_view
    view.start_activity(time.monotonic())
    settle(app)

    def geometry():
        bar = view.verticalScrollBar()
        return (row.height(), view.content.height(), bar.value(), bar.maximum())

    for text in ['正文不断增加，需要及时换行。'*180, '\n\n后续内容。'*25]:
        row.append(text)
        row.stream.flush()
        immediate = geometry()
        assert row.height() == row.sizeHint().height()
        assert immediate[-2] == immediate[-1] > 0
        settle(app)
        assert geometry() == immediate

    row.stream.tool(ToolEvent('frame-tool', 'read', {'path': 'a'}, ToolPhase.START))
    row.stream.flush()
    immediate = geometry()
    assert row.activity.sealed_text()
    assert row.body.isHidden()
    settle(app)
    assert geometry() == immediate


def test_requested_tool_row_updates_when_argument_fragments_arrive(rows, app):
    from codepulse.agent import ToolPhase, ToolEvent
    row = rows()
    row.stream.tool(ToolEvent('stream-read', 'read', {}, ToolPhase.REQUESTED))
    row.stream.flush()
    record = row.activity.records['stream-read']
    assert record.summary() == ''
    assert record.toggle.verb == '准备读取'

    row.stream.tool(ToolEvent('stream-read', 'read', {'path': 'src/app.py'}, ToolPhase.REQUESTED))
    row.stream.flush()
    assert record.summary() == 'src/app.py'
    assert 'src/app.py' in record.toggle.text()


def test_reading_previous_message_does_not_jump_when_reply_grows(rows, app):
    from codepulse.agent import ToolPhase, ToolEvent
    row = rows(scroll=True)
    view = row._scroll_view
    view.start_activity(time.monotonic())
    row.append('已有正文。'*600)
    row.stream.flush()
    settle(app)
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum()//3)
    view.follow_bottom = False
    before = bar.value()
    row.append('\n\n新增内容。'*100)
    row.stream.flush()
    settle(app)
    assert not view.follow_bottom
    assert abs(bar.value()-before) <= 1
    anchor = view._reading_anchor()
    assert anchor[0] is row.body
    row.stream.tool(ToolEvent('reading-tool', 'read', {'path': 'a'}, ToolPhase.START))
    row.stream.flush()
    settle(app)
    remapped = view._reading_anchor()
    assert remapped[0] is row.activity._runs[0]['browser']
    assert remapped[1:] == anchor[1:]
    assert abs(bar.value()-before) <= 1


def test_01_utf8_random_one_to_eight_byte_chunks_and_final_flush():
    text = ('中文、emoji 🧑🏽‍💻、é 与代码 ```python\nprint(42)\n```。') * 20
    source = text.encode('utf8')
    for seed in range(30):
        rng, decoder, out, pos = random.Random(seed), UTF8Stream(), [], 0
        while pos < len(source):
            size = rng.randint(1, 8)
            out.append(decoder.feed(source[pos:pos+size]))
            pos += size
        out.append(decoder.finish())
        assert ''.join(out) == text


class Balanced(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
    def handle_starttag(self, tag, attrs):
        if tag not in {'meta', 'img', 'br', 'hr', 'input', 'link'}:
            self.stack.append(tag)
    def handle_endtag(self, tag):
        if tag in {'meta', 'img', 'br', 'hr', 'input', 'link'}:
            return
        assert self.stack.pop() == tag


def test_02_03_04_all_prefixes_are_safe_balanced_and_pending_fences_are_visible(rows):
    row = rows()
    source = '## 中文\n\n正文含行内 ``` 但不是围栏。\n\n```python\nprint("你好")\nx = 1\n```\n\n**结束**'
    for end in range(1, len(source)+1):
        row.reset_body()
        row.append(source[:end])
        row.stream.flush()
        parser = Balanced()
        parser.feed(row.body.document().toHtml())
        assert not parser.stack
        prefix = source[:end]
        if prefix.count('\n```') == 1:
            assert row._md_pending
            labels = [row._pending_code]+row._code_buttons
            assert any(not label.isHidden() and label.text() == '输入中' for label in labels)


def test_05_batch_replay_and_boundaries_are_idempotent():
    adapter = StreamAdapter('turn')
    events = adapter.delta('text', '你好')+adapter.stop()
    state = initialState
    for event in events:
        state = reduce(state, event)
    repeated = state
    for event in events:
        repeated = reduce(repeated, event)
    assert repeated == state
    assert reduce(state, events[-2]) is state


def test_06_closed_or_unknown_blocks_reject_deltas():
    adapter = StreamAdapter('turn')
    state = initialState
    for event in adapter.delta('text', '保留')+adapter.close('text'):
        state = reduce(state, event)
    for blockId in ('text:1', 'missing'):
        assert reduce(state, {'t': 'delta', 'blockId': blockId, 'kind': 'text', 'text': '丢弃'}) is state


def test_07_cancel_preserves_partial_text_and_stops_finish_timer(rows, app):
    row = rows()
    row.append('已经输出的内容。\n\n```python\nx = 1')
    row.stream.flush()
    row.stream.finish('cancel')
    assert row.stream.state.phase == 'cancelled'
    assert '已经输出的内容。' in row.body.toPlainText()
    assert 'x = 1' in row.body.toPlainText()
    assert '已中断' not in row.body.toPlainText()
    row.stream.flush()
    assert '已中断' not in row.body.toPlainText()
    assert row.body.cursorWidth() == 0 and not row.stream.finish_timer.isActive()


def test_08_long_answer_frame_budget_and_frozen_blocks(rows, app, record_property):
    row = rows(scroll=True)
    row.append(('完成的段落，内容应冻结并保持可读。'*12+'\n\n')*60)
    row.stream.flush()
    parses = row._markdown_stream.parses
    settle(app)
    times = []
    for i in range(60):
        start = time.perf_counter()
        row.append('新增文本')
        row.stream.flush()
        bar = row._scroll_view.verticalScrollBar()
        bar.setValue(max(0, bar.maximum()-i*40))
        row._scroll_view.viewport().update()
        app.processEvents()
        times.append(time.perf_counter()-start)
    assert len(row._md_text) > 10000
    assert row._markdown_stream.parses == parses
    # Native equivalent: p95 combined update/scroll/paint fits a 55fps frame.
    p95 = sorted(times)[int(len(times)*.95)]
    record_property('p95_frame_ms', round(p95*1000, 3))
    record_property('characters', len(row._md_text))
    assert p95 < 1/55, times


@pytest.mark.parametrize('closing', ['\n```', '\n```\n'])
@pytest.mark.parametrize('code', ['x = 1\ny = 2\nz = 3\nprint(x)',
                                 'from pathlib import Path\n\nmessage = "你好，世界"\n# 注释\nprint(message)'])
def test_09_fence_upgrade_changes_only_ink_without_layout_shift(rows, app, closing, code):
    row = rows()
    row.append('```python\n'+code)
    row.stream.flush()
    settle(app)
    def geometry():
        doc = row.body.document()
        return [(doc.documentLayout().blockBoundingRect(doc.findBlockByNumber(i)))
                for i in range(doc.blockCount())]
    before = geometry()
    row.append(closing)
    row.stream.flush()
    settle(app)
    assert geometry() == before
    assert not row._md_pending


def test_10_live_and_history_final_document_and_pixels_match(rows, app):
    source = '## 标题\n\n第一段 **加粗** 与 `行内代码`。\n\n- 项目一\n- 项目二\n\n```python\nx = 1\ny = 2\nprint(x+y)\n```\n\n结尾。'
    live, history = rows(), rows(False)
    for offset in range(0, len(source), 3):
        live.append(source[offset:offset+3])
        live.stream.flush()
    live.stream.finish()
    live.set_generating(False)
    history.append(source)
    history.stream.finish()
    live.set_width(640)
    history.set_width(640)
    # Allow the final phase transition to settle before comparing the pixels.
    QTest.qWait(300)
    settle(app)
    assert live.body.document().toHtml() == history.body.document().toHtml()
    assert live.body.viewport().grab().toImage() == history.body.viewport().grab().toImage()


def test_completed_paragraph_has_paintable_lines_after_restore(rows, app):
    row = rows(False, scroll=True)
    view = row._scroll_view
    source = ' 你好！我是 CodePulse。有什么可以帮你？'
    row.append(source)
    row.add_activity().finish()
    view.start_message('user', '下一条消息')
    settle(app)
    document = row.body.document()
    assert document.toPlainText() == source.strip()
    assert document.documentLayout().blockBoundingRect(document.firstBlock()).height() > 0
    assert document.firstBlock().layout().lineCount() > 0


def test_frame_coalescing_and_thinking_channel_are_independent(rows, app):
    row = rows()
    for _ in range(40):
        row.append('文')
        row.stream.thinking('思')
    assert row.stream.flushes == 0
    deadline = time.monotonic()+.3
    while not row.stream.flushes and time.monotonic() < deadline:
        QTest.qWait(10)
        app.processEvents()
    assert row.stream.flushes == 1
    assert row.body.toPlainText() and len(row.body.toPlainText()) < 40
    thought = next(iter(row.activity._thought_rows.values()))
    assert thought.shown and len(thought.shown) < 40
    deadline = time.monotonic()+2
    while row.stream.pending() and time.monotonic() < deadline:
        QTest.qWait(5)
    assert row.body.toPlainText() == '文'*40
    assert thought.shown == '思'*40


def test_partial_json_is_parsed_only_when_closed_and_error_is_distinct(rows):
    row = rows()
    for event in [
        {'t': 'turn.start', 'turnId': 't', 'at': 0},
        {'t': 'block.start', 'blockId': 'tool:x:use', 'kind': 'tool_use', 'name': 'read'},
        {'t': 'delta', 'blockId': 'tool:x:use', 'kind': 'json', 'text': '{"path":'},
    ]:
        row.stream.apply(event)
    row.stream.flush()
    assert row.activity.records['x'].arguments == {}
    assert row.activity.records['x'].content.toPlainText() == '{"path":'
    row.stream.apply({'t': 'delta', 'blockId': 'tool:x:use', 'kind': 'json', 'text': '"a"}'})
    row.stream.apply({'t': 'block.stop', 'blockId': 'tool:x:use'})
    row.stream.flush()
    assert row.activity.records['x'].arguments == {'path': 'a'}
    row.stream.apply({'t': 'turn.stop', 'turnId': 't', 'reason': 'error',
                      'error': {'code': 'network', 'message': '连接中断'}})
    row.stream.flush()
    assert row.failure_card.details.text() == '网络连接失败，请检查网络后重试。'
    assert row.failure_card.details.isVisible()
    assert row.body.cursorWidth() == 0


def test_quota_failure_preserves_unflushed_answer_and_keeps_error_separate(rows, app):
    row = rows()
    row.append('已经生成的 **正文**。\n\n```python\nprint(42)')
    row.stream.finish('error', {'code': 'LLMError', 'message': 'Free quota exhausted. AllocationQuota.FreeTierOnly'})
    assert '已经生成的' in row.body.toPlainText() and 'print(42)' in row.body.toPlainText()
    assert 'Free quota' not in row.copy_text()
    assert '额度不足' in row.failure_card.details.text()
    assert row.failure_card.isVisible() and row.failure_card.details.isVisible()
    row.stream.flush()
    row.stream.flush()
    assert row.column_layout.indexOf(row.failure_card) >= 0
    assert row.body.toPlainText().count('print(42)') == 1
    assert row.failure_card.details.isVisible()
    assert row.failure_card.details.text() == '模型额度不足，请充值或切换模型。'
    assert row.stream.state.error['message'] == 'Free quota exhausted. AllocationQuota.FreeTierOnly'


@pytest.mark.parametrize('code,message,expected', [
    ('request_error', "OpenAI API 错误：Error code: 403 - {'error': {'message': 'Free quota exhausted. "
     "To continue accessing the model on a paid basis, please add funds.', "
     "'type': 'AllocationQuota.FreeTierOnly'}, 'request_id': 'private-request-123'}",
     '模型额度不足，请充值或切换模型。'),
    ('request_error', 'Error code: 429 - insufficient_quota', '模型额度不足，请充值或切换模型。'),
    ('AuthenticationError', 'unauthorized', '模型认证失败，请检查 API 密钥。'),
    ('request_error', 'Error code: 401 - unauthorized', '模型认证失败，请检查 API 密钥。'),
    ('request_error', 'Error code: 403 - forbidden', '暂无模型访问权限，请检查账号或切换模型。'),
    ('RateLimitError', 'too many requests', '请求过于频繁，请稍后重试。'),
    ('request_error', 'HTTP 429', '请求过于频繁，请稍后重试。'),
    ('PromptTooLongError', 'maximum context length exceeded', '对话内容过长，请压缩对话或新建任务。'),
    ('request_error', 'model_not_found', '模型不可用，请检查模型设置或切换模型。'),
    ('request_error', 'content_filter', '请求未通过服务审核，请调整内容后重试。'),
    ('NetworkError', 'Error code: 503 - connection error', '模型服务暂时不可用，请稍后重试。'),
    ('request_error', "{'status_code': 502, 'request_id': 'private-request-123'}", '模型服务暂时不可用，请稍后重试。'),
    ('APITimeoutError', 'Request timed out', '请求超时，请稍后重试。'),
    ('network', '连接中断', '网络连接失败，请检查网络后重试。'),
    ('ResponseIncompleteError', 'truncated', '回复未完整生成，请重试或继续。'),
    ('ResponseIncompleteError', '响应不完整：length。工具调用参数（write）达到单轮输出上限被截断。',
     '工具调用参数被截断，本次操作未执行。请分步重试。'),
    ('request_error', "OpenAI API 错误：Error code: 400 - {'error': {'code': 'invalid_parameter_error', 'message': 'The content field is a required field.'}}",
     '请求参数或消息格式被模型拒绝，请检查输入内容或切换模型。'),
    ('request_error', '保存会话失败：磁盘不可写', '保存会话失败：磁盘不可写'),
    ('request_error', "未知接口错误：{'error': 'unknown', 'request_id': 'private-request-123'}", '请求失败，请稍后重试。'),
    ('request_error', '未知异常\n' + '诊断信息' * 100, '请求失败，请稍后重试。'),
    ('request_error', '', '请求失败，请稍后重试。'),
])
def test_failure_messages_are_concise_without_exposing_provider_payload(code, message, expected):
    from codepulse.desktop.chat.desktop_stream_widgets import failure_text

    error = {'code': code, 'message': message}
    assert failure_text(error) == expected
    assert error == {'code': code, 'message': message}


def test_quota_diagnostics_show_request_once_without_payload():
    from codepulse.desktop.chat.desktop_stream_widgets import failure_diagnostics

    message = ("兼容接口错误（端点：api.scnet.cn）：Error code: 402 - "
               "{'error': {'message': 'Insufficient Balance (request_id: abc-123)', "
               "'param': None}, 'request_id': 'abc-123'}")
    assert failure_diagnostics({'message': message}) == (
        '服务地址：api.scnet.cn\n状态码：HTTP 402\n服务提示：Insufficient Balance\n请求编号：abc-123')


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_failure_card_renders_structured_surface_and_diagnostics(rows, app, mode):
    from PySide6.QtWidgets import QAbstractButton
    from PySide6.QtGui import QPalette
    from codepulse.desktop.theme import desktop_theme as theme

    previous = theme.current()
    try:
        theme.set_theme(mode)
        row = rows(False)
        row.append('已生成的正文。')
        row.show_failure({'code': 'network', 'message': '连接失败 <server> & timeout'})
        theme.refresh_widgets(row)
        settle(app)
        notice = row.failure_card
        assert notice.details.isVisible()
        assert notice.details.text() == '请求超时，请稍后重试。'
        assert notice.details.textFormat() == Qt.TextFormat.PlainText
        assert notice.details.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
        assert notice.details.palette().color(QPalette.ColorRole.WindowText) == theme.token_color('danger')
        assert notice.findChildren(QAbstractButton) == []
        assert notice.retryable
        assert notice.retry_label == '从中断处继续'
        assert 'network' in notice.copy_text and '连接失败 <server> & timeout' in notice.copy_text
        assert row.copy_text() == '已生成的正文。'
        row.show_failure({'code': 'quota', 'message': 'insufficient_quota'})
        assert row.failure_card is notice
        assert notice.details.text() == '模型额度不足，请充值或切换模型。'
        assert not notice.retryable
        assert 'network' not in notice.copy_text
        assert 'insufficient_quota' in notice.copy_text
        # Pure failure turn without body text falls back to the footer copy button.
        pure_error = rows(False)
        pure_error.show_failure({'code': 'quota', 'message': 'insufficient_quota'})
        pure_error.set_generating(False)
        assert pure_error.copy_button.isEnabled()
        pure_error.copy_button.click()
        assert pure_error.copy_button.copied
        assert 'insufficient_quota' in app.clipboard().text()
    finally:
        theme.set_theme(previous)


def test_raw_html_and_executable_links_are_inert(rows):
    row = rows(False)
    row.append('<script>alert(1)</script>\n\n[unsafe](javascript:alert)')
    cursor = QTextCursor(row.body.document())
    while not cursor.atEnd():
        assert not cursor.charFormat().anchorHref().startswith('javascript:')
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter)


def test_notice_before_reply_keeps_the_reply_markdown(rows, app):
    """通知之后的正文仍是 Markdown，不是字面量的 `**`、`##` 与 `- `。

    通知块在 turn 结束时会再 flush 一次（done 由 False 翻成 True），那一次
    携带的增量是空字符串。空增量不能拆掉正在流的 Markdown 段：拆掉之后回复
    里尚未稳定的尾巴会被遗弃成纯文本，屏幕上就留下模型源码里的标记。
    """
    notice = '后台任务 1234 已完成，结果会在下一轮请求中带给你。'
    source = ('看完了。这是一个 **实验室预约管理系统**。\n\n## 项目结构\n\n'
              '- Python\n- SQLAlchemy\n')
    live, history = rows(), rows(False)
    live.stream.notice(notice, 'meta')
    live.stream.flush()
    for offset in range(0, len(source), 4):
        live.stream.text(source[offset:offset+4])
        live.stream.flush()
    live.stream.finish()
    live.set_generating(False)
    history.stream.notice(notice, 'meta')
    history.stream.text(source)
    history.stream.finish()
    live.set_width(640)
    history.set_width(640)
    QTest.qWait(300)
    settle(app)

    for row in (live, history):
        plain = row.body.toPlainText()
        assert notice not in plain
        assert notice in row.activity.toPlainText()
        assert '**' not in plain, plain
        assert '##' not in plain, plain
        assert '实验室预约管理系统' in plain
    weights = []
    block = live.body.document().firstBlock()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            if fragment.isValid():
                weights.append(fragment.charFormat().fontWeight())
            it += 1
        block = block.next()
    assert 700 in weights, weights
    # 正文与字重一致即可。段首标题的上边距在两条路径上略有差别（流式那条会
    # 单独重排标题块），那是排版取舍，不属于这条用例要守的回归面。
    assert live.body.toPlainText() == history.body.toPlainText()


def test_empty_run_leaves_no_zero_second_summary_row(rows):
    """空转一轮不该在消息流里留下一个「已完成 0s」的空标签。"""
    row = rows()
    row.add_activity().finish()
    assert row.activity.summary_toggle.isHidden()
    # A real elapsed time produces a quiet label, without an empty chevron.
    timed = rows()
    timed.add_activity(time.monotonic()-25).finish()
    assert timed.activity.summary_toggle.isVisible()
    assert timed.activity.summary_toggle.text().startswith('用时 ')
    assert not timed.activity.summary_toggle.isEnabled()
    assert timed.activity.isHidden()
    assert timed.activity.elapsed >= 25


def test_command_notice_does_not_orphan_the_streaming_markdown_run(rows, app):
    """`command` 提示块在 turn 结束时会被再 flush 一次，那一次增量是空串。

    空增量不能拆掉正在流的 Markdown 段：拆掉之后回复里还没稳定的尾巴会被
    遗弃成纯文本，屏幕上就留下 `**`、`` ` `` 这类模型源码里的标记。
    """
    row = rows()
    row.stream.notice('$ ls -la', 'command')
    row.stream.flush()
    source = ('看完了。这是一个 **实验室预约管理系统**。\n\n'
              '### 项目结构\n\n- `backend/`：FastAPI 后端\n')
    for offset in range(0, len(source), 4):
        row.stream.text(source[offset:offset+4])
        row.stream.flush()
    row.stream.finish()
    row.set_generating(False)
    QTest.qWait(300)
    settle(app)
    plain = row.body.toPlainText()
    assert '$ ls -la' in plain
    assert '`' not in plain, plain
    assert '**' not in plain, plain
    assert 'backend/：FastAPI 后端' in plain


def test_plain_tail_append_skips_redundant_style_and_table_passes(rows, monkeypatch):
    from unittest.mock import Mock
    from codepulse.desktop.chat import desktop_chat_code

    row = rows()
    style = Mock(wraps=row._style_markdown)
    reflow = Mock(wraps=desktop_chat_code.reflow_tables)
    monkeypatch.setattr(row, '_style_markdown', style)
    monkeypatch.setattr(desktop_chat_code, 'reflow_tables', reflow)

    row.append('第一段开始')
    row.stream.flush()
    assert style.call_count == 1
    assert reflow.call_count == 1

    # Incremental plain-text tail appends must not re-run full style/table passes.
    for chunk in ('继续追加', '更多说明文字', '仍在同一段'):
        row.append(chunk)
        row.stream.flush()
    assert style.call_count == 1
    assert reflow.call_count == 1

    # Freezing a paragraph runs styling/table passes again as expected.
    row.append('\n\n第二段')
    row.stream.flush()
    assert style.call_count == 2
    assert reflow.call_count == 2


def test_slow_text_block_does_not_starve_thinking_channel_on_first_frame(rows, monkeypatch):
    from types import SimpleNamespace
    from codepulse.desktop.chat import desktop_stream

    row = rows()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(desktop_stream, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    original_render_text = row._render_text

    def slow_text(*args, **kwargs):
        original_render_text(*args, **kwargs)
        clock.now += 0.010  # Exceed 6ms frame budget on the first text block.

    monkeypatch.setattr(row, '_render_text', slow_text)
    row.append('正文' * 20)
    row.stream.thinking('思考' * 20)
    row.stream.flush(animate=True)
    assert row.body.toPlainText()
    assert row.activity is not None and row.activity._thought_rows


def test_live_list_and_inline_links_render_before_turn_end(rows, app, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from PySide6.QtCore import QThreadPool

    target = tmp_path / 'atelier.html'
    target.write_text('<h1>ok</h1>', encoding='utf-8')
    row = rows()
    row.artifact_root = tmp_path
    row.set_generating(True)

    source = (
        '需要直说的问题\n\n'
        '1. **工程收口很混乱，这是最大的扣分项。**\n'
        '   - 根目录混着 `atelier.html` 文件。\n'
        '2. **文档与现实存在版本漂移。**\n'
    )
    row._append_markdown(source, done=False, live=True)
    QThreadPool.globalInstance().waitForDone(3000)
    QTest.qWait(80)
    settle(app)

    plain = row.body.toPlainText()
    assert '**' not in plain, plain
    assert '`' not in plain, plain
    assert row.body._inline_codes, '行内代码胶囊应在流式期就已绘出'

    blocks = []
    block = row.body.document().firstBlock()
    found_bold = False
    found_link = False
    while block.isValid():
        blocks.append((block.text(), block.textList() is not None))
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid():
                fmt = frag.charFormat()
                if '工程收口' in frag.text() and fmt.fontWeight() >= 600:
                    found_bold = True
                if 'atelier.html' in frag.text() and fmt.isAnchor():
                    found_link = True
                    assert fmt.anchorHref().startswith('file:///')
            it += 1
        block = block.next()
    assert any(is_list and '工程收口' in text for text, is_list in blocks), blocks
    assert any(is_list and 'atelier.html' in text for text, is_list in blocks), blocks
    assert found_bold, '列表内的加粗应在流式期生效'
    assert found_link, '相对路径文件链接应在流式期探测完成后立刻变为可点锚点'

    # 结束时不应对已标注过的链接重复整篇重扫，也不应重解析已一致的活尾。
    annotate = Mock(wraps=row._annotate_links)
    monkeypatch.setattr(row, '_annotate_links', annotate)
    parses = row._markdown_stream.parses
    live_blocks = list(blocks)
    row._append_markdown('', done=True, live=False)
    row.set_generating(False)
    settle(app)
    assert row._markdown_stream.parses == parses
    assert annotate.call_count == 0, '流式期已补标的链接在结束时不应再次整篇重标'

    done_blocks = []
    block = row.body.document().firstBlock()
    while block.isValid():
        done_blocks.append((block.text(), block.textList() is not None))
        block = block.next()
    assert done_blocks == live_blocks


def test_live_table_renders_before_turn_end(rows, app):
    from PySide6.QtGui import QTextTable

    row = rows()
    row.set_generating(True)
    row._append_markdown('| 项 | 状态 |\n| --- | --- |\n| 渲染 | 实时 |\n', done=False, live=True)
    settle(app)
    tables = [f for f in row.body.document().rootFrame().childFrames() if isinstance(f, QTextTable)]
    assert len(tables) == 1
    assert '实时' in row.body.toPlainText()


def test_live_markdown_throttle_flushes_on_timer(rows, app):
    row = rows()
    row.set_generating(True)
    row._append_markdown('1. **标题**\n   - 初始内容', done=False, live=True)
    assert row._markdown_stream._live_rich_tail
    # 立即追加同一行文本会命中节流，并启动单次收口定时器。
    row._append_markdown('补充尾巴', done=False, live=True)
    assert row._markdown_stream._live_rich_deferred
    QTest.qWait(90)
    settle(app)
    assert not row._markdown_stream._live_rich_deferred
    assert '补充尾巴' in row.body.toPlainText()
