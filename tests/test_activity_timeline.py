"""Activity hierarchy, chronological thoughts, and deferred result delivery."""
import time

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ActivityThought, ChatMessage, RowTitle
from codepulse.preferences import Preferences
from codepulse.tool import Result


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(params=['light', 'dark'])
def row(app, request):
    before = theme.current()
    theme.set_theme(request.param)
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    message = ChatMessage('assistant', '')
    message.apply_appearance(Preferences(theme=request.param))
    layout.addWidget(message)
    layout.addStretch()
    host.resize(740, 680)
    host.show()
    message.set_width(700)
    yield message
    host.close()
    host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    theme.set_theme(before)


def tool(row, key, name='read', arguments=None, failed=False):
    row.stream.tool(ToolEvent(key, name, arguments or {'path': key+'.py'}, ToolPhase.END,
                              Result('output '+key, failed)), immediate=True)


def test_intermediate_failure_stays_collapsed_and_can_be_inspected_after_recovery(row, app):
    import json
    command = {'command': 'python visual_check.py'}
    row.stream.tool(ToolEvent('first', 'run', command, ToolPhase.START), immediate=True)
    failed_output = json.dumps({'stdout': 'game started', 'stderr': 'UnicodeEncodeError: gbk', 'exit_code': 1})
    row.stream.tool(ToolEvent('first', 'run', command, ToolPhase.END, Result(failed_output, True)), immediate=True)
    failed = row.activity.records['first']
    assert failed.failed and not failed.toggle.isChecked() and failed.details.isHidden()
    # 退出码与 stderr 留在折叠详情里，标题不复述。
    assert '退出码' not in failed.toggle.text() and 'UnicodeEncodeError' not in failed.toggle.text()
    tool(row, 'retry', 'run', command)
    row.append('验证通过。')
    row.stream.flush(animate=False)
    row.activity.finish(elapsed_seconds=3)
    assert not failed.toggle.isChecked() and failed.details.isHidden()
    assert '退出码' not in failed.toggle.text()
    assert row.activity._outcome == '已完成'
    row.activity.summary_toggle.click()
    failed.toggle.click()
    app.processEvents()
    assert failed.toggle.isChecked() and not failed.details.isHidden()
    assert 'UnicodeEncodeError' in failed.output
    assert 'game started' in failed._card.findChild(QPlainTextEdit, 'shellToolOutput').toPlainText()


def test_failure_reason_survives_lazy_history_replay_and_refolding(row, app):
    reason = '浏览器只接受不含账号密码的 HTTP/HTTPS 网址'
    row.stream.begin_history()
    row.stream.tool(ToolEvent('saved-error', 'browser', {'url': 'file:///C:/x.html'}, ToolPhase.END,
                              Result(Result(reason, True, 'automation_error').to_content(), True)))
    row.stream.text('已改用本地 HTTP 地址完成验证。')
    row.stream.replaying_history = False
    row.stream.flush()
    row.activity.finish(elapsed_seconds=8)
    assert row.activity._deferred_stream is row.stream and not row.activity._records
    row.activity.summary_toggle.click()
    app.processEvents()
    record = row.activity.records['saved-error']
    assert record.isVisible() and reason in record.toggle.text()
    assert not record.toggle.isChecked() and record._card is None
    row.activity.summary_toggle.click()
    row.activity.summary_toggle.click()
    assert reason in record.toggle.text() and record.output.startswith('{')


def test_visible_activity_labels_do_not_repeat_as_hover_tips(row, app):
    row.stream.thinking('先检查项目入口。')
    row.stream.flush()
    tool(row, 'read', arguments={'path': 'pom.xml'})
    activity = row.activity
    activity.finish(elapsed_seconds=5)
    activity.summary_toggle.click()
    app.processEvents()
    thought = next(iter(activity._thought_rows.values()))
    tool_toggle = activity.records['read'].toggle
    tool_text_left = tool_toggle.mapTo(row, QPoint(tool_toggle._text_left(), 0)).x()
    assert activity.activities_toggle.isHidden()
    assert thought.toggle.mapTo(row, QPoint(thought.toggle._text_left(), 0)).x() == tool_text_left
    for button in (activity.summary_toggle,
                   thought.toggle, activity.records['read'].toggle):
        assert not button.toolTip()
        assert button.accessibleName() or button.accessibleDescription() or button.text()


def test_tool_tip_only_previews_clipped_content_and_tracks_row_width(app):
    title = RowTitle()
    title.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    title.resize(180, title.height())
    title.show()
    title.set_row('read', 'src/main/resources/application.properties')
    assert len(title.toolTip().splitlines()) <= 2
    assert '点击' not in title.toolTip()
    title.resize(1000, title.height())
    app.processEvents()
    assert not title.toolTip()
    title.set_row('run', 'echo JAVA_HOME=%JAVA_HOME% & dir /b "C:\\Program Files\\Java" ' * 10)
    assert len(title.toolTip().splitlines()) == 2
    assert title.toolTip().splitlines()[1].endswith('…')
    title.set_row(title.verb, title.arguments, opened=True)
    assert not title.toolTip()
    title.close()
    title.deleteLater()


def test_weather_defaults_to_group_summary_and_only_opens_raw_data_on_own_click(row, app):
    tool(row, 'weather', 'get_weather', {'city': '玉林', 'province': '广西'})
    row.append('天气正文。')
    activity = row.activity
    activity.finish(elapsed_seconds=29)
    app.processEvents()
    assert activity.summary_toggle.isVisible() and not activity.summary_toggle.expanded
    assert row.body.isVisible() and row.footer_slot.isVisible()
    assert not activity.activities_toggle.isVisible()
    activity.summary_toggle.click()
    assert row.body.isVisible() and row.footer_slot.isVisible()
    assert activity.activities_toggle.isHidden()
    assert activity.activities_toggle.text() == '查询了天气'
    assert activity.process_content.isVisible()
    record = activity.records['weather']
    assert record.isVisible() and not record.details.isVisible()
    # 动作与参数分两段画（不再用「·」拼成一句），但两者都留在这一行上。
    assert record.toggle.verb == '已查询天气' and record.toggle.arguments == '玉林'
    record.toggle.click()
    assert record.details.isVisible() and '"province": "广西"' in record.content.toPlainText()
    activity.summary_toggle.click()
    assert activity.isHidden() and row.body.isVisible()
    activity.summary_toggle.click()
    assert activity.process_content.isVisible() and record.details.isVisible()
    assert row.body.toPlainText() == '天气正文。'


