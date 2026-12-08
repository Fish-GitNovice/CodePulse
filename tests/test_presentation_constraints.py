import asyncio
import json
from zipfile import ZipFile

import pytest

from codepulse.documents.presentation_validation import NS, check_presentation
from codepulse.tool import new_default_registry
from codepulse.verification import CompletionTracker
from codepulse.llm import ToolCallComplete
from codepulse.tool import Result


def make_deck(path, bullets=3, title=True, size='3200', chart=True):
    prefix = f'<p:sld xmlns:p="{NS["p"]}" xmlns:a="{NS["a"]}" xmlns:r="{NS["r"]}" xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"><p:cSld><p:spTree>'
    heading = ('<p:sp><p:nvSpPr><p:nvPr>' + ('<p:ph type="title"/>' if title else '')
               + '</p:nvPr></p:nvSpPr><p:txBody><a:p><a:r>'
               + (f'<a:rPr sz="{size}"/>' if size else '')
               + '<a:t>Quarter report</a:t></a:r></a:p></p:txBody></p:sp>')
    body = '<p:sp><p:txBody>' + '<a:p><a:r><a:t>point</a:t></a:r></a:p>' * bullets + '</p:txBody></p:sp>'
    graphic = '<c:chart r:id="chart"/>' if chart else '<p:pic/>'
    with ZipFile(path, 'w') as book:
        book.writestr('ppt/presentation.xml', f'<p:presentation xmlns:p="{NS["p"]}" xmlns:r="{NS["r"]}"><p:sldIdLst><p:sldId r:id="s1"/></p:sldIdLst></p:presentation>')
        book.writestr('ppt/_rels/presentation.xml.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="s1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/></Relationships>')
        book.writestr('ppt/slides/slide1.xml', prefix + heading + body + graphic + '</p:spTree></p:cSld></p:sld>')
        book.writestr('ppt/slides/_rels/slide1.xml.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="chart" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" Target="../charts/chart1.xml"/></Relationships>')
        book.writestr('ppt/charts/chart1.xml', '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"><c:chart><c:plotArea/></c:chart></c:chartSpace>')


@pytest.mark.parametrize('options,rules,passed', [
    ({}, {'slide_count': 1, 'max_body_paragraphs': 5, 'min_title_pt': 28, 'require_chart': True}, True),
    ({'bullets': 10}, {'max_body_paragraphs': 5}, False),
    ({'title': False}, {'title_placeholder': True}, False),
    ({'size': ''}, {'min_title_pt': 28}, False),
    ({'size': '2700'}, {'min_title_pt': 28}, False),
    ({'chart': False}, {'require_chart': True}, False),
    ({}, {'require_table': True}, False),
    ({}, {'min_table_rows': 4}, False),
    ({}, {'min_notes_chars': 15}, False),
    ({}, {'title_contains': 'missing'}, False),
    ({}, {'slide_count': 6}, False),
])
def test_constraints_read_actual_ooxml(tmp_path, options, rules, passed):
    path = tmp_path / 'deck.pptx'
    make_deck(path, **options)
    ok, evidence = check_presentation(path, rules)
    assert ok is passed
    assert bool(evidence['failures']) is not passed


def test_real_tool_validates_and_reports_failed_requirement(tmp_path):
    make_deck(tmp_path / 'deck.pptx', bullets=10)
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('verify_task', {'checks': [
        {'kind': 'presentation', 'path': str(tmp_path / 'deck.pptx'), 'slide': 1,
         'rules': {'max_body_paragraphs': 5}}]}))
    assert result.is_error
    report = json.loads(result.content)
    assert '10' in report['checks'][0]['evidence']['failures'][0]


def test_missing_slide_and_empty_rules_fail(tmp_path):
    path = tmp_path / 'deck.pptx'; make_deck(path)
    with pytest.raises(ValueError):
        check_presentation(path, {'title_placeholder': True}, slide=2)
    with pytest.raises(ValueError):
        check_presentation(path, {})


