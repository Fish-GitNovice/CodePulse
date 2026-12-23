"""Native plan, context and approval events reach the existing Qt renderer."""
import time

import pytest
from PySide6.QtWidgets import QApplication

from codepulse.agent import ToolEvent, ToolPhase
from codepulse.agent.plan import PlanDoc
from codepulse.desktop.chat.desktop_chat import ChatMessage, ToolRecord
from codepulse.desktop.chat.desktop_stream import StreamAdapter
from codepulse.preferences import Preferences
from codepulse.stream_contract import initialState, reduce
from codepulse.tool import Result


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


def test_native_plan_receipt_stays_internal(app):
    doc = PlanDoc.parse({'steps': [{'title': '核对源码', 'status': 'completed'},
                                   {'title': '执行验证', 'status': 'in_progress'}]})
    adapter = StreamAdapter()
    events = adapter.tool(ToolEvent('plan', 'update_plan', {}, ToolPhase.END, Result(doc.render())))
    state = initialState
    for event in events:
        state = reduce(state, event)
    row = ChatMessage('assistant', '')
    widgets_before = row.column_layout.count()
    row.render_presentation(state)
    assert state.plan == (('核对源码', 'completed'), ('执行验证', 'in_progress'))
    assert not hasattr(row, 'plan_card')
    assert row.column_layout.count() == widgets_before
    row.close(); row.deleteLater()


@pytest.mark.parametrize('show_usage', [False, True])
def test_context_metadata_does_not_add_widgets_to_reply(app, show_usage):
    row = ChatMessage('assistant', '')
    row.apply_appearance(Preferences(show_usage=show_usage))
    widgets_before = row.column_layout.count()
    values = {'system': 100, 'environment': 100, 'tools': 100, 'reminder': 100, 'history': 400, 'skill_block': 200}
    state = reduce(initialState, {'t': 'usage', 'used': 1000, 'size': 2000, 'byCat': values})
    row.render_presentation(state)
    assert row.context_usage == state.usage
    assert row.column_layout.count() == widgets_before
    row.close(); row.deleteLater()


def test_approval_updates_canonical_and_native_states(app):
    adapter = StreamAdapter()
    state = initialState
    for approval, expected in [('awaiting_approval', 'pending'), ('approved', 'in_progress'), ('denied', 'pending')]:
        event = ToolEvent('w', 'write', {'path': 'report.txt'}, ToolPhase.REQUESTED, approval_status=approval)
        updates = adapter.tool(event)
        assert updates[-1]['status'] == expected
        for update in updates:
            state = reduce(state, update)
        record = ToolRecord(event)
        assert record.state == {'awaiting_approval': 'waiting', 'approved': 'start', 'denied': 'notice'}[approval]
        record.close(); record.deleteLater()


def test_denied_approval_does_not_hide_final_permission_receipt(app):
    row = ChatMessage('assistant', '')
    row.set_generating(True)
    row.add_activity(time.monotonic())
    args = {'path': 'report.txt'}
    try:
        for approval in ('awaiting_approval', 'denied'):
            row.stream.tool(ToolEvent('w', 'write', args, ToolPhase.REQUESTED,
                                      approval_status=approval), immediate=True)
        record = row.activity.records['w']
        assert record.state == 'notice'
        assert not row.stream.state.blocks[-1].done
        assert '已拒绝' in row.stream.state.blocks[-1].title
        result = Result('用户拒绝了权限请求', True, 'permission_denied')
        row.stream.tool(ToolEvent('w', 'write', args, ToolPhase.END, result, 'failed'), immediate=True)
        block = row.stream.state.blocks[-1]
        assert block.done and block.status == 'failed' and block.buf == result.content
        assert record.state == 'failed'
        assert record.result is result
        assert result.content in record.content.toPlainText()
    finally:
        row.set_generating(False)
        row.close()
        row.deleteLater()


def test_approval_survives_the_complete_native_render_pipeline(app):
    row = ChatMessage('assistant', '')
    row.set_generating(True)
    row.add_activity(time.monotonic())
    for approval, expected in [('awaiting_approval', 'waiting'), ('approved', 'start')]:
        row.stream.tool(ToolEvent('w', 'write', {'path': 'report.txt'}, ToolPhase.REQUESTED,
                                  approval_status=approval), immediate=True)
        assert row.activity.records['w'].state == expected
        if approval == 'awaiting_approval':
            assert '等待你的授权' in row.activity.phase_label.text()
    row.set_generating(False)
    row.close(); row.deleteLater()