def test_thought_deltas_stay_with_their_own_block_between_tools(row, app):
    row.add_activity(time.monotonic())
    row.stream.feed([{'t': 'thought.delta', 'itemId': 'first', 'text': '先检查。'}])
    row.stream.flush()
    row.stream.feed([{'t': 'thought.delta', 'itemId': 'first', 'text': '补充。'}])
    row.stream.flush()
    tool(row, 'read')
    row.stream.feed([{'t': 'thought.delta', 'itemId': 'second', 'text': '**再核对**。'}])
    row.stream.flush()
    tool(row, 'edit', 'edit')
    activity = row.activity
    activity.finish(elapsed_seconds=8)
    activity.summary_toggle.click()
    app.processEvents()
    widgets = [activity.tools.itemAt(i).widget() for i in range(activity.tools.count())]
    first, second = activity._thought_rows.values()
    assert widgets == [first, activity.records['read'], second, activity.records['edit']]
    assert first.text == '先检查。补充。' and second.text == '**再核对**。'
    # Completed live thoughts keep their place and text, but close their details.
    assert first.browser is not None and second.browser is not None
    assert not first.toggle.isChecked() and not second.toggle.isChecked()
    assert first.browser.isHidden() and second.browser.isHidden()
    first.toggle.click()
    second.toggle.click()
    assert first.browser is not None and second.browser is not None
    assert first.browser.toPlainText() == '先检查。补充。'
    assert second.browser.toPlainText() == '再核对。'
    assert first.isVisible() and second.isVisible()
    assert first.browser.isVisible() and second.browser.isVisible()
    second.toggle.click()
    assert second.browser.isHidden()
    second.toggle.click()
    assert second.browser.isVisible()
    assert first.browser.isVisible()


def test_collapsed_thoughts_keep_tool_rows_close_together(row, app):
    row.add_activity(time.monotonic())
    row.stream.feed([{'t': 'thought.delta', 'itemId': 'compact', 'text': '检查入口。'}])
    row.stream.flush()
    tool(row, 'compact-read')
    activity = row.activity
    thought = activity._thought_rows['compact']
    thought.set_completed()
    app.processEvents()
    margins = thought.layout().contentsMargins()
    assert margins.top() == margins.bottom() == 4
    assert thought.sizeHint().height() <= thought.toggle.sizeHint().height() + 8


@pytest.mark.parametrize('replay', [False, True])
def test_only_the_recovered_failure_is_hidden_live_and_in_lazy_history(row, app, replay):
    """两种"不占行"的理由要分开：只读尝试按计数折起来，恢复过的失败按恢复收起来。"""
    if replay:
        row.stream.begin_history()
    else:
        row.add_activity(time.monotonic())
        row.stream.tool(ToolEvent('quiet', 'read', {'path': 'a.txt'}, ToolPhase.START), immediate=True)
        assert not row.activity.records['quiet'].isHidden()
    result = Result('missing file diagnostics', True, 'file_not_found')
    row.stream.tool(ToolEvent('quiet', 'read', {'path': 'a.txt'}, ToolPhase.END,
                             result, 'failed'), immediate=not replay)
    row.stream.tool(ToolEvent('other', 'read', {'path': 'b.txt'}, ToolPhase.END,
                             Result('other file'), 'completed'), immediate=not replay)
    if not replay:
        record = row.activity.records['quiet']
        # 还没有同参重试：它只是被折进「另有 N 项未成功」，不是"已恢复"。
        assert record.isHidden() and record._aggregated and not record._recovered_failure
        assert record.toggle.verb.startswith('未完成')
    row.stream.tool(ToolEvent('retry', 'read', {'path': 'a.txt'}, ToolPhase.END,
                             Result('recovered file'), 'completed'), immediate=not replay)
    if replay:
        row.stream.replaying_history = False
        row.stream.flush()
    activity = row.activity
    assert activity._history_tool_names() == ['read', 'read']
    assert activity.has_details()
    activity.ensure_history_details()
    record = activity.records['quiet']
    assert record.isHidden() and record.failed and record._recovered_failure
    activity.finish(elapsed_seconds=3)
    activity.summary_toggle.click()
    if activity.timeline and activity.timeline.batches:
        for batch in activity.timeline.batches:
            if not batch.button.expanded:
                batch.button.click()
            for sub in batch.explore_groups.values():
                if not sub.expanded:
                    sub.button.click()
    activity.apply_layout()
    app.processEvents()
    assert record.isHidden()
    assert not activity.records['retry'].isHidden()
    assert row.stream.native_tools['quiet'].result is result


def test_browser_cleanup_does_not_create_a_visible_activity_summary(row, app):
    row.add_activity(time.monotonic())
    row.stream.tool(ToolEvent('cleanup', 'browser', {'action': 'close'}, ToolPhase.END,
                             Result('{"status":"ok","closed":true}', False)), immediate=True)
    activity = row.activity
    assert activity.records['cleanup'].isHidden()
    assert not activity.has_details() and activity._history_tool_names() == []
    activity.finish(elapsed_seconds=3)
    app.processEvents()
    assert not activity.summary_toggle.has_details
    assert activity.activities_toggle.isHidden()
    assert '控制浏览器' not in activity.activities_toggle.text()
    assert row.stream.native_tools['cleanup'].result.content == '{"status":"ok","closed":true}'


