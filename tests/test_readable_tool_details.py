"""Tool failures and unfamiliar result formats never default to debug JSON."""
import json

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from codepulse import desktop_theme as theme
from codepulse.agent import Phase, ToolEvent
from codepulse.desktop_chat import ToolRecord
from codepulse.tool import Result


@pytest.fixture(params=['light', 'dark'])
def record_factory(request):
    app = QApplication.instance() or QApplication([])
    previous = theme.current()
    theme.set_theme(request.param)
    records = []

    def create(name, arguments, output, *, failed=False, phase=Phase.END):
        record = ToolRecord(ToolEvent('detail', name, arguments, phase, Result(output, failed)))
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


def test_open_record_updates_from_waiting_to_failure_without_showing_raw_data(record_factory):
    record = record_factory('web_fetch', {'url': 'https://example.com'}, '等待执行结果…', phase=Phase.START)
    record.update_event(ToolEvent('detail', 'web_fetch', {}, Phase.END, Result('网络连接失败', True)))
    visible = '\n'.join(label.text() for label in record._card.findChildren(QLabel))
    assert '网络连接失败' in visible and 'https://example.com' in visible
    assert not record.content.isVisible()


def test_search_success_retains_source_cards(record_factory):
    record = record_factory('web_search', {'query': '天气'}, json.dumps({'results': [
        {'title': '天气预报', 'url': 'https://example.com', 'snippet': '明天多云'}]}))
    assert record._card.objectName() == 'toolResultCard'
    assert any(label.text() == '天气预报' for label in record._card.findChildren(QLabel))
    assert not record.content.isVisible()


@pytest.mark.parametrize('payload', [
    {'stdout': '', 'stderr': 'fatal: not a git repository', 'exit_code': 128, 'shell': 'cmd', 'cwd': 'C:/project'},
    {'stdout': '3 failed, 12 passed', 'stderr': '', 'exit_code': 1},
    {'stdout': 'partial test output', 'stderr': '', 'exit_code': -1, 'timed_out': True, 'timeout_seconds': 5},
])
def test_command_failure_exposes_actual_reason_and_partial_output(record_factory, payload):
    output = json.dumps(payload)
    if payload.get('timed_out'):
        output += '\n命令超时，已终止。'
    record = record_factory('run', {'command': 'check project'}, output, failed=True)
    visible = '\n'.join(label.text() for label in record._card.findChildren(QLabel))
    assert str(payload['exit_code']) in visible or '5 秒' in visible
    assert (payload['stderr'] or payload['stdout']) in visible
    assert '工具返回错误，未能完成本次操作' not in visible
