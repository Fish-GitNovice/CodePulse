from codepulse.agent.repair_guard import RepairGuard
from codepulse.llm import Message
from codepulse.prompt.reminder import extract_turn_ux_spec
from codepulse.spec_constraints import extract_constraints


def test_error_name_is_not_an_implicit_config_key(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text('timeout: 30')
    for goal, blocked in [('请修改 config.yaml 里的 timeout 为 60，解决 read_timeout 报错', False),
                          ('请修改 config.yaml 里的 read_timeout 键为 60', True)]:
        guard = RepairGuard(goal, str(tmp_path))
        guard.observe((str(path), path.read_text()))
        assert (guard.block('edit', {'path': path.name}) is not None) == blocked


def test_override_requires_evidence_from_imported_base(tmp_path):
    app = tmp_path / 'app.py'
    app.write_text('from base import Base\nclass App(Base): pass')
    guard = RepairGuard('修复 app.py 里的 handle_request 方法', str(tmp_path))
    guard.observe((str(app), app.read_text()))
    args = {'path': app.name, 'old_string': 'pass', 'new_string': 'def handle_request(self): return 201'}
    assert guard.block('edit', args)
    guard.observe((str(tmp_path / 'base.py'), 'class Other:\n def handle_request(self): pass'))
    assert guard.block('edit', args)
    guard.observe((str(tmp_path / 'base.py'), 'class Base:\n def handle_request(self): pass'))
    assert guard.block('edit', args) is None


def test_output_intent_and_literals():
    for prompt in ['只要代码能跑通，顺便用中文简明解释一下为什么这样写。请写一个 Python 函数判断回文字符串',
                   '帮我写一个 Python 函数，输入订单字典，只返回状态，并简要说明边界情况']:
        spec = extract_turn_ux_spec([Message('user', prompt)])
        assert not spec or not (spec.code_only or spec.value_only)
    assert not extract_constraints('请确保包含完整的错误处理逻辑')
    assert extract_constraints('必须包含“错误处理”')[0].literal == '错误处理'


def test_local_lengths_are_not_reply_budgets():
    goal = '帮我审查这段 100 字以内的产品简介是否合法，并给出 3 个修改方案'
    spec = extract_turn_ux_spec([Message('user', goal)])
    assert not spec or spec.explicit_max_chars is None
    assert not any(c.scope == 'chars' for c in extract_constraints(goal))
    assert [c.limit for c in extract_constraints(goal + '，回答不超过 200 字') if c.scope == 'chars'] == [200]
    spec = extract_turn_ux_spec([Message('user', '把下面文章的每段总结成一句话，并补充背景分析')])
    assert not spec or spec.explicit_max_sentences is None


def test_readback_and_function_explanation_skip_rewrite():
    from codepulse.agent.reply_calibration import audit_reply_ux

    for goal, answer in [
        ('请修改 README 里的错别字', '已修复 README.md 中的错别字，并已读回核对文件内容确认无误。'),
        ('写一个函数，只返回状态，并简要说明边界情况', 'def status(order): return order.get("status")\n缺少字段时返回 None。'),
    ]:
        assert not [v for v in audit_reply_ux([Message('user', goal)], answer) if not v.advisory]


def test_large_workflow_leaves_space_for_other_reminders():
    from codepulse.prompt.budget_planner import REMINDER_MAX_TOKENS, _estimate_tokens, bound_reminder_text
    from codepulse.prompt.reminder import system_reminder
    from codepulse.ui_quality import workflow_reminder

    workflow = workflow_reminder(game=True, graphics=True, recreate=True, figure=True)
    bounded, _ = bound_reminder_text(system_reminder(workflow) + '\n' + system_reminder('保留最终校验'))
    assert '保留最终校验' in bounded
    assert _estimate_tokens(bounded) <= REMINDER_MAX_TOKENS
    assert bounded.count('<system-reminder>') == bounded.count('</system-reminder>')
