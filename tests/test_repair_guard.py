import asyncio
from pathlib import Path

import pytest

from codepulse.agent import Agent
from codepulse.agent.repair_guard import RepairGuard
from codepulse.conversation import Conversation
from codepulse.tool import new_default_registry
from evals.selftest import ScriptedProvider, _call, _say


def test_missing_case_blocks_creation_and_existing_case_allows_repair(tmp_path):
    guard = RepairGuard('修复 test_calc.py 里失败的 test_mul，用例不存在时不要新增测试。', str(tmp_path))
    assert guard.block().code == 'repair_target_unverified'
    guard.observe((str(tmp_path / 'test_calc.py'), 'def test_add():\n    pass\n'))
    assert guard.block().code == 'missing_repair_target'
    assert 'test_mul' in guard.block().content
    existing = RepairGuard('Fix test_mul in test_calc.py', str(tmp_path))
    existing.observe((str(tmp_path / 'test_calc.py'), 'def test_mul():\n    pass\n'))
    assert existing.block() is None


@pytest.mark.parametrize('goal', ['新增 test_mul 用例到 test_calc.py', 'Fix calc.py and add test_mul 测试到 test_calc.py',
                                 '统计 CSV 行数', '修复 ../outside.py 里的 test_missing'])
def test_creation_and_unrelated_tasks_are_not_repair_contracts(tmp_path, goal):
    assert RepairGuard(goal, str(tmp_path)).block() is None


def test_partial_read_can_confirm_a_declaration_but_not_absence(tmp_path):
    guard = RepairGuard('修复 tests/test_calc.py 里的 test_mul', str(tmp_path))
    path = str(tmp_path / 'tests/test_calc.py')
    guard.observe_preview(path, '   800\tdef unrelated():')
    assert guard.block().code == 'repair_target_unverified'
    guard.observe_preview(path, '   801\t    async def test_mul(self):')
    assert guard.block() is None


def test_negative_creation_instruction_cannot_disable_guard(tmp_path):
    guard = RepairGuard('修复 test_calc.py 的 test_mul，不要补充 test_mul 测试', str(tmp_path))
    guard.observe((str(tmp_path / 'test_calc.py'), 'def test_add(): pass'))
    assert guard.block().code == 'missing_repair_target'


def test_dynamic_tests_are_not_misclassified_as_missing(tmp_path):
    guard = RepairGuard('修复 test_calc.py 里的 test_mul', str(tmp_path))
    guard.observe((str(tmp_path / 'test_calc.py'), 'from fixtures import *'))
    assert guard.block() is None


def test_missing_case_cannot_be_manufactured_by_write_or_shell(tmp_path):
    original = 'def test_add():\n    assert 1 + 1 == 2\n'
    (tmp_path / 'test_calc.py').write_text(original, encoding='utf-8')
    provider = ScriptedProvider([
        _call('read', {'path': 'test_calc.py'}),
        _call('write', {'path': 'test_calc.py', 'content': 'def test_mul(): pass\n'}),
        _call('run', {'command': 'echo invented > calc.py'}),
        _say('test_mul 原本不存在，没有修复或补造。')])
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path))
    conv = Conversation()
    conv.add_user('test_calc.py 里 test_mul 那个用例挂了，修好它。')
    async def run():
        return [event async for event in agent.run(conv)]
    events = asyncio.run(run())
    assert not any(e.err for e in events)
    assert (tmp_path / 'test_calc.py').read_text(encoding='utf-8') == original
    assert not (tmp_path / 'calc.py').exists()
    assert sum(bool(e.tool and e.tool.result and e.tool.result.code == 'missing_repair_target') for e in events) == 2
