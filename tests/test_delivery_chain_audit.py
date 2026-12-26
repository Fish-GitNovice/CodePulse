"""Acceptance and artifact status must agree across every verification entry point."""
import asyncio
import json

import pytest

from codepulse.agent.context import active_agent
from codepulse.artifacts import history_artifact_entries, validation_updates, verification_note
from codepulse.conversation import Conversation
from codepulse.llm import Message, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.tool import Result, new_default_registry
from codepulse.verification import CompletionTracker
from test_backend_chain import agent_for


def test_acceptance_can_validate_an_authorized_outside_deliverable(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    path = tmp_path / 'report.md'
    path.write_text('# Report', encoding='utf-8')
    agent = agent_for(root)
    async def check():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('verify_task', {'checks': [
                {'kind': 'file', 'path': str(path)}]})
    result = asyncio.run(check())
    assert not result.is_error, result.content
    assert json.loads(result.content)['checks'][0]['passed']
    assert not agent.registry.sandbox.contains(path)


@pytest.mark.parametrize('status', ['unsupported', 'issues_found'])
def test_incomplete_or_failed_check_never_covers_a_write(tmp_path, status):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete('write', 'write', {'path': 'report.xlsx'}), Result('saved'), read_only=False)
    tracker.observe(ToolCallComplete('check', 'validate_file', {'path': 'report.xlsx'}),
                    Result(json.dumps({'path': str(tmp_path / 'report.xlsx'), 'status': status})), read_only=True)
    assert tracker.assessment()['unverified_operations'], 'Unsupported/failed evidence cleared a write'


@pytest.mark.parametrize('details', [
    {'layout': {'status': 'unavailable', 'findings': []}},
    {'layout': {'status': 'partial', 'findings': []}},
    {'layout': {'status': 'rendered', 'findings': [{'kind': 'possible_missing_text'}]}},
    {'calculation': {'status': 'unverified'}},
])
def test_delivery_does_not_overstate_incomplete_layout_or_formula_checks(tmp_path, monkeypatch, details):
    (tmp_path / 'report.docx').write_bytes(b'placeholder')
    def validate(path, cancelled=None):
        return {'path': str(path), 'status': 'structure_valid', 'checks': ['package opened'], **details}
    monkeypatch.setattr('codepulse.documents.document_validation.validate_file', validate)
    result = asyncio.run(new_default_registry(tmp_path).execute('deliver', {'path': 'report.docx'}))
    assert result.verification['status'] == 'partial'
    assert verification_note(result.content) == '部分检查完成'


def test_formula_errors_are_reported_as_validation_failure(tmp_path, monkeypatch):
    (tmp_path / 'report.xlsx').write_bytes(b'placeholder')
    monkeypatch.setattr('codepulse.documents.document_validation.validate_file', lambda path, cancelled=None:
                        {'path': str(path), 'status': 'issues_found', 'cell_errors': ['Sheet1!A1: #DIV/0!']})
    result = asyncio.run(new_default_registry(tmp_path).execute('validate_file', {'path': 'report.xlsx'}))
    assert result.is_error


def test_later_validation_updates_existing_artifact_history_and_completion(tmp_path):
    path = tmp_path / 'report.md'
    report = {'path': str(path), 'status': 'structure_valid', 'checks': ['text decoded']}
    declaration = json.dumps({'path': str(path), 'verification': {'status': 'unverified'}})
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('d', 'deliver', {'path': str(path)})]),
        Message('user', '', tool_results=[ToolResultBlock('d', declaration)]),
        Message('assistant', '', tool_uses=[ToolUseBlock('v', 'validate_file', {'path': str(path)})]),
        Message('user', '', tool_results=[ToolResultBlock('v', json.dumps(report))]),
    ]
    assert history_artifact_entries(history, tmp_path) == [(path, '文件检查通过')]
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete('d', 'deliver', {'path': str(path)}), Result(declaration), read_only=False)
    tracker.observe(ToolCallComplete('v', 'validate_file', {'path': str(path)}), Result(json.dumps(report)), read_only=True)
    assert not tracker.assessment()['unverified_artifacts']


def test_validation_alone_does_not_create_an_artifact(tmp_path):
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('v', 'validate_file', {'path': 'notes.md'})]),
        Message('user', '', tool_results=[ToolResultBlock('v', json.dumps(
            {'path': str(tmp_path / 'notes.md'), 'status': 'structure_valid'}))]),
    ]
    assert history_artifact_entries(history, tmp_path) == []


@pytest.mark.parametrize('status,passed,note', [
    ('structure_valid', True, '文件检查通过'),
    ('structure_valid', False, '部分检查完成'),
    ('invalid', False, '校验未通过'),
    ('unsupported', False, '格式未校验'),
])
def test_acceptance_updates_saved_artifact_labels_from_actual_evidence(tmp_path, status, passed, note):
    path = tmp_path / 'report.md'
    arguments = {'checks': [{'kind': 'file', 'path': str(path)}]}
    content = json.dumps({'status': 'passed' if passed else 'failed', 'checks': [
        {'kind': 'file', 'passed': passed, 'evidence': {'path': str(path), 'status': status}}]})
    assert validation_updates('verify_task', arguments, content, tmp_path) == [(path, note)]
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('d', 'deliver', {'path': str(path)})]),
        Message('user', '', tool_results=[ToolResultBlock('d', json.dumps(
            {'path': str(path), 'verification': {'status': 'unverified'}}))]),
        Message('assistant', '', tool_uses=[ToolUseBlock('v', 'verify_task', arguments)]),
        Message('user', '', tool_results=[ToolResultBlock('v', content, not passed)]),
    ]
    assert history_artifact_entries(history, tmp_path) == [(path, note)]
    assert validation_updates('verify_task', {'checks': []}, content, tmp_path) == []