def test_process_paragraphs_separate_tool_groups_without_bold(row, app):
    row.append('先检查 **页面文件**，再核对运行结果。')
    tool(row, 'first', 'search', {'pattern': 'style', 'path': 'page.html'})
    tool(row, 'second', 'run', {'command': 'check page'})
    row.append('文件结构完整，接下来检查 **预览方式**。')
    tool(row, 'third', 'read', {'path': 'page.html'})
    row.append('**最终结果**已确认。')
    row.stream.finish()
    activity = row.activity
    activity.finish(elapsed_seconds=5)
    activity.summary_toggle.click()
    app.processEvents()
    first, second = (run['browser'] for run in activity._runs)
    top = lambda widget: widget.mapTo(activity.process_content, QPoint()).y()
    record1, record2 = activity.records['first'], activity.records['second']
    assert top(record2) - (top(record1) + record1.height()) <= 8
    assert top(second) + second.viewport().geometry().top() - (top(record2) + record2.height()) >= 10
    for run in activity._runs:
        document = run['browser'].document()
        block = document.firstBlock()
        while block.isValid():
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid():
                    assert fragment.charFormat().fontWeight() == 400
                iterator += 1
            block = block.next()
    assert row.body.document().find('最终结果').charFormat().fontWeight() >= 600


def test_streamed_thought_markdown_keeps_regular_weight_after_reopening(row, app):
    row.add_activity(time.monotonic())
    for text in ('**核对结果**\n\n', '## 后续检查\n\n', '- **保留内容**与 `code`\n'):
        row.stream.thinking(text)
        row.stream.flush(animate=False)
    thought = next(iter(row.activity._thought_rows.values()))
    thought.set_completed()
    thought.toggle.click()
    for size in (18, 14):
        row.apply_appearance(Preferences(theme=theme.current(), chat_font_size=size))
        app.processEvents()
        document = thought.browser.document()
        for word in ('核对结果', '后续检查', '保留内容'):
            assert document.find(word).charFormat().fontWeight() == 400
    assert 'code' in thought.browser.toPlainText()


@pytest.mark.parametrize('ending', [{}, {'error': 'offline'}, {'stopped': True}])
def test_late_result_does_not_open_a_closed_group_or_its_details(row, ending):
    tool(row, 'one', failed=bool(ending.get('error')))
    activity = row.activity
    activity.finish(elapsed_seconds=5, **ending)
    if activity._history_expanded:
        activity.summary_toggle.click()
    else:
        activity.summary_toggle.click()
        activity.summary_toggle.click()
    row.stream.feed([
        {'t': 'tool.start', 'id': 'late', 'title': 'read', 'kind': 'read', 'status': 'in_progress'},
        {'t': 'tool.update', 'id': 'late', 'output': 'output late', 'status': 'completed'},
    ])
    row.stream.flush()
    assert activity.isHidden() and activity.process_content.isHidden()
    if ending:
        # Failed and cancelled streams are sealed. A late pair cannot resurrect them.
        assert 'late' not in activity.records
    else:
        assert not activity.records['late'].toggle.isChecked()
        assert activity.records['late'].output == 'output late'
    row.append('迟到的最终正文。')
    row.stream.flush()
    assert activity.isHidden() and activity.summary_toggle.isVisible()
    activity.summary_toggle.click()
    assert activity.activities_toggle.isHidden() and activity.process_content.isVisible()


def test_summary_uses_actual_operations_deduplicates_and_keeps_unknown_tools(row):
    row.stream.thinking('检查完成后执行操作。')
    row.stream.flush()
    tool(row, 'a', 'run', {'command': 'pwd'})
    tool(row, 'b', 'edit')
    tool(row, 'c')
    tool(row, 'd')
    tool(row, 'e', 'custom_tool')
    row.activity.finish(elapsed_seconds=4)
    assert row.activity.activities_toggle.text() == '运行了命令，编辑了文件，已读取文件等'
    assert row.activity.records['e'].name == 'custom_tool'


def test_summary_compacts_mcp_and_discovery_tools(row):
    tool(row, 'd', 'discover_tools')
    tool(row, 'n1', 'mcp__notion__API-post-search')
    tool(row, 'n2', 'mcp__notion__API-retrieve-a-page')
    tool(row, 't1', 'mcp__tavily__tavily_search')
    row.activity.finish(elapsed_seconds=2)
    assert row.activity.activities_toggle.text() == '调用了 notion、tavily'
    assert row.activity.records['n1'].toggle.verb == '已调用 notion/post-search'
    assert row.activity.records['t1'].toggle.verb == '已调用 tavily/search'


def test_retry_clears_chronological_thought_rows_without_losing_tools(row):
    row.stream.thinking('旧思考')
    row.stream.flush()
    tool(row, 'read')
    activity = row.activity
    activity.reset_reasoning()
    assert not activity._thought_rows and not activity.has_reasoning()
    assert activity.tools.count() == 1 and 'read' in activity.records


def test_empty_turn_has_no_activity_summary(row):
    activity = row.add_activity(time.monotonic())
    row.append('你好。')
    activity.finish(elapsed_seconds=3)
    assert activity.activities_toggle.isHidden()
    assert not activity.summary_toggle.has_details and activity.isHidden()


def test_assistant_tool_disclosure_does_not_measure_full_documents(row, app, monkeypatch):
    from codepulse.desktop.chat import desktop_chat

    row.append('检查结果。')
    tool(row, 'wide-output', 'run', {'command': 'check'})
    record = row.activity.records['wide-output']

    def unexpected_measure(*_):
        pytest.fail('Full-width assistant rows must not clone documents to measure tool output')

    monkeypatch.setattr(desktop_chat, 'natural_text_width', unexpected_measure)
    record.toggle.click()
    app.processEvents()
    assert not record.details.isHidden()
    assert row.column.width() == row._available_width
    record.toggle.click()
    assert record.details.isHidden()


