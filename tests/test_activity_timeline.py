"""Activity hierarchy, chronological thoughts, and deferred result delivery."""
import time

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse import desktop_theme as theme
from codepulse.agent import Phase, ToolEvent
from codepulse.desktop_chat import ActivityThought, ChatMessage, RowTitle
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
    row.stream.tool(ToolEvent(key, name, arguments or {'path': key+'.py'}, Phase.END,
                              Result('output '+key, failed)), immediate=True)


def test_visible_activity_labels_do_not_repeat_as_hover_tips(row, app):
    row.stream.thinking('先检查项目入口。')
    row.stream.flush()
    tool(row, 'read', arguments={'path': 'pom.xml'})
    activity = row.activity
    activity.finish(elapsed_seconds=5)
    activity.summary_toggle.click()
    activity.activities_toggle.click()
    app.processEvents()
    thought = next(iter(activity._thought_rows.values()))
    tool_left = activity.records['read'].mapTo(row, QPoint()).x()
    for disclosure in (thought.toggle, activity.activities_toggle):
        assert disclosure.mapTo(row, QPoint(disclosure._text_left(), 0)).x() == tool_left
    for button in (activity.summary_toggle, activity.activities_toggle,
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
    assert activity.activities_toggle.isVisible()
    assert activity.activities_toggle.text() == '查询了天气'
    assert activity.process_content.isHidden()
    activity.activities_toggle.click()
    record = activity.records['weather']
    assert record.isVisible() and not record.details.isVisible()
    # 动作与参数分两段画（不再用「·」拼成一句），但两者都留在这一行上。
    assert record.toggle.verb == '查询天气' and record.toggle.arguments == '玉林'
    record.toggle.click()
    assert record.details.isVisible() and '"province": "广西"' in record.content.toPlainText()
    activity.activities_toggle.click()
    activity.activities_toggle.click()
    assert record.details.isVisible()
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
    activity.activities_toggle.click()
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


@pytest.mark.parametrize('ending', [{}, {'error': 'offline'}, {'stopped': True}])
def test_late_result_does_not_open_a_closed_group_or_its_details(row, ending):
    tool(row, 'one', failed=bool(ending.get('error')))
    activity = row.activity
    activity.finish(elapsed_seconds=5, **ending)
    activity.summary_toggle.click()
    activity.summary_toggle.click()
    row.stream.feed([
        {'t': 'tool.start', 'id': 'late', 'title': 'read', 'kind': 'read', 'status': 'in_progress'},
        {'t': 'tool.update', 'id': 'late', 'output': 'output late', 'status': 'completed'},
    ])
    row.stream.flush()
    assert activity.isHidden() and activity.process_content.isHidden()
    assert not activity.records['late'].toggle.isChecked()
    assert activity.records['late'].output == 'output late'
    row.append('迟到的最终正文。')
    row.stream.flush()
    assert activity.isHidden() and activity.summary_toggle.isVisible()
    activity.summary_toggle.click()
    assert activity.activities_toggle.isVisible() and activity.process_content.isHidden()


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


def test_completed_long_thought_expands_in_transcript_without_internal_scroll(row, app):
    row.stream.thinking('**完整推理**\n\n' * 80)
    row.stream.flush()
    activity = row.activity
    activity.finish(elapsed_seconds=20)
    activity.summary_toggle.click()
    activity.activities_toggle.click()
    thought = next(iter(activity._thought_rows.values()))
    assert isinstance(thought, ActivityThought) and thought.browser is None
    thought.toggle.click()
    for _ in range(5):
        app.processEvents()
    assert thought.browser.height() > 200
    assert thought.browser.height() >= thought.browser.document().size().height()
    assert thought.browser.verticalScrollBar().maximum() == 0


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
    row.activity.activities_toggle.click()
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
    row.activity.activities_toggle.click()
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
