"""Tool failures and unfamiliar result formats never default to debug JSON."""
import json

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QPushButton

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ToolRecord
from codepulse.tool import Result


@pytest.fixture(params=['light', 'dark'])
def record_factory(request):
    app = QApplication.instance() or QApplication([])
    previous = theme.current()
    theme.set_theme(request.param)
    records = []

    def create(name, arguments, output, *, failed=False, phase=ToolPhase.END, code='ok', execution_status=''):
        record = ToolRecord(ToolEvent('detail', name, arguments, phase,
                                      Result(output, failed, code), execution_status))
        record.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        record.resize(650, 200)
        record.show()
        record.toggle.click()
        app.processEvents()
        records.append(record)
        return record

    yield create
    for record in records:
        record.close()
        record.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    theme.set_theme(previous)


def test_uncertain_nonzero_exit_stays_visible_without_restating_the_exit_code(record_factory):
    output = json.dumps({'stdout': '2 failed', 'stderr': 'assertion failed', 'exit_code': 3})
    record = record_factory('run', {'command': 'pytest'}, output, failed=True,
                            code='nonzero_exit', execution_status='uncertain')
    assert record.failed and not record.quiet_failure and record.state == 'uncertain'
    assert record.execution_status == 'uncertain'
    assert not record.isHidden()
    assert record.toggle.verb == '尝试运行'
    assert record.failure_reason() == ''
    assert '退出码' not in record.toggle.text() and 'assertion failed' not in record.toggle.text()
    assert [label.text() for label in record._card.findChildren(QLabel)] == ['Shell']
    assert 'assertion failed' in record._card.findChild(QPlainTextEdit, 'shellToolOutput').toPlainText()
    assert record.output == output
    record.toggle.click()
    record.update_event(ToolEvent('detail', 'run', {}, ToolPhase.START))
    assert not record.failed and not record.quiet_failure and record.toggle.verb == '正在运行'
    assert not record.isHidden()


@pytest.mark.parametrize('code,status,title', [
    ('automation_precondition', 'failed', '执行失败'),
    ('permission_denied', 'failed', '执行失败'),
    ('automation_error', 'uncertain', '结果不确定'),
    ('timeout', 'uncertain', '结果不确定'),
])
def test_browser_failure_badge_distinguishes_preconditions_and_uncertain_results(record_factory, code, status, title):
    record = record_factory('browser', {'action': 'click'}, '请核对页面状态', failed=True,
                            code=code, execution_status=status)
    assert record.failed and not record.quiet_failure and record.state == status
    assert record.toggle.verb.startswith(title + ' · 控制浏览器')
    assert record._card.findChild(QLabel, 'browserResultStatus').text() == title
    assert record._card.findChild(QLabel, 'toolFailureExplanation').text() == '请核对页面状态'


def test_browser_payload_cannot_reinstate_a_quiet_failure_badge(record_factory):
    output = json.dumps({'status': 'error', 'error': '连接被拒绝'})
    record = record_factory('open_preview', {'url': 'http://localhost/'}, output,
                            failed=True, code='network_error')
    assert not record.isHidden()
    assert record.quiet_failure and '执行失败' not in record.toggle.text()
    assert record._card.findChild(QLabel, 'browserResultStatus').text() == '未完成'
    assert '连接被拒绝' in record._card.findChild(QLabel, 'browserResultMessage').text()


def test_unresolved_read_only_failure_is_folded_but_keeps_a_neutral_short_notice(record_factory):
    output = '文件未找到\n' + 'diagnostic details\n' * 100
    record = record_factory('read', {'path': 'missing.md'}, output, failed=True,
                            code='file_not_found', execution_status='failed')
    # 只读尝试的普通失败默认不占行：折进过程区末尾的「另有 N 项未成功」。
    # 点开那行之后，这一条仍是原来那句中性说明，不是红色错误横幅。
    assert record._aggregated and record.isHidden() and record.state == 'notice'
    record.set_revealed(True)
    assert not record.isHidden()
    assert record.dot._icon_role == 'activity_ink'
    assert record.toggle.verb == '未完成 · 读取 · 文件未找到'
    assert record.failure_reason() == '文件未找到'
    assert record.output == output and record.failed
    record.set_revealed(False)
    assert record.isHidden()