def test_completed_long_thought_stays_bounded_with_internal_scroll(row, app):
    row.stream.thinking('**完整推理**\n\n' * 80)
    row.stream.flush()
    activity = row.activity
    activity.finish(elapsed_seconds=20)
    activity.summary_toggle.click()
    thought = next(iter(activity._thought_rows.values()))
    assert isinstance(thought, ActivityThought) and thought.browser is None
    thought.toggle.click()
    for _ in range(5):
        app.processEvents()
    assert thought.browser.height() > 200
    assert thought.browser.height() <= thought.LIVE_HEIGHT
    assert thought.browser.document().size().height() > thought.browser.height()
    assert thought.browser.verticalScrollBar().maximum() > 0
    assert thought.browser.verticalScrollBar().value() == 0
    assert thought.browser.toPlainText().count('完整推理') == 80


def test_only_current_reasoning_opens_automatically(row, app):
    row.add_activity(time.monotonic())
    row.stream.feed([{'t': 'thought.delta', 'itemId': 'first', 'text': '正在检查入口。'}])
    row.stream.flush()
    activity = row.activity
    first = activity._thought_rows['first']
    assert first.browser.isVisible() and first.toggle.isChecked()
    row.stream.feed([{'t': 'thought.delta', 'itemId': 'second', 'text': '正在核对结果。'}])
    row.stream.flush()
    second = activity._thought_rows['second']
    assert first.completed and first.browser.isHidden()
    assert second.browser.isVisible() and not second.completed
    assert first.toggle.text() == '深度思考'
    assert second.toggle.text() == '思考过程'


@pytest.mark.parametrize('boundary', ['answer', 'tool', 'failed_tool'])
def test_reasoning_closes_at_its_end_before_the_turn_finishes(row, boundary):
    row.add_activity(time.monotonic())
    row.stream.thinking('检查当前状态。')
    row.stream.flush()
    thought = next(iter(row.activity._thought_rows.values()))
    assert thought.browser.isVisible()
    if boundary == 'answer':
        row.append('检查结果。')
        row.stream.flush()
    else:
        tool(row, boundary, failed=boundary == 'failed_tool')
    assert row.activity.running
    assert thought.completed and thought.browser.isHidden()
    assert not thought.toggle.isChecked() and not thought.streaming
    assert thought.text == '检查当前状态。'
    thought.toggle.click()
    assert thought.browser.isVisible()
    assert thought.browser.toPlainText() == '检查当前状态。'
    # A later result/final event must not undo an explicit history expansion.
    row.activity.finish(elapsed_seconds=3)
    row.activity.summary_toggle.click()
    assert thought.toggle.isChecked() and thought.browser.isVisible()


@pytest.mark.parametrize('ending', [{}, {'error': 'offline'}, {'stopped': True}])
def test_finishing_without_tools_also_closes_active_reasoning(row, ending):
    row.add_activity(time.monotonic())
    row.stream.thinking('仍在分析。')
    row.stream.flush()
    thought = next(iter(row.activity._thought_rows.values()))
    assert thought.browser.isVisible()
    row.activity.finish(elapsed_seconds=3, **ending)
    row.activity.summary_toggle.click()
    assert thought.completed and thought.browser.isHidden()
    assert not thought.toggle.isChecked()


def test_collapsing_active_reasoning_is_respected_until_it_ends(row):
    row.add_activity(time.monotonic())
    row.stream.thinking('第一段。')
    row.stream.flush()
    thought = next(iter(row.activity._thought_rows.values()))
    thought.toggle.click()
    row.stream.thinking('第二段。')
    row.stream.flush()
    assert thought.text == '第一段。第二段。'
    assert thought.browser.isHidden() and not thought.toggle.isChecked()
    tool(row, 'read')
    row.stream.thinking('工具之后的新推理。')
    row.stream.flush()
    latest = list(row.activity._thought_rows.values())[-1]
    assert latest is not thought and latest.browser.isVisible()
    assert thought.browser.isHidden()


def test_stream_end_without_new_text_closes_reasoning_immediately(row):
    row.add_activity(time.monotonic())
    row.stream.thinking('推理正文。')
    row.stream.flush()
    thought = next(iter(row.activity._thought_rows.values()))
    assert thought.browser.isVisible()
    row.stream.feed([{'t': 'turn.end', 'reason': 'end_turn'}])
    row.stream.flush()
    # A done-only block update must close it without waiting for UI finalization.
    assert not row.activity._finished
    assert thought.completed and not thought.toggle.isChecked()
    assert thought.browser.isHidden()


def test_long_reasoning_stream_keeps_rendering_after_paragraph_breaks(row):
    """长思考推进稳定段落时，思考宿主必须接受 `_rich` 的完整签名。

    `MarkdownStream._rich` 对正文与思考两种宿主都传 `at_start=`。思考宿主漏收
    这个关键字时抛 TypeError，`flush()` 在写正文之前就断了：界面只剩
    「已完成，用时 N s」，回答区一片空白，重开会话走历史回放又正常。
    """
    row.add_activity(time.monotonic())
    paragraphs = ''.join(f'第 {index} 段推理，接着往下看。\n\n' for index in range(12))
    row.stream.thinking(paragraphs)
    row.stream.flush()
    thought = next(iter(row.activity._thought_rows.values()))
    rendered = thought.browser.toPlainText()
    assert '第 0 段推理' in rendered and '第 11 段推理' in rendered
    # 收尾（done=True）会重排一次尾段，走的是同一条渲染路径。
    row.activity.finish()
    assert '第 11 段推理' in thought.browser.toPlainText()


