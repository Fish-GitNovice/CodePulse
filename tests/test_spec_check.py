"""交付前的规格回查：抽得准、判得动、修一次、判不了就如实说。"""
import asyncio
from copy import deepcopy

from codepulse.agent import Agent, PlanMode
from codepulse.agent.spec_check import audit, checklist_reminder, extract_constraints
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta
from codepulse.tool import new_default_registry


class Provider:
    name = model = 'offline'
    context_window = 100_000
    capabilities = frozenset({'tool_use'})

    def __init__(self, scripts):
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            yield event


def collect(agent, conversation, mode=PlanMode.NORMAL):
    async def run():
        return [event async for event in agent.run(conversation, mode)]
    return asyncio.run(run())


def test_extraction_keeps_limits_literals_and_file_names():
    spec = '''请写一份周报，输出 weekly.md。
1. 每页不超过 5 条要点。
2. 明细最多 12 行。
3. 结论必须包含 `2026-04/A`。
4. 不要修改 test_stats.py。
'''
    kinds = [(item.kind, item.limit, item.unit, item.scope, item.literal, item.path)
             for item in extract_constraints(spec)]
    assert ('limit', 5, '条', 'page', '', '') in kinds
    assert ('limit', 12, '行', 'list', '', '') in kinds
    assert ('require', 0, '', 'list', '2026-04/A', '') in kinds
    assert ('file', 0, '', 'list', '', 'weekly.md') in kinds


def test_prose_without_measurable_constraints_extracts_nothing():
    # 语义要求（"写得深入"）没有证据可判，宁可抽不出来也不能制造假阳性。
    assert extract_constraints('帮我分析这个项目的架构是否合理，指出主要风险。') == []


def test_numbers_inside_code_fences_are_data_not_spec():
    assert extract_constraints('跑一下这段：\n```\nfor i in range(50):\n```\n') == []


def test_audit_flags_overflowing_list_and_missing_literal(tmp_path):
    constraints = extract_constraints('要点最多 3 条，结论必须包含 `2026-04/A`。')
    answer = '## 要点\n- a\n- b\n- c\n- d\n\n结论：已按季度汇总。'
    violations = audit(constraints, answer, project=tmp_path, artifacts=[])
    assert any('超过上限 3' in item for item in violations)
    assert any('2026-04/A' in item for item in violations)
    assert audit(constraints, '要点：\n- a\n- b\n结论：2026-04/A 口径。', project=tmp_path, artifacts=[]) == []


def test_audit_reads_delivered_files_for_required_literals(tmp_path):
    report = tmp_path / 'weekly.md'
    report.write_text('净额 1760.00，口径 2026-04/A。', encoding='utf-8')
    constraints = extract_constraints('结论必须包含 `2026-04/A`。')
    assert audit(constraints, '详见 weekly.md。', project=tmp_path, artifacts=[str(report)]) == []


def test_missing_deliverable_file_is_reported(tmp_path):
    constraints = extract_constraints('输出 weekly.md。')
    assert any('weekly.md' in item for item in audit(constraints, '已生成。', project=tmp_path, artifacts=[]))


def test_checklist_reminder_is_data_not_prose_when_empty():
    assert checklist_reminder([]) == ''
    assert '不超过 3条' in checklist_reminder(extract_constraints('最多 3 条。'))


def test_violation_gets_exactly_one_bounded_repair(tmp_path):
    provider = Provider([
        [TextDelta('要点如下：\n- a\n- b\n- c\n- d\n- e\n'), StreamEnd()],
        [TextDelta('精简后的要点：\n- a\n- b\n'), StreamEnd()],
    ])
    conversation = Conversation()
    conversation.add_user('总结要点，最多 3 条。')
    events = collect(Agent(provider, new_default_registry(tmp_path)), conversation)

    assert events[-1].done and not any(event.err for event in events)
    assert len(provider.requests) == 2
    # 未满足项随下一轮请求下发，且带着本地实测结果而不是泛泛提醒
    assert '已核对出未满足项' in provider.requests[1].reminder
    assert '超过上限 3' in provider.requests[1].reminder
    assert conversation.history[-1].content.startswith('精简后的要点')


def test_compliant_answer_is_delivered_without_an_extra_round(tmp_path):
    provider = Provider([[TextDelta('要点：\n- a\n- b\n'), StreamEnd()]])
    conversation = Conversation()
    conversation.add_user('总结要点，最多 3 条。')
    events = collect(Agent(provider, new_default_registry(tmp_path)), conversation)

    assert len(provider.requests) == 1
    assert events[-1].done
    assert conversation.history[-1].content == '要点：\n- a\n- b\n'


def test_unfixed_violation_is_stated_instead_of_passing_silently(tmp_path):
    provider = Provider([
        [TextDelta('- a\n- b\n- c\n- d\n- e\n'), StreamEnd()],
        [TextDelta('- a\n- b\n- c\n- d\n- e\n- f\n'), StreamEnd()],
    ])
    conversation = Conversation()
    conversation.add_user('总结要点，最多 3 条。')
    events = collect(Agent(provider, new_default_registry(tmp_path)), conversation)

    assert len(provider.requests) == 2
    final = conversation.history[-1].content
    assert '规格核对' in final and '超过上限 3' in final
    assert any(event.notice_kind == 'verification' for event in events)