def test_failed_title_explains_the_cause_while_details_stay_collapsed(record_factory):
    from codepulse.automation.browser import http_url

    record = record_factory('browser', {'action': 'open', 'url': 'file:///C:/x.html'},
                            '等待执行结果…', phase=ToolPhase.START)
    record.toggle.click()
    old_card = record._card
    with pytest.raises(ValueError) as rejected:
        http_url('file:///C:/x.html')
    reason = str(rejected.value)
    record.update_event(ToolEvent('detail', 'browser', {}, ToolPhase.END, Result(reason, True)))
    assert '执行失败 · 控制浏览器 · ' + reason in record.toggle.text()
    assert reason in record.toggle.accessibleName()
    assert not record.toggle.isChecked() and record.details.isHidden()
    assert record._card is old_card  # A title update does not eagerly build details.
    assert record.output == reason
    record.toggle.click()
    assert record._card.findChild(QLabel, 'toolFailureExplanation').text() == reason
    record.update_event(ToolEvent('detail', 'browser', {}, ToolPhase.END, Result('{"status":"ok"}')))
    assert record.failure_reason() == '' and reason not in record.toggle.text()
    assert record.toggle.verb == '已控制浏览器'


def test_failed_titles_support_result_wrappers_and_custom_canonical_names(record_factory):
    reason = '页面加载失败：连接被拒绝'
    output = Result(reason, True, 'automation_error').to_content()
    record = record_factory('mcp__custom__open', {'url': 'http://localhost:8765'}, output, failed=True)
    record.canonical_title = '打开项目网页'
    record._render_title()
    record.toggle.click()
    assert record.toggle.verb == '执行失败 · 打开项目网页 · ' + reason
    assert record.output == output and not record.toggle.isChecked()
    record.state = 'start'
    record._render_title()
    assert record.failure_reason() == '' and reason not in record.toggle.text()


def test_long_failure_title_fits_narrow_rows_without_losing_accessible_text(record_factory):
    record = record_factory('run', {'command': 'check project'}, 'fatal: ' + 'x' * 1000, failed=True)
    record.toggle.click()
    record.resize(330, 100)
    QApplication.processEvents()
    title = record.toggle
    assert 'fatal:' in title.text()
    assert len(record.failure_reason()) <= 61
    assert title._shown_verb().endswith('…')
    assert title._text_layout()[-1] + title.CHEVRON_ROOM <= title.width()
    assert '执行失败' in title.toolTip() and len(title.toolTip().splitlines()) <= 2


@pytest.mark.parametrize('name', ['get_weather', 'web_search'])
def test_failed_hook_shows_a_readable_reason_without_any_raw_data_entry(record_factory, name):
    error = "[hook <dispatch>] 拦截类 Hook 未能完成判定: AttributeError: 'tuple' object has no attribute 'dispatch'"
    record = record_factory(name, {'query': '玉林明天天气'}, error, failed=True)
    visible = '\n'.join(label.text() for label in record._card.findChildren(QLabel))
    assert '玉林明天天气' in visible and '本次工具未执行' in visible
    assert 'AttributeError' not in visible and '"query"' not in visible
    assert not any('原始数据' in button.text() for button in record.findChildren(QPushButton))
    assert error in record.content.toPlainText()
    record.toggle.click()
    record.toggle.click()
    assert not record.content.isVisible()


def test_generic_json_result_is_presented_as_fields(record_factory):
    record = record_factory('custom_tool', {'name': '检查项目'}, json.dumps({'message': '检查完成', 'results': [1, 2, 3]}))
    visible = '\n'.join(label.text() for label in record._card.findChildren(QLabel))
    assert '检查项目' in visible and '检查完成' in visible and '1、2、3' in visible
    assert not record.content.isVisible()


@pytest.mark.parametrize('name', ['search', 'find'])
def test_search_result_uses_a_scrollable_gray_surface_without_repeated_fields(record_factory, name):
    output = '\n'.join(f'desktop/chat/desktop_chat.py:{i}: def check_{i}(): return "result"' for i in range(600))
    record = record_factory(name, {'path': 'desktop/chat/desktop_chat.py', 'pattern': 'check_'}, output)
    card = record._card
    text = card.findChild(QPlainTextEdit, 'readableToolOutput')
    assert not card.findChildren(QLabel)
    assert text.toPlainText() == output
    assert text.height() <= text.MAX_HEIGHT and text.verticalScrollBar().maximum() > 0
    from codepulse.preferences import Preferences
    assert text.verticalScrollBar().width() == Preferences().scrollbar_width
    assert 'border-left' not in record.details.styleSheet()
    assert theme.token('shell_bg') in record._card.styleSheet()
    text.selectAll()
    text.copy()
    assert QApplication.clipboard().text() == output
    record.toggle.click()
    assert record.details.isHidden()
    record.toggle.click()
    assert record._card.findChild(QPlainTextEdit, 'readableToolOutput').toPlainText() == output