def test_read_only_failures_fold_into_one_counted_line(row, app):
    """读不到的网页不再各占一行，摘要也不再谎称「读取了网页」。

    用户要的是"查到了什么"。三个域名被本机代理挡掉，模型已经用检索结果答完了，
    同一件事却在摘要、每行、验收记录里各说一遍——这里把它收成一句计数。
    """
    row.add_activity(time.monotonic())
    row.stream.tool(ToolEvent('search', 'web_search', {'query': 'DeepSeek 最新'},
                              ToolPhase.END, Result('{"results": []}')), immediate=True)
    for index, url in enumerate(('https://a.example/', 'https://b.example/', 'https://c.example/')):
        row.stream.tool(ToolEvent(f'fetch{index}', 'web_fetch', {'url': url}, ToolPhase.END,
                                  Result(f'目标解析到 198.18.0.187，本机代理的 fake-ip，请关掉代理或换 DNS {url}',
                                         True, 'web_fetch_error'), 'failed'),
                        immediate=True)
    activity = row.activity
    activity.finish(elapsed_seconds=30)
    app.processEvents()

    # 摘要：只报真的做到了的，内部文本记录仍保留计数；界面上不再额外挂出「另有 N 项未成功」。
    assert activity.activities_toggle.text() == '搜索了网页，另有 3 个网页未读取'
    # 行：三条都不占位，过程区末尾也不再展示聚合行，原始数据仍保留在 records 供内部查证。
    assert all(activity.records[f'fetch{index}'].isHidden() for index in range(3))
    assert activity._aggregate_row is None or activity._aggregate_row.isHidden()
    assert '目标解析到 198.18.0.187' in activity.records['fetch0'].output


def test_a_failed_write_keeps_its_own_row_and_the_entry(row, app):
    """有副作用的失败一条都不能折：那正是"以为改了其实没改"的来源。"""
    row.add_activity(time.monotonic())
    row.stream.tool(ToolEvent('w', 'write', {'path': 'src/app.py'}, ToolPhase.END,
                              Result('磁盘写入失败', True, 'read_error'), 'failed'), immediate=True)
    activity = row.activity
    activity.finish(elapsed_seconds=4)
    app.processEvents()
    record = activity.records['w']
    assert not record.isHidden() and not record._aggregated
    # 没有成功操作时摘要不能变成空行，但也不能再谎报「创建了文件」。
    # 前面没有有效操作时不加「另有」，否则读起来像漏了半句。
    # 已结束的写操作失败应如实标为「未成功」，避免与顶部「已完成」矛盾。
    assert activity.activities_toggle.text() == '有 1 项未成功'
    assert activity._aggregate_row is None


def test_a_turn_that_only_tried_read_only_calls_still_says_what_happened(row, app):
    """整轮只有读不到的网页：摘要不能空着，也不能用「另有」开头。"""
    row.add_activity(time.monotonic())
    for index in range(2):
        row.stream.tool(ToolEvent(f'r{index}', 'read', {'path': f'missing{index}.md'}, ToolPhase.END,
                                  Result('文件未找到', True, 'file_not_found'), 'failed'), immediate=True)
    activity = row.activity
    activity.finish(elapsed_seconds=2)
    app.processEvents()
    assert activity.activities_toggle.text() == '有 2 项未成功'
    assert activity.has_details()


def test_edit_mismatch_keeps_diagnostic_out_of_stream_title(row, app):
    row.add_activity(time.monotonic())
    row.stream.tool(ToolEvent('miss', 'edit', {'path': 'a.py'}, ToolPhase.END,
                              Result('匹配到 0 处', True, 'match_count'), 'uncertain'), immediate=True)
    record = row.activity.records['miss']
    assert record.toggle.verb == '尝试编辑'
    assert record.dot._icon_role == 'activity_ink'
    assert record.failed and record.output == '匹配到 0 处'
    row.activity.finish(elapsed_seconds=2)
    assert '未成功' not in row.activity.activities_toggle.text()


def test_run_failures_name_commands_when_unresolved(row, app):
    """未重跑通过的命令提示「次命令未成功」，避免写成与「已完成」矛盾的「未完成」。"""
    row.add_activity(time.monotonic())
    row.stream.tool(ToolEvent('ok1', 'run', {'command': 'git status'}, ToolPhase.END, Result('ok')), immediate=True)
    row.stream.tool(ToolEvent('fail1', 'run', {'command': 'pytest tests/a.py'}, ToolPhase.END,
                              Result('{"exit_code":1}', True, 'nonzero_exit'), 'uncertain'), immediate=True)
    activity = row.activity
    activity.finish(elapsed_seconds=5)
    app.processEvents()
    assert activity.activities_toggle.text() == '运行了命令，另有 1 次命令未成功'


def test_exact_clean_run_rerun_clears_summary_alert_while_keeping_audit_row(row, app):
    """同一轮中后续以完全相同参数重跑并通过的命令，不再在摘要里重复报警。"""
    row.add_activity(time.monotonic())
    row.stream.tool(ToolEvent('fail1', 'run', {'command': 'pytest tests/a.py'}, ToolPhase.END,
                              Result('{"exit_code":1}', True, 'nonzero_exit'), 'uncertain'), immediate=True)
    row.stream.tool(ToolEvent('rerun', 'run', {'command': 'pytest tests/a.py'}, ToolPhase.END, Result('ok')),
                    immediate=True)
    activity = row.activity
    activity.finish(elapsed_seconds=8)
    app.processEvents()
    assert activity.activities_toggle.text() == '运行了命令'
    assert not activity.records['fail1'].isHidden()
    assert activity.records['fail1'].dot._icon_role == 'activity_ink'


