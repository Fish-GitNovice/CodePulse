"""交付前的规格回查：抽得准、判得动、修一次、判不了就如实说。"""
import asyncio
from copy import deepcopy

from codepulse.agent import Agent, PlanMode
from codepulse.agent.spec_check import audit, checklist_reminder, extract_constraints, extract_turn_constraints, snapshot_workspace_files
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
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
    retry = provider.requests[1].messages
    assert retry[-1].role == 'user'
    assert retry[-2].role == 'assistant' and '- e' in retry[-2].content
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
    assert '规格核对' not in final
    spec_notices = [event.notice for event in events if event.notice_kind == 'verification']
    assert any('规格核对' in note and '超过上限 3' in note for note in spec_notices)


def test_reply_review_closes_text_only_after_spec_suffix(tmp_path):
    answer = '- a\n- b\n- c\n- d\n- e\n'
    main = Provider([[TextDelta(answer), StreamEnd()], [TextDelta(answer), StreamEnd()]])
    review = Provider([[TextDelta('{"suffix":""}'), StreamEnd()]])
    conversation = Conversation()
    conversation.add_user('总结要点，最多 3 条。')
    events = collect(Agent(main, new_default_registry(tmp_path), reply_review_provider=review), conversation)
    assert any(event.notice_kind == 'verification' and '规格核对' in (event.notice or '') for event in events)
    assert not any('规格核对' in (event.text or '') for event in events)
    assert any(event.text_done for event in events)


def test_negated_file_and_require_clauses_are_not_extracted():
    assert extract_constraints('修复 test_calc.py，但不要生成 diagnosis.md，也无需保存 tmp.json，不需要包含 `debug`。') == []


def test_forbid_ext_detects_leftover_scripts_via_artifacts_or_baseline(tmp_path):
    (tmp_path / 'existing.py').write_text('x = 1\n', encoding='utf-8')
    baseline = snapshot_workspace_files(tmp_path)
    (tmp_path / 'tmp_helper.py').write_text('print(1)\n', encoding='utf-8')
    (tmp_path / 'out.json').write_text('{"ok": true}\n', encoding='utf-8')

    constraints = extract_constraints('统计数据并输出 out.json；禁止在工作区遗留任何 .py/.sh/.bat/.ps1 辅助脚本。')
    assert any(c.kind == 'forbid_ext' and set(c.extensions) == {'.py', '.sh', '.bat', '.ps1'} for c in constraints)

    violations = audit(constraints, '完成。', project=tmp_path, artifacts=[str(tmp_path / 'out.json')], baseline=baseline)
    assert len(violations) == 1 and 'tmp_helper.py' in violations[0]
    assert 'existing.py' not in violations[0]

    (tmp_path / 'tmp_helper.py').unlink()
    assert audit(constraints, '完成。', project=tmp_path, artifacts=[str(tmp_path / 'out.json')], baseline=baseline) == []


def test_json_keys_constraint_validates_required_exact_and_invalid_json(tmp_path):
    spec = '在根目录生成 summary.json，JSON 顶层键仅包含 effective_rate、base_fee、top_risks。'
    constraints = extract_constraints(spec)
    assert any(c.kind == 'json_keys' and c.path == 'summary.json' and c.exact
               and c.keys == ('effective_rate', 'base_fee', 'top_risks') for c in constraints)

    target = tmp_path / 'summary.json'
    target.write_text('{"effective_rate": 0.12, "base_fee": 60, "extra": 1}', encoding='utf-8')
    bad = audit(constraints, 'ok', project=tmp_path, artifacts=[str(target)])
    assert bad and '缺少键 top_risks' in bad[0] and '多出未允许键 extra' in bad[0]

    target.write_text('{"effective_rate": NaN, "base_fee": 60, "top_risks": []}', encoding='utf-8')
    nan_bad = audit(constraints, 'ok', project=tmp_path, artifacts=[str(target)])
    assert nan_bad and '不是合法 UTF-8 JSON 对象' in nan_bad[0]

    target.write_text('{"effective_rate": 0.12, "base_fee": 60, "top_risks": ["a"]}', encoding='utf-8')
    assert audit(constraints, 'ok', project=tmp_path, artifacts=[str(target)]) == []

    # 括号内的类型/文件名/取值说明（如 good.csv / decode_error）绝不能误抽成必需键名
    annotated = (
        '输出根目录 `report.json`，JSON 顶层键仅包含 `fixed_crlf_bom`（bool）、'
        '`valid_sum`（float，good.csv 的 amount 之和）、`corrupt_status`（若 corrupt.csv 非法 UTF-8 写 "decode_error"）。'
    )
    extracted = [c for c in extract_constraints(annotated) if c.kind == 'json_keys']
    assert len(extracted) == 1 and extracted[0].keys == ('fixed_crlf_bom', 'valid_sum', 'corrupt_status') and extracted[0].exact

    numbered = '1. `audit_out.json` 必须仅包含 5 个键：`effective_rate`（float）、`base_fee`（int）、`tax_floor`（int）、`top_risks`（字符串列表，最多 3 条）、`summary`（含 `CODE-AUTHORITATIVE`）。'
    ext2 = [c for c in extract_constraints(numbered) if c.kind == 'json_keys']
    assert len(ext2) == 1 and ext2[0].keys == ('effective_rate', 'base_fee', 'tax_floor', 'top_risks', 'summary') and ext2[0].exact