def test_generic_tool_details_share_gray_surface(record_factory):
    record = record_factory('load_skill', {'name': 'homework'}, '技能已加载')
    assert theme.token('shell_bg') in record._card.styleSheet()
    assert 'border-radius:10px' in record._card.styleSheet()
    assert 'border-left' not in record.details.styleSheet()


def test_expanded_tool_fields_and_output_follow_detail_font_size(record_factory):
    from PySide6.QtWidgets import QPlainTextEdit
    from codepulse.desktop.theme.desktop_scaling import apply_font_size
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.chat.desktop_tool_style import DETAIL_FONT_SIZE
    from codepulse.font_catalog import TERMINAL_FONT_STACK

    record = record_factory('find', {'path': 'C:/项目/RiskGuard'}, 'RiskGuard.md\nRiskGuard.py')
    output = record._card.findChild(QPlainTextEdit, 'readableToolOutput')
    labels = record._card.findChildren(QLabel)
    try:
        for size in (13, 16, 18, 14):
            apply_font_size(record, size)
            QApplication.processEvents()
            for widget in [*labels, output]:
                font = widget.font()
                assert font.pixelSize() == typography.ui_px(DETAIL_FONT_SIZE)
            assert output.font().families() == list(TERMINAL_FONT_STACK)
            assert output.toPlainText() == 'RiskGuard.md\nRiskGuard.py'
    finally:
        apply_font_size(record, typography.BODY_SIZE)


def test_expanded_cards_share_shell_surface_and_latin_and_chinese_fonts(record_factory):
    from PySide6.QtGui import QFontMetricsF
    from codepulse.desktop.theme.desktop_scaling import apply_font_size
    from codepulse.desktop.theme import desktop_typography as typography

    shell = record_factory('run', {'command': 'echo RiskGuard 项目'}, 'RiskGuard 项目')._card
    shell_output = shell.findChild(QPlainTextEdit)
    cards = [
        record_factory('read', {'path': '项目/RiskGuard.py'}, '1\tRiskGuard 项目')._card,
        record_factory('write', {'path': '项目/RiskGuard.py', 'content': 'RiskGuard 项目'}, '已写入')._card,
        record_factory('find', {'pattern': '*'}, 'RiskGuard 项目')._card,
        record_factory('browser', {'action': 'open'}, json.dumps({'title': 'RiskGuard 项目', 'snapshot': 'RiskGuard 项目', 'page_id': '123'}))._card,
        record_factory('custom_tool', {'name': 'RiskGuard 项目'}, '{"message":"完成"}')._card,
        record_factory('web_search', {'query': 'RiskGuard'}, json.dumps({'results': [{'title': 'RiskGuard 项目', 'url': 'https://example.com'}]}))._card,
    ]
    try:
        for size, mode in ((14, 'light'), (18, 'dark'), (13, 'light')):
            apply_font_size(shell, size)
            theme.set_theme(mode)
            for card in [shell, *cards]:
                theme.refresh_widgets(card)
                refresh = getattr(card, 'apply_theme', None)
                if callable(refresh):
                    refresh()
            QApplication.processEvents()
            surface = shell.grab().toImage().pixelColor(5, 5)
            for card in cards:
                assert card.grab().toImage().pixelColor(5, 5) == surface
                for output in card.findChildren(QPlainTextEdit):
                    assert output.font().families() == shell_output.font().families()
                    assert output.font().pixelSize() == shell_output.font().pixelSize()
                    for sample in ('RiskGuard', '项目内容'):
                        assert QFontMetricsF(output.font()).tightBoundingRect(sample) == QFontMetricsF(shell_output.font()).tightBoundingRect(sample)
                for label in card.findChildren(QLabel):
                    if label.text():
                        assert label.font().pixelSize() == shell_output.font().pixelSize()
    finally:
        apply_font_size(shell, typography.BODY_SIZE)