def test_format_validation_supports_pptx(tmp_path):
    from codepulse.documents.document_validation import validate_file
    path = tmp_path / 'deck.pptx'; make_deck(path)
    report = validate_file(path)
    assert report['status'] == 'structure_valid'
    assert report['slide_count'] == 1


def test_reference_office_deck_passes_declared_contract(tmp_path):
    pytest.importorskip('pptx')
    from scripts.selftest_hard import _gold_deck
    _gold_deck(tmp_path)
    path = tmp_path / 'deck.pptx'
    assert check_presentation(path, {'slide_count': 6, 'min_title_pt': 28, 'min_notes_chars': 15})[0]
    assert check_presentation(path, {'max_body_paragraphs': 5}, slide=2)[0]
    assert check_presentation(path, {'min_table_rows': 4, 'min_table_columns': 3}, slide=3)[0]
    assert check_presentation(path, {'require_chart': True}, slide=5)[0]


def test_presentation_checks_obey_existing_read_filter(tmp_path):
    from codepulse.agent import Agent
    from codepulse.agent.context import active_agent
    from codepulse.conversation import Conversation
    path = tmp_path / 'deck.pptx'; make_deck(path)
    registry = new_default_registry(tmp_path)
    class Provider:
        name = model = 'offline'
    agent = Agent(Provider(), registry, denied_tools=['read'])
    async def run():
        with active_agent(agent, Conversation()):
            return await registry.execute('verify_task', {'checks': [
                {'kind': 'presentation', 'path': str(path), 'rules': {'slide_count': 1}}]})
    result = asyncio.run(run())
    assert result.is_error and '不允许读取' in result.content


def test_hard_run_retains_artifacts_and_returns_failure(tmp_path, monkeypatch):
    from evals import hard_run
    from evals.harness.spec import TaskResult
    monkeypatch.setattr(hard_run, 'ROOT', tmp_path)
    class Task:
        id = 'sample'
    async def fake(task, provider, *, base, timeout):
        base.mkdir(parents=True)
        (base / 'proof.txt').write_text('keep')
        return TaskResult(task.id, 'tool', False, 'failed requirement')
    monkeypatch.setattr(hard_run, 'run_task', fake)
    output = tmp_path / 'results.json'
    assert not asyncio.run(hard_run._run([Task()], None, 30, output))
    report = json.loads(output.read_text(encoding='utf-8'))
    from pathlib import Path
    assert (Path(report['workspace']) / 'sample' / 'proof.txt').read_text() == 'keep'


def test_hidden_test_output_uses_same_encoding_as_child(tmp_path, monkeypatch):
    from evals.harness import ability
    from types import SimpleNamespace
    def fake(*args, **kwargs):
        assert kwargs['encoding'] == kwargs['env']['PYTHONIOENCODING'] == 'utf-8'
        return SimpleNamespace(returncode=1, stdout='中文失败输出', stderr='')
    monkeypatch.setattr(ability.subprocess, 'run', fake)
    passed, detail = ability._pytest(tmp_path, 'test_sample.py')
    assert not passed and detail == '中文失败输出'


def test_failed_constraint_not_erased_by_format_check(tmp_path):
    tracker = CompletionTracker(tmp_path)
    path = str(tmp_path / 'deck.pptx')
    condition = {'kind': 'presentation', 'path': path, 'rules': {'max_body_paragraphs': 5}}
    for kind, passed in [('presentation', False), ('file', True)]:
        tracker.observe(ToolCallComplete(kind, 'verify_task', {}), Result(json.dumps({
            'status': 'passed' if passed else 'failed', 'checks': [
                {'kind': kind, 'passed': passed, 'condition': condition if kind == 'presentation' else {'kind': 'file', 'path': path},
                 'evidence': {'path': path}}]})), read_only=True)
    assert tracker.assessment()['status'] == 'partial'