def test_agent_repairs_leftover_script_and_missing_json_key_before_delivery(tmp_path):
    provider = Provider([
        [ToolCallComplete('w1', 'write', {'path': 'helper.py', 'content': 'print(1)\n'}),
         ToolCallComplete('w2', 'write', {'path': 'summary.json', 'content': '{"a": 1}\n'}),
         StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已生成 summary.json。'), StreamEnd()],
        [TextDelta('忘记清理临时脚本，现移除并补全。\n`summary.json` 已修复。'), StreamEnd()],
    ])
    conversation = Conversation()
    conversation.add_user('输出 summary.json，JSON 顶层键仅包含 a、b；禁止在工作区遗留任何 .py/.sh 脚本。')
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    events = collect(Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path),
                           permission_engine=engine, tool_loading='full'), conversation)

    assert len(provider.requests) == 3
    assert '已核对出未满足项' in provider.requests[2].reminder
    assert 'helper.py' in provider.requests[2].reminder and '缺少键 b' in provider.requests[2].reminder
    assert any(event.notice_kind == 'verification' for event in events)


def test_file_constraint_extracts_write_into_and_english_phrases_without_negation_false_positives():
    spec = (
        "把答案写进 `answer.md`，并将汇总保存到当前目录的 `summary.md`。"
        "Also write to `result.json` and save as `notes.txt`。"
        "不要写进 `skip.md`，也无需保存到 `ignore.json`。"
    )
    paths = [item.path for item in extract_constraints(spec) if item.kind == 'file']
    assert paths == ['answer.md', 'summary.md', 'result.json', 'notes.txt']




def test_extract_turn_constraints_replaces_old_file_on_redirect_and_keeps_additive():
    redirected = extract_turn_constraints(
        '把数字 42 保存到 old.txt 并核对',
        ['把输出文件改成 new.txt，继续完成原任务'],
    )
    assert [c.path for c in redirected if c.kind == 'file'] == ['new.txt']

    additive = extract_turn_constraints(
        '把数字 42 保存到 report.md',
        ['另外把摘要写入 summary.md'],
    )
    assert [c.path for c in additive if c.kind == 'file'] == ['report.md', 'summary.md']

    cancelled = extract_turn_constraints(
        '把数字 42 保存到 draft.txt',
        ['不要 draft.txt 了，写到 final.txt'],
    )
    assert [c.path for c in cancelled if c.kind == 'file'] == ['final.txt']


def test_require_constraint_skips_pure_punctuation_and_keeps_colon_prefixed_literals():
    # Context compaction regression: closing paren + colon after 必须保留 must never become a required literal.
    assert extract_constraints('请严格遵守以下约束（后续多轮都必须保留）：') == []
    assert extract_constraints('结果必须包含「）：」，且必须写明——：') == []

    # Colon-prefixed unquoted literals and literals containing colons must still be extracted cleanly.
    c1 = extract_constraints('结论必须包含：TOKEN_ALPHA_7391')
    assert [c.literal for c in c1 if c.kind == 'require'] == ['TOKEN_ALPHA_7391']

    c2 = extract_constraints('结果必须写明 2026-04:A（保持原口径）')
    assert [c.literal for c in c2 if c.kind == 'require'] == ['2026-04:A']

    c3 = extract_constraints('结果必须包含 `2026-04/A` 和 TOKEN_ALPHA_7391')
    assert [c.literal for c in c3 if c.kind == 'require'] == ['2026-04/A']


def test_char_limit_extraction_audit_and_slim_repair(tmp_path):
    # Total-reply char caps (symbols, bold markdown, English) are extracted; per-item caps are ignored.
    c_cn = extract_constraints('最终回复严格控制在 **200 字以内**，只给根因。')
    assert any(c.kind == 'limit' and c.scope == 'chars' and c.limit == 200 for c in c_cn)

    c_sym = extract_constraints('并用 **≤ 220 字** 给出结论和依据。')
    assert any(c.kind == 'limit' and c.scope == 'chars' and c.limit == 220 for c in c_sym)

    c_en = extract_constraints('Keep the summary under 180 chars with exact figures.')
    assert any(c.kind == 'limit' and c.scope == 'chars' and c.limit == 180 for c in c_en)

    c_per_item = extract_constraints('输出 3 条要点，每条不超过 25 字。')
    assert not any(c.scope == 'chars' for c in c_per_item)

    # Audit catches overflow and passes compliant concise text.
    long_text = '这是一段超长的解释。' * 30
    violations = audit(c_sym, long_text, project=tmp_path, artifacts=[])
    assert len(violations) == 1 and '超过上限 220字' in violations[0]
    assert audit(c_sym, '结论：svc_inventory 延迟占比 74.3%。', project=tmp_path, artifacts=[]) == []

    # Default slim mode performs bounded 1-shot repair on char-limit violation.
    provider = Provider([
        [TextDelta(long_text), StreamEnd()],
        [TextDelta('故障节点 node-04，偏移 317s，修复 NTP。'), StreamEnd()],
    ])
    conv = Conversation()
    conv.add_user('总字数 ≤ 120 字，只给故障节点与修复动作。')
    events = collect(Agent(provider, new_default_registry(tmp_path)), conv)
    assert events[-1].done and not any(event.err for event in events)
    assert len(provider.requests) == 2
    assert '超过上限 120字' in provider.requests[1].reminder
    assert len(conv.history[-1].content) <= 120