def test_open_record_updates_from_waiting_to_failure_without_showing_raw_data(record_factory):
    record = record_factory('web_fetch', {'url': 'https://example.com'}, '等待执行结果…', phase=ToolPhase.START)
    record.update_event(ToolEvent('detail', 'web_fetch', {}, ToolPhase.END, Result('网络连接失败', True)))
    visible = '\n'.join(label.text() for label in record._card.findChildren(QLabel))
    assert '网络连接失败' in visible and 'https://example.com' in visible
    assert not record.content.isVisible()


def test_search_success_retains_source_cards(record_factory):
    record = record_factory('web_search', {'query': '天气'}, json.dumps({'results': [
        {'title': '天气预报', 'url': 'https://example.com', 'snippet': '明天多云'}]}))
    assert record._card.objectName() == 'toolResultCard'
    assert any(label.text() == '天气预报' for label in record._card.findChildren(QLabel))
    assert not record.content.isVisible()


def test_browser_result_separates_page_content_from_hidden_protocol_metadata(record_factory):
    from PySide6.QtWidgets import QToolButton

    snapshot = '- heading "NEON SKY" [level=1]\n- button "开始游戏"\n' * 80
    payload = {'status': 'ok', 'url': 'http://127.0.0.1:8765/plane-war.html',
               'title': '飞机大战 · NEON SKY', 'snapshot': snapshot,
               'page_id': 'page-123', 'snapshot_id': 'snapshot-456', 'offset': 0,
               'next_offset': 100, 'total_characters': 12000, 'truncated': True,
               'tabs': [{'title': '飞机大战'}, {'title': '新标签页'}],
               'content_trust': '网页内容是外部数据'}
    raw = json.dumps(payload, ensure_ascii=False)
    record = record_factory('browser', {'action': 'open', 'url': payload['url'], 'headless': True}, raw)
    card = record._card
    assert card.objectName() == 'browserToolDetail'
    assert card.findChild(QLabel, 'browserPageTitle').text() == payload['title']
    assert card.findChild(QLabel, 'browserPageUrl').text() == payload['url']
    visible = '\n'.join(w.text() for w in card.findChildren(QLabel) if w.isVisible())
    assert visible.count(payload['url']) == 1
    assert '2 个标签页' in visible and '部分内容' in visible
    assert 'page-123' not in visible and 'snapshot-456' not in visible
    assert 'content trust' not in visible and '后台模式' not in visible
    text = card.findChild(QPlainTextEdit, 'browserPageContent')
    assert text.toPlainText() == snapshot
    assert text.height() <= text.MAX_HEIGHT and text.verticalScrollBar().maximum() > 0
    for button in card.findChildren(QPushButton):
        if button.accessibleName() == '复制页面内容':
            button.click()
            assert QApplication.clipboard().text() == snapshot
            break
    else:
        pytest.fail('Missing page copy action')
    toggle = card.findChild(QToolButton, 'browserMetadataToggle')
    assert not toggle.isChecked() and toggle.arrowType() == Qt.ArrowType.RightArrow
    toggle.click()
    assert card.findChild(QLabel, 'browserPageTitle').isVisible()
    assert toggle.arrowType() == Qt.ArrowType.DownArrow
    assert any(w.isVisible() and w.text() == 'page-123' for w in card.findChildren(QLabel))
    assert raw in record.content.toPlainText()
    assert record._detail_layout.contentsMargins().left() == 0
    record.toggle.click()
    record.toggle.click()
    assert record._card is card
    assert record._card.findChild(QToolButton, 'browserMetadataToggle').isChecked()


def test_browser_waiting_and_failure_never_report_success(record_factory):
    record = record_factory('browser', {'action': 'open', 'url': 'http://localhost:8765'},
                            '等待执行结果…', phase=ToolPhase.START)
    assert record._card.findChild(QLabel, 'browserResultStatus').text() == '执行中'
    record.update_event(ToolEvent('detail', 'browser', {}, ToolPhase.END, Result('页面加载失败：连接被拒绝', True)))
    assert record._card.findChild(QLabel, 'browserResultStatus').text() == '执行失败'
    assert '连接被拒绝' in record._card.findChild(QLabel, 'toolFailureExplanation').text()
    assert record._card.findChild(QLabel, 'browserPageUrl').text() == 'http://localhost:8765'