def test_cross_segment_clean_run_rerun_resolves_earlier_segment_alert_and_icon(row, app):
    """同一用户回合被分成多段时，后段重跑通过也要消除前段的未成功告警与红标。"""
    seg2 = ChatMessage('assistant', '')
    row.parentWidget().layout().addWidget(seg2)
    seg2.apply_appearance(Preferences(theme=theme.current()))
    seg2.turn_head = row
    row.turn_segments.append(seg2)

    row.add_activity(time.monotonic())
    row.stream.tool(ToolEvent('ok1', 'run', {'command': 'git status'}, ToolPhase.END, Result('ok')), immediate=True)
    row.stream.tool(ToolEvent('fail1', 'run', {'command': 'pytest tests/a.py'}, ToolPhase.END,
                              Result('{"exit_code":1}', True, 'nonzero_exit'), 'uncertain'), immediate=True)
    row.activity.finish(elapsed_seconds=4)
    app.processEvents()
    assert row.activity.activities_toggle.text() == '运行了命令，另有 1 次命令未成功'
    assert row.activity.records['fail1'].dot._icon_role == 'activity_ink'
    assert row.activity.records['fail1'].toggle.verb == '尝试运行'

    seg2.add_activity(time.monotonic())
    seg2.stream.tool(ToolEvent('rerun', 'run', {'command': 'pytest tests/a.py'}, ToolPhase.END, Result('ok')),
                     immediate=True)
    seg2.activity.finish(elapsed_seconds=3)
    app.processEvents()
    assert row.activity.activities_toggle.text() == '运行了命令'
    assert row.activity.records['fail1'].dot._icon_role == 'activity_ink'
    assert not row.activity.records['fail1'].isHidden()


def test_interrupted_steps_keep_unfinished_wording_and_search_timeout_folds(row, app):
    """仅真正中断未执行完的步骤才称「未完成」；搜索超时折入只读未成功提示。"""
    row.add_activity(time.monotonic())
    row.stream.tool(ToolEvent('ok1', 'run', {'command': 'echo ok'}, ToolPhase.END, Result('ok')), immediate=True)
    row.stream.tool(ToolEvent('cut1', 'run', {'command': 'pytest'}, ToolPhase.END,
                              Result('interrupted', True, 'user_steering_interrupted'), 'failed'), immediate=True)
    activity = row.activity
    activity.finish(elapsed_seconds=3)
    app.processEvents()
    assert activity.activities_toggle.text() == '运行了命令，另有 1 项未完成'


def test_discovery_timeout_folds_into_aggregate_row(row, app):
    """find/search 的 timeout 已归类为提示，应折叠进未成功计数而不单独保留失败行。"""
    row.add_activity(time.monotonic())
    row.stream.tool(ToolEvent('ok2', 'read', {'path': 'a.py'}, ToolPhase.END, Result('content')), immediate=True)
    row.stream.tool(ToolEvent('f1', 'find', {'path': '.'}, ToolPhase.END,
                              Result('timeout', True, 'timeout'), 'failed'), immediate=True)
    activity = row.activity
    activity.finish(elapsed_seconds=3)
    app.processEvents()
    assert activity.records['f1']._aggregated and activity.records['f1'].isHidden()
    assert activity.activities_toggle.text() == '已读取文件，另有 1 项未成功'


def test_search_irrelevant_stays_hidden_while_streaming_and_folds_cleanly_on_finish(row, app):
    """流式检索未命中时既不弹红色执行失败，也不在中途露出折叠提示；收尾后才归入可展开计数。"""
    row.add_activity(time.monotonic())
    row.stream.tool(
        ToolEvent(
            's1', 'web_search', {'query': 'GPT-6.3Aatra 是什么'}, ToolPhase.END,
            Result('{"status":"insufficient_evidence","message":"已完成有限检索，但未获得满足核心名称与内容相关性要求的资料。"}',
                   True, 'search_irrelevant'),
            'failed',
        ),
        immediate=True,
    )
    row.stream.tool(
        ToolEvent(
            's2', 'web_search', {'query': '"GPT-6.3" Aatra model'}, ToolPhase.END,
            Result('{"status":"insufficient_evidence","message":"已完成有限检索，但未获得满足核心名称与内容相关性要求的资料。"}',
                   True, 'search_empty'),
            'failed',
        ),
        immediate=True,
    )
    row.stream.tool(
        ToolEvent('s3', 'web_search', {'query': 'OpenAI GPT-6 官方'}, ToolPhase.END, Result('{"results": []}')),
        immediate=True,
    )
    activity = row.activity
    app.processEvents()

    # 流式执行中：未命中的检索行均隐藏，仅保留有效检索。
    assert activity.records['s1']._aggregated and activity.records['s1'].isHidden()
    assert activity.records['s2']._aggregated and activity.records['s2'].isHidden()
    assert not activity.records['s3'].isHidden()
    assert activity._aggregate_row is None or activity._aggregate_row.isHidden()

    # 真错误（有副作用的写操作失败）在流式执行中仍立即显示。
    row.stream.tool(
        ToolEvent('w1', 'write', {'path': 'out.md'}, ToolPhase.END,
                  Result('权限不足', True, 'permission_denied'), 'failed'),
        immediate=True,
    )
    app.processEvents()
    assert not activity.records['w1']._aggregated and not activity.records['w1'].isHidden()

    # 回合收尾后：只读未命中不再在末尾挂出「另有 N 项未成功」，真实写操作失败仍保持可见。
    activity.finish(elapsed_seconds=12)
    app.processEvents()
    assert activity._aggregate_row is None or activity._aggregate_row.isHidden()
    activity.summary_toggle.click()
    app.processEvents()
    assert activity.records['s1'].isHidden() and activity.records['s2'].isHidden()
    assert activity.records['w1'].isVisible()
    assert activity.records['s1'].toggle.verb == '未完成 · 搜索网页 · 未命中相关资料'
    assert activity.records['s2'].toggle.verb == '未完成 · 搜索网页 · 暂无匹配结果'



