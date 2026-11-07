"""CODEX-HANDOFF.md: schema checks and the eight acceptance criteria.

Native Qt metrics are recorded as JUnit properties. No model/network request
is needed: transport tests run an isolated stdio JSON-RPC peer.
"""
import base64
from copy import deepcopy
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest
from jsonschema import Draft7Validator
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.desktop.chat.desktop_conversations import DesktopConversationView
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.llm import Message, ToolUseBlock, ToolResultBlock
from codepulse.tool import Result
from codepulse.render.typewriter import advance
from codepulse.stream.adapt import adapt
from codepulse.stream.reduce import initialState, reduce
from codepulse.stream_markdown import splitStable, stable_cut, UTF8Stream
from codepulse.transport.codex_client import CodexClient, decline_result, resolve_codex

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def view(app):
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    transcript = ChatTranscript()
    layout.addWidget(transcript)
    host.resize(700, 600)
    host.show()
    transcript.set_busy(True)
    transcript.start_message('assistant', created_at=1)
    app.processEvents()
    yield transcript
    host.close()
    host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def until(predicate, timeout=3000):
    deadline = time.monotonic()+timeout/1000
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(2)
    assert predicate(), 'condition timed out'


def notification(method, **params):
    message = {'method': method, 'params': params}
    schema = json.loads((ROOT/'schema/ServerNotification.json').read_text())
    variant = next(v for v in schema['oneOf'] if v['properties']['method']['enum'] == [method])
    Draft7Validator({**variant, 'definitions': schema['definitions']}).validate(message)
    return message


def test_01_render_commits_less_than_one_third_source_frames(view, record_property):
    row = view.current
    answer = ('流式界面将网络事件与绘制解耦，先收集短时间内的增量，再在下一帧更新可见内容。'
              '当模型一次返回较长片段时，打字机按剩余积压量加速追赶，同时保留完整原文。'
              '用户向上阅读已有内容时，新的输出继续进入缓冲区，并提供回到底部的入口。'*20)[:1200]
    frames = len(answer)
    assert frames >= 300
    for index, character in enumerate(answer):
        row.append(character)
        if index % 10 == 9:
            QTest.qWait(2)
    row.stream.finish()
    until(lambda: not row.stream.pending())
    assert row.body.toPlainText() == answer
    assert row.stream.flushes < frames/3
    record_property('source_frames', frames)
    record_property('render_commits', row.stream.flushes)
    record_property('characters', len(row.body.toPlainText()))


def test_02_first_character_under_100ms(view, record_property):
    started = time.perf_counter()
    view.current.append('首字到达之后开始按积压量追赶。'*50)
    until(lambda: bool(view.current.body.toPlainText()), 100)
    elapsed = (time.perf_counter()-started)*1000
    record_property('first_character_ms', round(elapsed, 3))
    assert elapsed <= 100
    assert len(view.current.body.toPlainText()) < len(view.current.stream.state.blocks[0].buf)


def test_03_long_answer_scroll_frame_budget(view, app, record_property):
    row = view.current
    row.append(('长回答中已经闭合的段落应冻结。'*15+'\n\n')*60)
    row.stream.flush()  # Warm up a 15k-character document, not an empty view.
    app.processEvents()
    parses = row._markdown_stream.parses
    samples = []
    for index in range(90):
        started = time.perf_counter()
        row.append('追加文字')
        row.stream.flush()
        bar = view.verticalScrollBar()
        bar.setValue(max(0, bar.maximum()-index*30))
        view.viewport().update()
        app.processEvents()
        samples.append(time.perf_counter()-started)
    p95 = sorted(samples)[int(len(samples)*.95)]
    record_property('characters', len(row._md_text))
    record_property('p95_frame_ms', round(p95*1000, 3))
    record_property('equivalent_fps', round(1/p95, 2))
    assert row._markdown_stream.parses == parses
    assert p95 <= 1/55


@pytest.mark.parametrize('ending', ['\n```', '\n```\n'])
def test_04_fence_highlight_has_zero_geometry_shift(view, app, ending, record_property):
    row = view.current
    row.append('```python\nfrom pathlib import Path\n\nvalue = 42\nprint(value)')
    row.stream.flush()
    app.processEvents()

    def geometry():
        doc = row.body.document()
        return [doc.documentLayout().blockBoundingRect(doc.findBlockByNumber(i)) for i in range(doc.blockCount())]

    before = geometry()
    row.append(ending)
    row.stream.flush()
    app.processEvents()
    assert geometry() == before
    assert not row._md_pending
    record_property('shifted_blocks', 0)