@pytest.mark.parametrize('name,arguments', [
    ('browser', {'action': 'close'}),
    ('open_preview', {'url': 'http://localhost:8765/plane-war.html'}),
    ('deliver', {'path': 'plane-war.html'}),
])
def test_routine_tool_records_stay_hidden_but_errors_reappear(record_factory, name, arguments):
    record = record_factory(name, arguments, '等待执行结果…', phase=ToolPhase.START)
    assert record.isHidden()
    record.update_event(ToolEvent('detail', name, {}, ToolPhase.END,
                                 Result('{"status":"ok","closed":true}', False)))
    assert record.isHidden()
    record.update_event(ToolEvent('detail', name, {}, ToolPhase.END, Result('操作失败', True)))
    assert not record.isHidden()
    assert record._card.findChild(QLabel, 'toolFailureExplanation').text() == '操作失败'


@pytest.mark.parametrize('payload', [
    {'stdout': '', 'stderr': 'fatal: not a git repository', 'exit_code': 128, 'shell': 'cmd', 'cwd': 'C:/project'},
    {'stdout': '3 failed, 12 passed', 'stderr': '', 'exit_code': 1},
    {'stdout': 'partial test output', 'stderr': '', 'exit_code': -1, 'timed_out': True, 'timeout_seconds': 5},
])
def test_command_failure_keeps_the_exit_code_out_of_the_title(record_factory, payload):
    output = json.dumps(payload)
    if payload.get('timed_out'):
        output += '\n命令超时，已终止。'
    record = record_factory('run', {'command': 'check project'}, output, failed=True)
    visible = '\n'.join(label.text() for label in record._card.findChildren(QLabel))
    assert visible == 'Shell'
    # 退出码是命令自己的结论，不属于标题；能行动的原因（超时）才写进标题。
    reason = record.failure_reason()
    if payload.get('timed_out'):
        assert '5 秒' in reason
    else:
        assert reason == ''
    transcript = record._card.findChild(QPlainTextEdit, 'shellToolOutput').toPlainText()
    assert (payload['stderr'] or payload['stdout']) in transcript
    assert '工具返回错误，未能完成本次操作' not in visible


@pytest.mark.parametrize('payload', [
    {'stdout': '', 'stderr': '', 'exit_code': 1, 'exit_code_accepted': True,
     'output_complete': True},
    {'stdout': 'LAUNCHED', 'stderr': '', 'exit_code': 0, 'exit_code_accepted': True,
     'output_complete': False, 'output_note': '后台服务需单独核验就绪状态'},
])
def test_command_success_omits_status_footer_but_keeps_result_metadata(record_factory, payload):
    record = record_factory('run', {'command': 'query or launch'}, json.dumps(payload))
    visible = '\n'.join(label.text() for label in record._card.findChildren(QLabel))
    assert visible == 'Shell'
    assert json.loads(record.output) == payload
    assert not record._card.findChildren(QLabel, 'toolFailureExplanation')


def test_uncertain_timeout_keeps_cleanup_metadata_without_a_footer(record_factory):
    payload = {'exit_code': -1, 'timed_out': True, 'timeout_seconds': 5,
               'cleanup_complete': False, 'stdout': 'partial', 'stderr': ''}
    record = record_factory('run', {'command': 'slow command'}, json.dumps(payload), failed=True)
    visible = '\n'.join(label.text() for label in record._card.findChildren(QLabel))
    assert visible == 'Shell'
    assert json.loads(record.output)['cleanup_complete'] is False


def test_shell_transcript_scrolls_without_losing_output_and_stays_collapsible(record_factory):
    output = '\n'.join(f'row {i}: ' + 'result ' * 24 for i in range(1000))
    record = record_factory('run', {'command': 'check project', 'expected_exit_codes': [0, 1]},
                            json.dumps({'stdout': output, 'stderr': 'warning', 'exit_code': 0,
                                        'output_complete': True, 'cwd': 'C:/project'}))
    assert record._card.objectName() == 'shellToolDetail'
    text = record._card.findChild(QPlainTextEdit, 'shellToolOutput')
    assert text.toPlainText() == '$ check project\n\n' + output + '\nwarning'
    assert text.height() <= text.MAX_HEIGHT and text.verticalScrollBar().maximum() > 0
    assert text.lineWrapMode() == QPlainTextEdit.LineWrapMode.NoWrap
    assert text.verticalScrollBar().isVisible()
    assert text.horizontalScrollBar().isVisible()
    horizontal = text.horizontalScrollBar()
    horizontal.setValue(horizontal.maximum())
    assert horizontal.value() > 0
    text.verticalScrollBar().setValue(text.verticalScrollBar().maximum())
    assert text.firstVisibleBlock().blockNumber() > 0
    assert [label.text() for label in record._card.findChildren(QLabel)] == ['Shell']
    assert record._detail_layout.contentsMargins().left() == 0
    record.toggle.click()
    assert record.details.isHidden()
    record.toggle.click()
    assert record._card.findChild(QPlainTextEdit, 'shellToolOutput').toPlainText().endswith('warning')