def test_read_row_shortens_absolute_path_and_shows_scope(row, app):
    """绝对路径的 read 行只显示文件名与范围，完整路径留在悬停提示。"""
    full_path = r'C:\Users\admin\.codepulse\users\0db0f9\chats\island-house.html'
    row.add_activity(time.monotonic())
    row.stream.tool(
        ToolEvent('r1', 'read', {'path': full_path, 'offset': 292, 'limit': 48}, ToolPhase.END, Result('292\t<div>')),
        immediate=True,
    )
    row.stream.tool(
        ToolEvent('r2', 'read', {'path': 'src/app.py', 'outline': True}, ToolPhase.END, Result('outline')),
        immediate=True,
    )
    row.stream.tool(
        ToolEvent('r3', 'read', {'path': 'data.csv', 'count_rows': True}, ToolPhase.END, Result('42')),
        immediate=True,
    )
    row.stream.tool(
        ToolEvent('r4', 'read', {'path': 'data2.csv', 'stat': 'max', 'column': 'price'}, ToolPhase.END, Result('99')),
        immediate=True,
    )
    activity = row.activity
    r1, r2, r3, r4 = (activity.records[k] for k in ('r1', 'r2', 'r3', 'r4'))
    assert r1.toggle.verb == '已读取'
    assert r1.toggle.arguments == 'island-house.html · L292–339'
    assert r1.toggle.toolTip() == full_path
    assert r2.toggle.arguments == 'src/app.py · 结构大纲'
    assert not r2.toggle.toolTip()
    assert r3.toggle.arguments == 'data.csv · 行数统计'
    assert r4.toggle.arguments == 'data2.csv · price (max)'


def test_consecutive_same_file_reads_group_and_expand_cleanly(row, app):
    """同一文件的连续多次分段读取折叠为一行，中间夹了思考或其它操作时分开分组，点击可展开预览。"""
    from codepulse.desktop.chat.desktop_activity import ReadGroupRow

    full_path = r'C:\Users\admin\.codepulse\users\0db0f9\chats\island-house.html'
    row.add_activity(time.monotonic())
    for idx, (offset, limit) in enumerate([(292, 48), (1538, 22), (835, 24), (1820, 100)]):
        row.stream.tool(
            ToolEvent(f'a{idx}', 'read', {'path': full_path, 'offset': offset, 'limit': limit},
                      ToolPhase.START if idx == 3 else ToolPhase.END,
                      None if idx == 3 else Result(f'{offset}\tline')),
            immediate=True,
        )
    activity = row.activity
    assert len(activity._read_groups) == 1
    group1 = activity._read_groups['a0']
    assert isinstance(group1, ReadGroupRow)
    assert activity.tools.indexOf(group1) == 0
    assert group1.toggle.verb == '正在读取'
    assert group1.toggle.arguments == 'island-house.html · 4 个片段（L292–339 等）'
    assert full_path in group1.toggle.toolTip()
    assert 'L1538–1559' in group1.toggle.toolTip()
    assert all(activity.records[f'a{i}'].isHidden() for i in range(4))

    row.stream.tool(
        ToolEvent('a3', 'read', {'path': full_path, 'offset': 1820, 'limit': 100},
                  ToolPhase.END, Result('1820\tdone')),
        immediate=True,
    )
    assert group1.toggle.verb == '已读取'

    # 思考或编辑后的新一轮同文件读取独立成第二组，不会跨段落合并。
    row.stream.feed([{'t': 'thought.delta', 'itemId': 't1', 'text': '核对行号。'}])
    row.stream.flush()
    row.stream.tool(
        ToolEvent('b0', 'read', {'path': full_path, 'offset': 521, 'limit': 18},
                  ToolPhase.END, Result('521\tline')),
        immediate=True,
    )
    row.stream.tool(
        ToolEvent('b1', 'read', {'path': full_path, 'offset': 844, 'limit': 10}, ToolPhase.START),
        immediate=True,
    )
    assert set(activity._read_groups) == {'a0', 'b0'}

    # 若同组最后一条随后失败且只剩一条有效读取，分组自动撤回并恢复单行展示。
    row.stream.tool(
        ToolEvent('b1', 'read', {'path': full_path, 'offset': 844, 'limit': 10},
                  ToolPhase.END, Result('文件不存在', True, 'file_not_found'), 'failed'),
        immediate=True,
    )
    assert 'b0' not in activity._read_groups
    assert not activity.records['b0'].isHidden()
    assert activity.records['b0'].layout().contentsMargins().left() == 0

    for idx, (offset, limit) in enumerate([(1036, 12), (1104, 16)]):
        row.stream.tool(
            ToolEvent(f'c{idx}', 'read', {'path': full_path, 'offset': offset, 'limit': limit},
                      ToolPhase.END, Result(f'{offset}\tline')),
            immediate=True,
        )
    row.activity.finish(elapsed_seconds=3)
    row.activity.summary_toggle.click()
    app.processEvents()
    # b1 失败折进末尾计数后，相邻的 b0/c0/c1 合并为一组（b0 为组头）。
    assert set(activity._read_groups) == {'a0', 'b0'}
    group2 = activity._read_groups['b0']
    assert group2.toggle.arguments == 'island-house.html · 3 个片段（L521–538 等）'
    assert all(activity.records[f'a{i}'].isHidden() for i in range(4))
    assert activity.records['b0'].isHidden()
    assert all(activity.records[f'c{i}'].isHidden() for i in range(2))

    # 展开第一组后子行可见并缩进，且仍可点击打开代码预览。
    group1.toggle.click()
    app.processEvents()
    assert all(not activity.records[f'a{i}'].isHidden() for i in range(4))
    assert all(activity.records[f'a{i}'].layout().contentsMargins().left() == 20 for i in range(4))
    assert activity.records['b0'].isHidden()
    assert all(activity.records[f'c{i}'].isHidden() for i in range(2))
    activity.records['a0'].toggle.click()
    app.processEvents()
    assert not activity.records['a0'].details.isHidden()