def test_05_scroll_up_retains_viewport_without_a_bottom_button(view, app):
    row = view.current
    row.append(('可滚动的长段落。'*20+'\n\n')*40)
    row.stream.flush()
    for _ in range(5):
        app.processEvents()
    bar = view.verticalScrollBar()
    assert bar.maximum() > 500
    bar.setValue(bar.maximum()//3)
    before = bar.value()
    assert not view.follow_bottom
    row.append('新内容继续到达。'*300)
    row.stream.flush()
    for _ in range(5):
        app.processEvents()
    assert bar.value() == before
    assert view.findChild(QWidget, 'jumpToBottom') is None
    # Starting another assistant item must also preserve a user's scroll.
    view.start_message('assistant', '下一条消息')
    app.processEvents()
    assert not view.follow_bottom
    assert view.findChild(QWidget, 'jumpToBottom') is None


def test_06_caret_is_absent_and_finish_settles_after_reveal(view, record_property):
    row = view.current
    row.append('完成')
    until(lambda: not row.stream.pending() and row.body.toPlainText() == '完成')
    assert row.body.cursorWidth() == 0
    started = time.perf_counter()
    row.stream.finish()
    assert row.stream.finish_timer.isActive()
    QTest.qWait(190)
    assert row.stream.finish_timer.isActive()
    assert row.body.cursorWidth() == 0
    until(lambda: not row.stream.finish_timer.isActive(), 150)
    elapsed = (time.perf_counter()-started)*1000
    record_property('finish_settle_ms', round(elapsed, 3))
    assert 200 <= elapsed <= 300
    assert row.body.cursorWidth() == 0


@pytest.mark.parametrize(('source', 'stable', 'tail'), [
    ('hello\nworld', 'hello\nworld', ''),
    ('正文里有 ``` 行内说明', '正文里有 ``` 行内说明', ''),
    ('前文\n```py\nx=1', '前文\n', '```py\nx=1'),
    ('```py\nx=1\n```\n后文', '```py\nx=1\n```\n后文', ''),
    ('```\na\n```\n中间\n```js\nb', '```\na\n```\n中间\n', '```js\nb'),
])
def test_07_split_stable_including_inline_backticks(source, stable, tail):
    assert splitStable(source) == (stable, tail)
    assert stable_cut('正文里的 ``` 不开围栏。\n\n尾部') == len('正文里的 ``` 不开围栏。\n\n')


def test_07_reducer_is_idempotent_for_every_delivery_and_preserves_equal_deltas():
    events = [
        {'t': 'phase', 'phase': 'preparing'},
        {'t': 'text.delta', 'text': '哈', 'itemId': 'text'},
        {'t': 'text.delta', 'text': '哈', 'itemId': 'text'},
        {'t': 'thought.delta', 'text': '思考', 'itemId': 'reason'},
        {'t': 'tool.start', 'id': 'tool', 'title': 'command', 'kind': 'execute', 'status': 'pending'},
        {'t': 'tool.update', 'id': 'tool', 'output': 'line 1\n', 'status': 'in_progress'},
        {'t': 'tool.update', 'id': 'tool', 'output': 'line 2\n', 'title': 'new title', 'status': 'completed'},
        {'t': 'plan.set', 'steps': [{'title': '完成', 'status': 'completed'}]},
        {'t': 'usage', 'used': 100, 'size': 1000, 'byCat': {'tools': 20}},
        {'t': 'usage', 'used': 0, 'size': 0},
        {'t': 'title', 'title': '会话标题'},
        {'t': 'error', 'message': '断开连接'},
        {'t': 'turn.end', 'reason': 'error'},
    ]
    saved = deepcopy(events)
    state = initialState
    for event in events:
        state = reduce(state, event)
        assert reduce(state, event) is state
    final = state
    for event in events:
        state = reduce(state, event)
    assert state is final
    assert events == saved
    assert state.blocks[0].buf == '哈哈'
    tool = next(b for b in state.blocks if b.id == 'tool')
    assert (tool.buf, tool.title, tool.status) == ('line 1\nline 2\n', 'new title', 'completed')
    assert state.usage == (100, 1000, (('tools', 20),))


def test_adapter_schema_names_and_terminal_output_snapshot_are_correct():
    scope = {'threadId': 'thread', 'turnId': 'turn'}
    item = {'id': 'tool', 'type': 'commandExecution', 'command': 'echo ok',
            'commandActions': [], 'cwd': 'C:\\work', 'status': 'inProgress'}
    messages = [
        notification('item/started', **scope, item=item, startedAtMs=1),
        notification('item/commandExecution/outputDelta', **scope, itemId='tool', delta='ok\n'),
        notification('item/completed', **scope, completedAtMs=2,
                     item={**item, 'status': 'completed', 'aggregatedOutput': 'ok\n', 'exitCode': 0}),
        notification('thread/name/updated', threadId='thread', threadName='正确标题'),
    ]
    saved = deepcopy(messages)
    state = initialState
    for message in messages:
        for event in adapt(message, state):
            state = reduce(state, event)
    assert messages == saved
    assert state.blocks[0].buf == 'ok\n'
    assert state.title == '正确标题'
    assert adapt(messages[-1]) == [{'t': 'title', 'title': '正确标题'}]


def test_plan_usage_and_status_use_generated_schema():
    scope = {'threadId': 'thread', 'turnId': 'turn'}
    plan = notification('turn/plan/updated', **scope, plan=[{'step': '构建', 'status': 'inProgress'}])
    assert adapt(plan) == [{'t': 'plan.set', 'steps': [{'title': '构建', 'status': 'in_progress'}]}]
    breakdown = {'inputTokens': 50, 'outputTokens': 10, 'cachedInputTokens': 20, 'reasoningOutputTokens': 5, 'totalTokens': 60}
    usage = notification('thread/tokenUsage/updated', **scope, tokenUsage={'last': breakdown, 'total': breakdown, 'modelContextWindow': 1000})
    assert adapt(usage)[0]['used'] == 60
    status = notification('thread/status/changed', threadId='thread', status={'type': 'active', 'activeFlags': []})
    assert adapt(status) == [{'t': 'phase', 'phase': 'preparing'}]


def test_catchup_formula_and_utf8_eof_flush():
    assert advance(0, 800) == 100
    assert advance(799, 800) == 800
    decoder = UTF8Stream()
    data = '中文 🧑🏽‍💻'.encode('utf-8')
    assert ''.join(decoder.feed(data[i:i+1]) for i in range(len(data)))+decoder.finish() == '中文 🧑🏽‍💻'
    decoder = UTF8Stream()
    assert decoder.feed(b'\xe4\xb8') == ''
    assert decoder.finish() == '\ufffd'


def test_process_base64_chunks_and_finished_cards_keep_all_output(view):
    row = view.current
    data = '中文'.encode('utf-8')
    for chunk in (data[:2], data[2:4], data[4:]):
        row.stream.notification(notification('process/outputDelta', processHandle='process', stream='stdout',
            deltaBase64=base64.b64encode(chunk).decode('ascii'), capReached=False))
    row.stream.notification(notification('process/exited', processHandle='process', exitCode=0,
        stdout='', stderr='', stdoutCapReached=False, stderrCapReached=False))
    row.stream.flush()
    record = row.activity.records['process']
    assert record.output == '中文'
    assert record.kind.text() == '运行'
    assert record.state == 'end' and not record.failed
    assert not record.dot.pixmap().isNull()


def test_completed_process_is_hidden_and_late_tools_do_not_reopen_it(view):
    row = view.current
    view.start_activity(time.monotonic())
    row.stream.thinking('思考的内容')
    row.stream.feed([{'t': 'plan.set', 'steps': [{'title': '检查结果', 'status': 'completed'}]}])
    row.stream.flush()
    thought = next(iter(row.activity._thought_rows.values()))
    # 流式中的思考块就地展开；本轮结束后按 ActivityThought 的约定收起，但仍留在原位。
    assert thought.toggle.isChecked()
    assert row.activity.process_content.isVisible()
    assert row.stream.state.plan == (('检查结果', 'completed'),)
    assert not hasattr(row, 'plan_card')
    row.activity.finish()
    assert not thought.toggle.isChecked()
    assert row.activity.process_content.isHidden()
    assert row.activity.summary_toggle.isVisible()
    assert not row.activity.activities_toggle.isVisible()
    assert '5 字' in thought.toggle.accessibleDescription()
    # A buffered tool commit after completion must not reopen the process.
    row.stream.feed([
        {'t': 'tool.start', 'id': 'late', 'title': 'TaskGet', 'kind': 'other', 'status': 'in_progress'},
        {'t': 'tool.update', 'id': 'late', 'output': 'kept', 'status': 'completed'},
    ])
    row.stream.flush()
    assert row.activity.process_content.isHidden()
    row.activity.summary_toggle.click()
    row.activity.activities_toggle.click()
    assert row.activity.records['late'].isVisible()
    assert row.activity.records['late'].output == 'kept'
    assert next(iter(row.activity._thought_rows.values())).isVisible()


@pytest.mark.parametrize('after_tool', ['', '补充说明也应保持可见。'])
@pytest.mark.parametrize('buffered', [False, True])
def test_tool_narration_is_folded_without_losing_final_answer_or_copy(view, after_tool, buffered):
    row = view.current
    view.start_activity(time.monotonic())
    answer = '你好！我在这里，可以帮你检查代码。'
    row.append(answer)
    if not buffered:
        row.stream.flush()
        assert row.body.isVisible() and row.body.toPlainText() == answer
    row.stream.tool(ToolEvent('task', 'TaskGet', {}, ToolPhase.START))
    row.stream.tool(ToolEvent('task', 'TaskGet', {}, ToolPhase.END, Result('done', False)))
    if not buffered:
        row.stream.flush()
        assert row.activity.sealed_text() == answer
    if after_tool:
        row.append(after_tool)
    row.activity.finish()
    view.set_busy(False)
    until(lambda: not row.stream.pending() and not row.stream.timer.isActive())
    QTest.qWait(300)  # The final phase transition must leave the answer intact.
    assert row._md_text == after_tool
    assert row.body.toPlainText() == after_tool
    if after_tool:
        assert row.body.isVisible()
    row.activity.summary_toggle.click()
    if after_tool:
        assert row.body.isVisible()
    assert row.copy_text() == answer+('\n\n'+after_tool if after_tool else '')
    assert row.activity.process_content.isHidden()
    assert row.activity.sealed_text() == answer
    row.activity.activities_toggle.click()
    assert row.activity._runs[0]['browser'].isVisible()


@pytest.mark.parametrize('after_tool', ['', '后续回答也保留。'])
def test_history_restores_tool_narration_in_collapsed_process(view, after_tool):
    answer = '工具调用前已经显示的回答。'
    history = [
        Message('user', '你好'),
        Message('assistant', answer, tool_uses=[ToolUseBlock('task', 'TaskGet', {})]),
        Message('user', '', tool_results=[ToolResultBlock('task', 'done')]),
    ]
    if after_tool:
        history.append(Message('assistant', after_tool))
    owner = SimpleNamespace(window=SimpleNamespace(show_thinking=True))
    with view.restore_batch():
        list(DesktopConversationView._iter_build_conversation(owner, transcript=view,
            conversation=SimpleNamespace(history=history)))
    QApplication.processEvents()
    row = view.current
    assert row._md_text.strip() == after_tool
    assert row.body.toPlainText().strip() == after_tool
    if after_tool:
        assert row.body.isVisible()
    row.activity.summary_toggle.click()
    if after_tool:
        assert row.body.isVisible()
    assert row.activity.sealed_text() == answer
    assert row.copy_text().split() == (answer+' '+after_tool).split()
    assert row.activity.process_content.isHidden()
    row.activity.activities_toggle.click()
    assert row.activity._runs[0]['browser'].isVisible()


@pytest.mark.parametrize('completed', [False, True])
def test_08_schema_network_error_is_visible_without_waiting_for_disconnect(view, completed):
    if completed:
        view.current.append('已有的回答')
        view.current.stream.flush()
        view.current.stream.finish()
        assert view.current.stream.finish_timer.isActive()
    client = CodexClient(view)
    view.bind_codex(client, 'thread')
    client.notificationReceived.emit(notification('error', threadId='thread', turnId='turn',
        error={'message': '网络连接已中断'}, willRetry=False))
    # 错误不再混进正文：单独的失败卡片承载诊断，「继续尝试」挂在卡片上。
    assert '网络连接已中断' in view.current.failure_card.details.text()
    assert view.current.stream.state.phase == 'error'
    assert not view.current.stream.finish_timer.isActive()
    assert view.current.body.cursorWidth() == 0
    assert not view.busy


def test_model_requesting_is_synthesized_only_without_increments(view):
    view.start_activity(time.monotonic())
    QTest.qWait(650)
    assert view.current.stream.state.agent_phase == 'model_requesting'
    assert view.activity().phase_label.isVisible()
    view.current.append('首字')
    until(lambda: not view.current.stream.pending())
    assert view.current.stream.state.agent_phase == 'model_streaming'
    assert not view.current.stream.requesting.isActive()


@pytest.mark.parametrize(('method', 'schema_name'), [
    ('item/commandExecution/requestApproval', 'CommandExecutionRequestApprovalResponse'),
    ('item/fileChange/requestApproval', 'FileChangeRequestApprovalResponse'),
    ('applyPatchApproval', 'ApplyPatchApprovalResponse'),
    ('execCommandApproval', 'ExecCommandApprovalResponse'),
    ('item/tool/requestUserInput', 'ToolRequestUserInputResponse'),
    ('item/permissions/requestApproval', 'PermissionsRequestApprovalResponse'),
    ('mcpServer/elicitation/request', 'McpServerElicitationRequestResponse'),
    ('item/tool/call', 'DynamicToolCallResponse'),
])
def test_approval_replies_validate_against_schema(method, schema_name):
    schema = json.loads((ROOT/'schema'/f'{schema_name}.json').read_text())
    Draft7Validator(schema).validate(decline_result(method))


def test_08_stdio_disconnect_surfaces_error_in_bound_ui(view, monkeypatch, tmp_path):
    # A real child process writes an approval, waits for its matching response,
    # then drops the connection in the middle of a streamed turn.
    script = tmp_path/'peer.py'
    script.write_text('''import json, sys
def send(value):
 print(json.dumps(value, ensure_ascii=False), flush=True)
for line in sys.stdin:
 m=json.loads(line)
 if m.get('method')=='initialize':
  send({'id':m['id'],'result':{'userAgent':'test'}})
 elif m.get('method')=='initialized':
  send({'method':'turn/started','params':{'threadId':'thread','turn':{'id':'turn','items':[],'status':'inProgress'}}})
  send({'method':'item/agentMessage/delta','params':{'threadId':'thread','turnId':'turn','itemId':'text','delta':'partial answer'}})
  send({'id':'approval','method':'item/tool/requestUserInput','params':{'threadId':'thread','turnId':'turn','itemId':'q','questions':[],'isBlocking':True}})
 elif m.get('id')=='approval':
  assert m['result']=={'answers':{}}
  sys.exit(7)
''', encoding='utf-8')
    monkeypatch.setattr('codepulse.transport.codex_client.resolve_codex', lambda _: (sys.executable, ['-X', 'utf8', str(script)]))
    client = CodexClient(view)
    errors = []
    client.failed.connect(errors.append)
    view.bind_codex(client, 'thread')
    client.start(tmp_path)
    # 真子进程起服务：并发跑或冷启动时 5s 可能不够（失败只反映机器忙，不反映被测逻辑）。
    until(lambda: bool(errors), 20000)
    assert '连接已断开' in errors[-1]
    assert view.current.stream.state.phase == 'error'
    # 卡片把传输层异常归一成给用户看的网络故障文案，原始 detail 留在 errors 里。
    assert '网络连接失败' in view.current.failure_card.details.text()
    assert 'partial answer' in view.current.body.toPlainText()
    assert not view.busy
    client.close()


def test_windows_npm_launcher_resolves_without_shell(tmp_path, monkeypatch):
    launcher = tmp_path/'codex.cmd'
    launcher.write_text('@echo off')
    script = tmp_path/'node_modules/@openai/codex/bin/codex.js'
    script.parent.mkdir(parents=True)
    script.write_text('// npm entry')
    monkeypatch.setattr('codepulse.transport.codex_client.shutil.which', lambda _: 'C:/node/node.exe')
    program, args = resolve_codex(str(launcher))
    assert program == 'C:/node/node.exe'
    assert args == [str(script)]