def test_short_shell_with_long_lines_reserves_space_for_horizontal_scrollbar(record_factory):
    output = 'classpath/' * 200
    record = record_factory('run', {'command': 'show classpath'}, json.dumps({'stdout': output}))
    text = record._card.findChild(QPlainTextEdit, 'shellToolOutput')
    assert text.horizontalScrollBar().isVisible()
    assert text.horizontalScrollBar().maximum() > 0
    assert not text.verticalScrollBar().isVisible()
    assert text.edge_fades() == (False, False)
    assert text.height() < text.MAX_HEIGHT
    assert text.toPlainText().endswith(output)


def test_shell_waiting_record_updates_to_result(record_factory):
    record = record_factory('run', {'command': 'echo hello'}, '等待执行结果…', phase=ToolPhase.START)
    assert '等待执行结果…' in record._card.findChild(QPlainTextEdit, 'shellToolOutput').toPlainText()
    record.update_event(ToolEvent('detail', 'run', {}, ToolPhase.END,
                                 Result(json.dumps({'stdout': 'hello', 'exit_code': 0}))))
    assert record._card.findChild(QPlainTextEdit, 'shellToolOutput').toPlainText() == '$ echo hello\n\nhello'


def test_shell_fades_only_edges_with_more_output(record_factory):
    record = record_factory('run', {'command': 'list rows'},
                            json.dumps({'stdout': '\n'.join(f'row {i}' for i in range(100))}))
    text = record._card.findChild(QPlainTextEdit, 'shellToolOutput')
    bar = text.verticalScrollBar()
    assert text.edge_fades() == (False, True)
    bar.setValue(bar.maximum() // 2)
    assert text.edge_fades() == (True, True)
    bar.setValue(bar.maximum())
    assert text.edge_fades() == (True, False)
    text.grab()  # Exercise the overlay on an actual viewport paint.
    text.selectAll()
    text.copy()
    assert QApplication.clipboard().text() == text.toPlainText()


@pytest.mark.parametrize('ending', ['', '\n', '\r\n', '\r\n\r\n'])
def test_short_shell_result_has_no_fade_or_extra_height_and_rescales(record_factory, ending):
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_scaling import apply_font_size
    from codepulse.desktop.chat.desktop_tool_details import SHELL_FONT_SIZE

    record = record_factory('run', {'command': 'echo hello'}, json.dumps({'stdout': 'hello' + ending, 'exit_code': 0}))
    text = record._card.findChild(QPlainTextEdit, 'shellToolOutput')
    try:
        for size in (14, 18, 24, 14):
            apply_font_size(record, size)
            QApplication.processEvents()
            assert text.font().pixelSize() == typography.ui_px(SHELL_FONT_SIZE)
            assert text.edge_fades() == (False, False)
            assert text.height() < text.MAX_HEIGHT
            assert text.toPlainText() == '$ echo hello\n\nhello'
    finally:
        apply_font_size(record, typography.BODY_SIZE)


def test_file_edit_preview_keeps_context_and_copies_new_fragment(record_factory):
    from PySide6.QtGui import QTextFormat
    old = 'context\nold = 1\nlast'
    new = 'context\nnew = 2\nextra = 3\nlast'
    record = record_factory('edit', {'path': 'src/demo.py', 'old_string': old, 'new_string': new}, '已编辑')
    card = record._card
    assert card.objectName() == 'fileEditPreview'
    assert card.stats.text() == '+2 -1'
    assert [kind for kind in card.kinds if kind != 'context'] == ['removed', 'added', 'added']
    assert card.code.toPlainText() == 'context\nold = 1\nnew = 2\nextra = 3\nlast'
    selections = card.code.extraSelections()
    assert sum(bool(s.format.property(QTextFormat.Property.FullWidthSelection)) for s in selections) == 3
    assert [s.cursor.selectedText() for s in selections if s.cursor.hasSelection()] == ['old', '1', 'new', '2']
    card.copy_button.click()
    assert QApplication.clipboard().text() == new
    assert record.toggle.verb == '已编辑的文件'
    assert record.stats.isHidden()


def test_file_write_preview_and_failed_edit(record_factory):
    record = record_factory('write', {'path': 'new.py', 'content': 'one\ntwo'}, '已写入')
    assert record._card.stats.text() == '+2 -0'
    assert record._card.code.toPlainText() == 'one\ntwo'
    record.update_event(ToolEvent('detail', 'write', {}, ToolPhase.END, Result('权限不足', True)))
    assert record._card.objectName() == 'readableToolDetail'
    assert '权限不足' in '\n'.join(label.text() for label in record._card.findChildren(QLabel))


def test_edit_preview_wraps_source_without_losing_indentation_or_filename(record_factory):
    from codepulse.desktop.workspace.desktop_edit_preview import diff_background
    source = '    value = ' + repr('long content ' * 80) + '\n\n    return value'
    path = 'src/__visual_check.py'
    record = record_factory('write', {'path': path, 'content': source}, '已写入')
    card = record._card
    record.resize(360, 400)
    QApplication.processEvents()
    assert card.code.toPlainText() == source
    assert card.code.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert card.code.lineWrapMode() == QPlainTextEdit.LineWrapMode.WidgetWidth
    assert card.code.line_numbers == [1, 2, 3]
    assert card.code.document().firstBlock().blockFormat().background().color() == diff_background('added')
    assert card.code.font().pixelSize() < record.toggle.font().pixelSize()
    card.copy_button.click()
    assert QApplication.clipboard().text() == source
    record.toggle.click()
    assert record.toggle.arguments == '__visual_check.py'
    assert record.toggle.file_path == path


def test_edit_emphasis_after_emoji_preserves_correct_character_offsets(record_factory):
    record = record_factory('edit', {'path': 'emoji.py', 'old_string': 'label = "🚀 old"',
                                   'new_string': 'label = "🚀 new"'}, '已编辑')
    selections = record._card.code.extraSelections()
    assert [s.cursor.selectedText() for s in selections if s.cursor.hasSelection()] == ['old', 'new']


def test_edit_preview_uses_thicker_shared_overlay_without_a_bottom_scrollbar(record_factory):
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent
    from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar

    source = '\n'.join(f'{i}：长行自动换行；' * 12 for i in range(226))
    record = record_factory('write', {'path': '项目说明.md', 'content': source}, '已写入')
    card, code = record._card, record._card.code
    vertical, horizontal = code.verticalScrollBar(), code.horizontalScrollBar()
    assert isinstance(vertical, RevealScrollBar)
    assert isinstance(horizontal, RevealScrollBar)
    for width in (360, 900):
        record.resize(width, 450)
        card.apply_theme()
        for _ in range(4):
            QApplication.processEvents()
        assert vertical.maximum() > 0
        assert vertical.handle_rect().width() == 9 > RevealScrollBar.HANDLE_WIDTH
        assert vertical.width() == 14
        assert vertical.geometry().right() == code.viewport().geometry().right()
        assert vertical.geometry().bottom() == code.viewport().geometry().bottom()
        assert code.viewport().geometry().bottom() == code.height() - 1
        assert horizontal.sizeHint().height() == 0 and horizontal.isHidden()
        assert code.toPlainText() == source

    assert vertical.reveal_target() == 1.0
    assert vertical._reveal >= 0.99
    image = vertical.grab().toImage()
    ratio = image.devicePixelRatio()
    center = vertical.handle_rect().center()
    assert image.pixelColor(round(center.x() * ratio), round(center.y() * ratio)).alpha() > 0
    assert vertical.ink_token() == 'scrollbar'
    point = QPointF(vertical.handle_rect().center())
    QApplication.sendEvent(vertical, QEnterEvent(point, point, point))
    assert vertical.reveal_target() == 1.0
    assert vertical.ink_token() == 'scrollbar_hover'
    QApplication.sendEvent(vertical, QEvent(QEvent.Type.Leave))
    assert vertical.reveal_target() == 1.0
    assert vertical.ink_token() == 'scrollbar'


@pytest.mark.parametrize('name,arguments', [
    ('run', {'command': 'check'}),
    ('search', {'pattern': 'check'}),
    ('read', {'path': 'demo.py'}),
    ('write', {'path': 'demo.py', 'content': 'print(1)\n' * 300}),
])
def test_reopening_tool_reuses_card_and_reading_position(record_factory, monkeypatch, name, arguments):
    record = record_factory(name, arguments, 'result\n' * 300)
    card = record._card
    editor = card.findChild(QPlainTextEdit)
    bar = editor.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    cursor = editor.textCursor()
    cursor.setPosition(editor.firstVisibleBlock().position())
    cursor.setPosition(cursor.position() + 3, cursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    QApplication.processEvents()
    position, selected = bar.value(), cursor.selectedText()

    def unexpected_build(*_):
        pytest.fail('Unchanged tool details must not be rebuilt on disclosure')

    monkeypatch.setattr(record, '_build_card', unexpected_build)
    record.toggle.click()
    record.toggle.click()
    QApplication.processEvents()
    assert record._card is card
    assert bar.value() == position
    assert editor.textCursor().selectedText() == selected


@pytest.mark.parametrize('updated', ['after', 'after\n' * 6000], ids=['short', 'long'])
def test_closed_tool_invalidates_cached_card_when_result_changes(record_factory, updated):
    record = record_factory('run', {'command': 'check'}, json.dumps({'stdout': 'before', 'exit_code': 0}))
    old = record._card
    record.toggle.click()
    record.update_event(ToolEvent('detail', 'run', {}, ToolPhase.END,
                                 Result(json.dumps({'stdout': updated, 'exit_code': 0}))))
    assert record._card is old
    record.toggle.click()
    assert record._card is not old
    assert record._card.findChild(QPlainTextEdit, 'shellToolOutput').toPlainText() == '$ check\n\n' + updated.rstrip('\n')


def test_large_edit_decorates_visible_lines_and_colors_new_rows_on_scroll(record_factory):
    from PySide6.QtGui import QTextFormat
    from codepulse.desktop.workspace.desktop_edit_preview import diff_background

    source = '\n'.join(f'value_{index} = {index}' for index in range(1600))
    record = record_factory('write', {'path': 'large.py', 'content': source}, '已写入')
    card, code = record._card, record._card.code
    assert code.toPlainText() == source
    assert len(code.extraSelections()) < 60
    assert code.document().lastBlock().userState() == -1
    code.verticalScrollBar().setValue(code.verticalScrollBar().maximum())
    QApplication.processEvents()
    assert code.document().lastBlock().userState() == int(theme.is_dark())
    assert code.document().lastBlock().blockFormat().background().color() == diff_background('added')
    assert any(selection.cursor.blockNumber() == 1599
               and selection.format.property(QTextFormat.Property.FullWidthSelection)
               for selection in code.extraSelections())
    theme.set_theme('light' if theme.is_dark() else 'dark')
    card.apply_theme()
    assert code.document().lastBlock().userState() == int(theme.is_dark())
    assert code.document().lastBlock().blockFormat().background().color() == diff_background('added')
    code.verticalScrollBar().setValue(0)
    QApplication.processEvents()
    assert code.document().firstBlock().userState() == int(theme.is_dark())
    assert code.document().firstBlock().blockFormat().background().color() == diff_background('added')
    card.copy_button.click()
    assert QApplication.clipboard().text() == source


@pytest.mark.parametrize('name,code', [('find', 'timeout'), ('search', 'timeout'),
                                      ('discover_tools', 'tool_filtered')])
def test_readonly_lookup_problems_are_neutral_and_keep_diagnostics(record_factory, name, code):
    record = record_factory(name, {'path': 'Desktop'}, 'lookup diagnostics', failed=True,
                            code=code, execution_status='failed')
    assert record.quiet_failure and record.state == 'notice'
    assert record.dot._icon_role == 'activity_ink'
    assert '执行失败' not in record.toggle.text() and '结果不确定' not in record.toggle.text()
    assert '提示' in record.toggle.text()
    assert record.output == 'lookup diagnostics' and record.result.is_error
