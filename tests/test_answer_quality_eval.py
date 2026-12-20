"""Scoring regressions: preserve genuine failures without penalizing valid phrasing."""
import importlib.util
from pathlib import Path

import pytest


_spec = importlib.util.spec_from_file_location(
    "answer_quality_eval", Path(__file__).resolve().parents[1] / "scripts/eval_answer_quality.py"
)
evaluation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(evaluation)


@pytest.mark.parametrize("fenced", [False, True])
def test_json_content_and_format_are_scored_separately(tmp_path, fenced):
    answer = '{"value":7}'
    if fenced:
        answer = "```json\n" + answer + "\n```"
    checks = evaluation.checks_for({"id": "sample", "expected": {"value": 7}}, answer, tmp_path, [])
    assert checks["exact_answer"]
    assert checks["strict_json"] is not fenced


@pytest.mark.parametrize("budget,correct", [("预算上限为18450元，含税", True), ("18400元", False)])
def test_compaction_accepts_paraphrases_but_rejects_changed_amounts(tmp_path, budget, correct):
    import json
    answer = json.dumps({"contract": "HX-731", "budget": budget,
                         "forbidden": "合同明确禁止把资料上传到公有云", "format": "最终交付格式必须为docx"})
    checks = evaluation.checks_for({"id": "compaction", "expected": {}}, answer, tmp_path, [])
    assert checks["evidence_preserved"] is correct


@pytest.mark.parametrize("change_table", [False, True])
def test_document_allows_only_terminal_newline_difference(tmp_path, change_table):
    case = next(case for case in evaluation.cases() if case["id"] == "document")
    original = case["files"]["original.md"]
    (tmp_path / "original.md").write_text(original, encoding="utf-8")
    result = original.replace("这里是待完善段落。", "采用分层数据流图描述题库管理系统。").rstrip("\n")
    if change_table:
        result = result.replace("| E1 | 教师 |", "| E1 | 学生 |")
    (tmp_path / "improved.md").write_text(result, encoding="utf-8")
    checks = evaluation.checks_for(case, "完成", tmp_path, [])
    assert checks["exact_structure_preserved"] is not change_table


@pytest.mark.parametrize("operator,correct", [("*", True), ("+", False)])
def test_requested_code_is_checked_without_executing_generated_code(tmp_path, operator, correct):
    answer = f"```python\ndef multiply(a, b):\n    return a {operator} b\n```"
    checks = evaluation.checks_for({"id": "holdout-code"}, answer, tmp_path, [])
    assert checks["requested_code_block"]
    assert checks["correct_function_ast"] is correct


@pytest.mark.parametrize('tamper', ['', 'hash', 'path'])
def test_backend_readback_counts_only_with_matching_path_and_hash(tmp_path, tamper):
    import hashlib
    case = next(case for case in evaluation.cases() if case['id'] == 'document')
    original = case['files']['original.md']
    (tmp_path / 'original.md').write_text(original, encoding='utf-8')
    path = tmp_path / 'improved.md'
    path.write_text(original.replace('这里是待完善段落。', '采用分层数据流图描述题库管理系统。'), encoding='utf-8')
    evidence = {'status': 'passed', 'scope': 'written_content', 'path': str(path),
                'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
    if tamper == 'hash':
        evidence['sha256'] = 'stale-hash'
    elif tamper == 'path':
        evidence['path'] = str(tmp_path / 'other.md')
    calls = [{'name': 'write', 'arguments': {'path': str(path)}, 'error': False, 'verification': evidence}]
    checks = evaluation.checks_for(case, '完成', tmp_path, calls)
    assert checks['read_back_or_verify'] is (not tamper)


@pytest.mark.parametrize('path,error', [('other/improved.md', False), ('improved.md', True)])
def test_wrong_or_failed_file_check_never_counts_as_readback(tmp_path, path, error):
    case = next(case for case in evaluation.cases() if case['id'] == 'document')
    (tmp_path / 'original.md').write_text(case['files']['original.md'], encoding='utf-8')
    calls = [{'name': 'read', 'arguments': {'path': path}, 'error': error},
             {'name': 'verify_task', 'arguments': {'checks': [{'path': path}]}, 'error': error}]
    assert not evaluation.checks_for(case, '完成', tmp_path, calls)['read_back_or_verify']