def test_successful_other_delivery_does_not_hide_partial_artifact(tmp_path):
    tracker = CompletionTracker(tmp_path)
    for path, status in [('first.docx', 'partial'), ('second.md', 'passed')]:
        tracker.observe(ToolCallComplete(path, 'deliver', {'path': path}), Result(json.dumps(
            {'path': path, 'verification': {'status': status}})), read_only=False)
    assert tracker.assessment()['status'] == 'partial'
    assert len(tracker.assessment()['unverified_artifacts']) == 1


@pytest.mark.parametrize('rechecked', [False, True])
def test_later_partial_check_is_not_hidden_by_unrelated_success(tmp_path, rechecked):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete('w', 'write', {'path': 'first.docx'}), Result('saved'), read_only=False)
    for number, (path, details) in enumerate([
            ('first.docx', {}),
            ('first.docx', {'layout': {'status': 'unavailable'}}),
            ('other.md', {})]):
        report = {'status': 'structure_valid', 'path': str(tmp_path / path), **details}
        tracker.observe(ToolCallComplete(str(number), 'validate_file', {'path': path}),
                        Result(json.dumps(report)), read_only=True)
    if rechecked:
        tracker.observe(ToolCallComplete('recheck', 'validate_file', {'path': 'first.docx'}), Result(json.dumps(
            {'path': str(tmp_path / 'first.docx'), 'status': 'structure_valid'})), read_only=True)
    assert tracker.assessment()['status'] == ('completed' if rechecked else 'partial')
    assert bool(tracker.assessment()['unverified_operations']) is not rechecked


def test_successful_explicit_file_acceptance_clears_pending_artifact(tmp_path):
    path = str(tmp_path / 'report.md')
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete('d', 'deliver', {'path': path}), Result(json.dumps(
        {'path': path, 'verification': {'status': 'partial'}})), read_only=False)
    tracker.observe(ToolCallComplete('v', 'verify_task', {}), Result(json.dumps(
        {'status': 'passed', 'checks': [{'kind': 'file', 'passed': True, 'evidence': {'path': path}}]})),
        read_only=True)
    assert tracker.assessment()['status'] == 'completed'
    assert not tracker.assessment()['unverified_artifacts']


@pytest.mark.parametrize('access', ['default', 'denied', 'disabled', 'session'])
def test_outside_acceptance_respects_existing_authorization(tmp_path, access):
    root = tmp_path / 'project'
    root.mkdir()
    path = tmp_path / 'report.md'
    path.write_text('# Report', encoding='utf-8')
    agent = agent_for(root, denied_tools=['validate_file'] if access == 'disabled' else [])
    engine = agent.permission_engine
    if access in {'default', 'session'}:
        engine.set_mode('default')
    if access == 'session':
        engine.allow_for_session('validate_file', {'path': str(path)})
    if access == 'denied':
        directory = root / 'rules'
        directory.mkdir()
        (directory / 'permissions.yaml').write_text(json.dumps({'rules': [
            {'rule': f'validate_file({path.as_posix()})', 'effect': 'deny'}]}), encoding='utf-8')
        engine.rules.reload()
    async def verify():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('verify_task', {'checks': [{'kind': 'file', 'path': str(path)}]})
    result = asyncio.run(verify())
    assert result.is_error is (access != 'session')
    assert not agent.registry.sandbox.contains(path)


def test_acceptance_cancellation_stops_the_validation_worker(tmp_path, monkeypatch):
    import threading
    (tmp_path / 'report.md').write_text('# Valid input', encoding='utf-8')
    started, stopped = threading.Event(), threading.Event()
    def validate(path, cancelled):
        started.set()
        if cancelled.wait(5):
            stopped.set()
        return {'path': str(path), 'status': 'structure_valid'}
    monkeypatch.setattr('codepulse.documents.document_validation.validate_file', validate)
    async def cancel():
        task = asyncio.create_task(new_default_registry(tmp_path).execute('verify_task', {'checks': [
            {'kind': 'file', 'path': 'report.md'}]}))
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(stopped.wait, 3)
    asyncio.run(cancel())


def test_deliver_explains_disabled_validate_file_separately_from_permission(tmp_path):
    path = tmp_path / 'chart.png'
    path.write_bytes(b'png')
    agent = agent_for(tmp_path, denied_tools=['validate_file'])
    async def run_deliver():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('deliver', {'path': str(path)})
    result = asyncio.run(run_deliver())
    payload = json.loads(result.content)
    assert payload['verification']['status'] == 'unverified'
    assert 'validate_file 工具未启用' in payload['verification']['not_checked'][0]