def test_codex_style_explore_group_folds_mixed_readonly_steps_without_swallowing_edits(row, app):
    """连续 3 次及以上混合只读探索折叠成「已探索」行，但不吞掉编辑或失败记录。"""
    from codepulse.desktop.chat.desktop_activity import ExploreGroupRow

    row.add_activity(time.monotonic())
    row.stream.tool(
        ToolEvent('s1', 'search', {'path': r'C:\Users\admin\Desktop\CodePulse\src\codepulse\ui_test.py', 'pattern': 'three'},
                  ToolPhase.END, Result('found')),
        immediate=True,
    )
    row.stream.tool(
        ToolEvent('r1', 'read', {'path': 'index.html', 'offset': 1, 'limit': 80}, ToolPhase.END, Result('html')),
        immediate=True,
    )
    row.stream.tool(
        ToolEvent('f1', 'find', {'path': 'src/codepulse', 'pattern': '*.py'}, ToolPhase.START),
        immediate=True,
    )
    activity = row.activity
    assert len(activity._explore_groups) == 1
    group = activity._explore_groups['s1']
    assert activity.tools.indexOf(group) == 0
    assert isinstance(group, ExploreGroupRow)
    assert group.toggle.verb == '正在探索'
    assert '1 个文件' in group.toggle.arguments and '1 次搜索' in group.toggle.arguments and '1 次查找' in group.toggle.arguments
    assert all(activity.records[k].isHidden() for k in ('s1', 'r1', 'f1'))

    row.stream.tool(
        ToolEvent('f1', 'find', {'path': 'src/codepulse', 'pattern': '*.py'}, ToolPhase.END, Result('a.py')),
        immediate=True,
    )
    assert group.toggle.verb == '已探索'

    # 紧随其后的编辑操作必须独立保持可见，方便用户及时核对改动。
    row.stream.tool(
        ToolEvent('ed1', 'edit', {'path': 'index.html', 'old_string': 'a', 'new_string': 'b'},
                  ToolPhase.END, Result('ok')),
        immediate=True,
    )
    assert not activity.records['ed1'].isHidden()

    # 展开探索组后子行缩进可见，且收起后重新隐藏。
    group.toggle.click()
    app.processEvents()
    assert all(not activity.records[k].isHidden() for k in ('s1', 'r1', 'f1'))
    assert all(activity.records[k].layout().contentsMargins().left() == 20 for k in ('s1', 'r1', 'f1'))
    group.toggle.click()
    app.processEvents()
    assert all(activity.records[k].isHidden() for k in ('s1', 'r1', 'f1'))


def test_completed_thought_shows_codex_summary_preview_when_collapsed(row, app):
    """思考块收起后在标题右侧给出首句摘要预览，展开时隐藏以避免与正文重复。"""
    row.add_activity(time.monotonic())
    row.stream.feed([{'t': 'thought.delta', 'itemId': 'sum', 'text': '**检查页面与依赖**\n\n先核对 index.html 结构。'}])
    row.stream.flush()
    thought = row.activity._thought_rows['sum']
    # 流式展开期间不重复显示预览。
    assert thought.toggle.text() == '思考过程'
    assert thought.toggle.preview == ''
    assert thought.toggle.trailing == ''

    tool(row, 'after-thought', 'run', {'command': 'git status'})
    assert thought.completed and not thought.toggle.isChecked()
    assert thought.toggle.text() == '深度思考'
    assert thought.toggle.preview == '检查页面与依赖'
    assert thought.toggle.trailing == ''

    thought.toggle.click()
    app.processEvents()
    assert thought.toggle.isChecked()
    assert thought.toggle.preview == ''
    thought.toggle.click()
    app.processEvents()
    assert thought.toggle.preview == '检查页面与依赖'


def test_tool_end_never_regresses_waiting_or_retry_phase(row, app):
    """Buffered ToolPhase.END must not overwrite waiting/retry status with 正在执行工具…."""
    from codepulse.agent.types import RetryStatus

    row.add_activity(time.monotonic())
    activity = row.activity
    row.stream.tool(ToolEvent('t1', 'read', {'path': 'a.py'}, ToolPhase.START), immediate=True)
    assert activity.phase_label.text() == '正在执行工具…'

    # Batch ends with no remaining active tools -> transitions back to waiting.
    row.stream.tool(ToolEvent('t1', 'read', {'path': 'a.py'}, ToolPhase.END, Result('ok')), immediate=True)
    assert activity._waiting_for_response is True
    assert activity.phase_label.text() == '思考中…'

    # Delayed ToolPhase.END arriving after begin_waiting(next_iter) keeps waiting.
    row.stream.tool(ToolEvent('t2', 'read', {'path': 'b.py'}, ToolPhase.START), immediate=True)
    activity.begin_waiting(iteration=2)
    assert activity.phase_label.text() == '思考中…'
    row.stream.tool(ToolEvent('t2', 'read', {'path': 'b.py'}, ToolPhase.END, Result('ok')), immediate=True)
    assert activity._waiting_for_response is True
    assert activity.phase_label.text() == '思考中…'

    # Delayed ToolPhase.END or START must not wipe an active retry indicator.
    retry = RetryStatus(attempt=1, limit=3, reason='模型服务暂时不可用', retry_at=time.monotonic() + 5)
    activity.phase_label.set_retry(retry)
    row.stream.tool(ToolEvent('t3', 'read', {'path': 'c.py'}, ToolPhase.START), immediate=True)
    assert activity.phase_label.retry is retry
    row.stream.tool(ToolEvent('t3', 'read', {'path': 'c.py'}, ToolPhase.END, Result('ok')), immediate=True)
    assert activity.phase_label.retry is retry
