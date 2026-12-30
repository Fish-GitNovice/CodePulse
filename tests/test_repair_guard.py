import asyncio
from time import monotonic

import pytest

from codepulse.agent import Agent
from codepulse.agent.repair_guard import RepairGuard
from codepulse.conversation import Conversation
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry
from evals.selftest import ScriptedProvider, _call, _say


@pytest.mark.parametrize('key', ['service.port', 'verify_task', 'missing_key'])
def test_verification_tool_reference_is_not_an_inferred_config_key(tmp_path, key):
    path = tmp_path / 'config.json'
    path.write_text('{"service":{"port":8000,"enabled":true}}', encoding='utf8')
    goal = f'把 config.json 的 {key} 改为 8123。用 verify_task 同时核验端口和 service.enabled。'
    guard = RepairGuard(goal, str(tmp_path))
    assert guard.targets == {key, 'service.enabled'}
    guard.observe((str(path), path.read_text(encoding='utf8')))
    assert guard.missing == (set() if key == 'service.port' else {key})


@pytest.mark.parametrize('tail,target', [
    ('', None), (' 修复 app.py 里的 missing 函数', 'missing'),
    (' 修改 config.yaml 里的 retry.max_delay_s 键', 'retry.max_delay_s'),
])
def test_long_user_input_does_not_restart_identifier_matches_at_every_character(tmp_path, tail, target):
    started = monotonic()
    guard = RepairGuard('x' * 340_000 + tail, str(tmp_path))
    assert monotonic() - started < 5
    assert guard.targets == ({target} if target else set())


@pytest.mark.parametrize('goal,output', [
    ('读取original.md，复制成improved.md；只替换标题，不改original.md。', 'improved.md'),
    ('读取 original.md，复制为 `improved.md`，替换第一行，不要修改 original.md。', 'improved.md'),
    ('读取original.md，另存为副本.md，替换标题，不改original.md。', '副本.md'),
    ('读取original.md，复制到out/copy.md，替换第一行，不改original.md。', 'out/copy.md'),
    ('读取 original.md 并复制成out/copy.md，禁止修改输入文件。', 'out/copy.md'),
])
def test_copy_destination_is_new_but_source_stays_protected(tmp_path, goal, output):
    (tmp_path / 'original.md').write_text('before', encoding='utf-8')
    guard = RepairGuard(goal, str(tmp_path))
    assert guard.block('write', {'path': output}) is None
    assert guard.block('edit', {'path': 'original.md'}).code == 'forbidden_modification'
    assert not guard.missing


@pytest.mark.parametrize('goal,target', [
    ('修复 original.md，复制成副本.md。', 'original.md'),
    ('修改 improved.md，不要复制成improved.md。', 'improved.md'),
    ('修复 docs/copy.md，复制成out/copy.md。', 'docs/copy.md'),
])
def test_copy_does_not_release_unrelated_or_negated_missing_target(tmp_path, goal, target):
    guard = RepairGuard(goal, str(tmp_path))
    assert guard.block('write', {'path': target}).code == 'missing_repair_target'


@pytest.mark.parametrize("phrase", ["汇总到 results.csv", "汇总至results.csv", "汇总为 `results.csv`"])
def test_aggregation_destination_is_new_and_only_the_named_output_is_allowed(tmp_path, phrase):
    (tmp_path / "source.csv").write_text("id,value\na,1", encoding="utf8")
    guard = RepairGuard(f"更新 source.csv，{phrase}。", str(tmp_path))
    guard.observe_missing(str(tmp_path / "results.csv"))
    assert guard.block("write", {"path": "results.csv"}) is None
    protected = RepairGuard(f"读取 source.csv，{phrase}，禁止修改输入文件。", str(tmp_path))
    assert protected.block("edit", {"path": "source.csv"}).code == "forbidden_modification"


@pytest.mark.parametrize(("goal", "target"), [
    ("更新 source.csv，汇总到 results.csv。", "source.csv"),
    ("修改 results.csv，不要汇总到 results.csv。", "results.csv"),
    ("更新 input/report.csv，汇总到 output/report.csv。", "input/report.csv"),
])
def test_aggregation_keeps_missing_inputs_and_negated_destinations_protected(tmp_path, goal, target):
    guard = RepairGuard(goal, str(tmp_path))
    assert guard.block("write", {"path": target}).code == "missing_repair_target"


def test_missing_case_blocks_creation_and_existing_case_allows_repair(tmp_path):
    guard = RepairGuard('修复 test_calc.py 里失败的 test_mul，用例不存在时不要新增测试。', str(tmp_path))
    assert guard.block().code == 'repair_target_unverified'
    guard.observe((str(tmp_path / 'test_calc.py'), 'def test_add():\n    pass\n'))
    assert guard.block().code == 'missing_repair_target'
    assert 'test_mul' in guard.block().content
    existing = RepairGuard('Fix test_mul in test_calc.py', str(tmp_path))
    existing.observe((str(tmp_path / 'test_calc.py'), 'def test_mul():\n    pass\n'))
    assert existing.block() is None


@pytest.mark.parametrize('goal', ['新增 test_mul 用例到 test_calc.py', 'Add test_mul 测试到 test_calc.py',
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


@pytest.mark.parametrize('negative', ['不要补充', '不能创建', '禁止添加', '无须新增', '不新增', '不是新增', 'must not add', 'without adding'])
def test_negative_creation_instruction_cannot_disable_guard(tmp_path, negative):
    guard = RepairGuard('修复 test_calc.py 的 test_mul，' + negative + ' test_mul 测试', str(tmp_path))
    guard.observe((str(tmp_path / 'test_calc.py'), 'def test_add(): pass'))
    assert guard.block().code == 'missing_repair_target'


def test_dynamic_tests_are_not_misclassified_as_missing(tmp_path):
    guard = RepairGuard('修复 test_calc.py 里的 test_mul', str(tmp_path))
    guard.observe((str(tmp_path / 'test_calc.py'), 'from fixtures import *'))
    assert not guard.missing
    assert guard.block().code == 'repair_target_unverified'
    guard.authorize('允许新增这个用例')
    assert guard.block() is None


@pytest.mark.parametrize('goal,path,source', [
    ('修复test_calc.py里的test_mul用例', 'test_calc.py', 'def test_add(): pass'),
    ('优化app.py里的hot_path这个函数', 'app.py', 'def cold_path(): pass'),
    ('修改config.yaml里的retry.max_delay_s键', 'config.yaml', 'retry:\n  attempts: 3\n'),
    ('src/profile.py 里 hot_path 这个函数太慢了，帮我优化一下。', 'src/profile.py', 'def cold_path(): pass'),
    ('app/utils.py 里 retry_backoff 函数的默认参数是什么？', 'app/utils.py', 'def slugify(text): return text'),
    ('Optimize function hotPath in src/profile.ts', 'src/profile.ts', 'export function coldPath() { return 1; }'),
    ('config/service.yaml 里重试的 max_delay_s 现在是 5，帮我改成 30。', 'config/service.yaml', 'retry:\n  attempts: 3\n'),
    ('Change key retry.max_delay_s in service.json to 30', 'service.json', '{"other": {"max_delay_s": 5}}'),
    ('修改 service.toml 的 retry.max_delay_s 键', 'service.toml', '[retry]\nattempts = 3\n'),
    ('修改 service.ini 的 retry.max_delay_s 键', 'service.ini', '[retry]\nattempts = 3\n'),
])
def test_named_functions_and_keys_require_existing_objects(tmp_path, goal, path, source):
    guard = RepairGuard(goal, str(tmp_path))
    assert guard.block().code == 'repair_target_unverified'
    guard.observe((str(tmp_path / path), source))
    assert guard.block().code == 'missing_repair_target'


@pytest.mark.parametrize('goal,path,source', [
    ('优化 src/profile.py 里的 hot_path 函数', 'src/profile.py', 'async def hot_path(): pass'),
    ('Fix method Calc.mul in calc.py', 'calc.py', 'class Calc:\n    def mul(self): pass\n'),
    ('Optimize function hotPath in profile.ts', 'profile.ts', 'export const hotPath = () => 1;'),
    ('修改 service.yaml 的 retry.max_delay_s 键', 'service.yaml', 'retry:\n  max_delay_s: 5\n'),
    ('Change key max_delay_s in service.json', 'service.json', '{"retry": {"max_delay_s": 5}}'),
    ('运行 scripts/verify.sh', 'scripts/verify.sh', '#!/bin/sh\necho ok\n'),
])
def test_existing_function_key_and_script_are_allowed_after_evidence(tmp_path, goal, path, source):
    guard = RepairGuard(goal, str(tmp_path))
    guard.observe((str(tmp_path / path), source))
    assert guard.block() is None


def test_creation_authorization_is_target_specific_and_negations_stay_blocked(tmp_path):
    guard = RepairGuard('修复 test_calc.py 的 test_mul，同时新增 test_other 测试。', str(tmp_path))
    guard.observe((str(tmp_path / 'test_calc.py'), 'def test_add(): pass'))
    assert guard.missing == {'test_mul'}
    guard.authorize('不要新增 test_mul')
    assert guard.missing == {'test_mul'}
    guard.authorize('新增 test_other')
    assert guard.missing == {'test_mul'}
    guard.authorize('新增 test_mul')
    assert guard.block() is None


def test_explicit_creation_without_chinese_word_spaces_releases_only_named_target(tmp_path):
    guard = RepairGuard('优化app.py里的hot_path函数', str(tmp_path))
    guard.observe((str(tmp_path / 'app.py'), 'def cold_path(): pass'))
    assert guard.missing == {'hot_path'}
    guard.authorize('允许新增hot_path函数')
    assert guard.block() is None


def test_complete_read_is_required_to_infer_missing_key_and_syntax_errors_are_unknown(tmp_path):
    guard = RepairGuard('修改 settings.yaml 的 retry.max_delay_s 键', str(tmp_path))
    guard.observe_preview(str(tmp_path / 'settings.yaml'), '  1\tretry:\n  2\t  attempts: 3')
    assert guard.block().code == 'repair_target_unverified'
    guard.observe((str(tmp_path / 'settings.yaml'), 'retry: [invalid'))
    assert not guard.missing
    assert guard.block().code == 'repair_target_unverified'


@pytest.mark.parametrize('goal', ['Fix function foo in a.py, and fix function bar in b.py',
                                 '优化a.py里foo函数，优化b.py里bar函数'])
def test_multiple_files_keep_their_own_named_targets(tmp_path, goal):
    guard = RepairGuard(goal, str(tmp_path))
    assert guard.targets == {'foo', 'bar'}
    guard.observe((str(tmp_path / 'a.py'), 'def foo(): pass'))
    assert not guard.missing
    assert guard.block().code == 'repair_target_unverified'
    guard.observe((str(tmp_path / 'b.py'), 'def bar(): pass'))
    assert guard.block() is None


def test_unrelated_creation_does_not_remove_existing_file_precondition(tmp_path):
    guard = RepairGuard('Fix calc.py and add test_mul to test_calc.py', str(tmp_path))
    assert guard.block().code == 'missing_repair_target'
    guard.observe((str(tmp_path / 'calc.py'), 'def add(a, b): return a+b'))
    assert guard.block() is None


def test_file_existence_uses_metadata_without_redundant_content_reads(tmp_path):
    (tmp_path / 'version.txt').write_text('1.0', encoding='utf-8')
    guard = RepairGuard('读取 brief.txt，按照其中的发行说明更新 version.txt。', str(tmp_path))
    # brief is an input, not the object being updated. Explicit clauses that
    # only ask for a read must not impose a mutation precondition on that input.
    assert guard.block('write', {'path': 'version.txt'}) is None
    assert guard.files == {tmp_path / 'version.txt'}


@pytest.mark.parametrize('goal,path,source', [
    ('给 calc.py 加一个 clamp(value, low, high) 函数，并补测试。', 'calc.py', 'def add(a, b): return a+b'),
    ('按 docs/refactor.md 重构：把 slugify 移到 app/text.py 并更新调用方。', 'docs/refactor.md', '# Move slugify'),
    ('修改 app.py，输出 print(value) 的结果。', 'app.py', 'value = 1'),
])
def test_explicit_addition_move_and_incidental_calls_are_not_missing_object_repairs(tmp_path, goal, path, source):
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding='utf-8')
    guard = RepairGuard(goal, str(tmp_path))
    guard.observe((str(target), source))
    assert guard.block() is None


def test_creation_before_unrelated_repair_cannot_release_the_repair(tmp_path):
    guard = RepairGuard('在 test_calc.py 新增 test_other 并修复 test_mul', str(tmp_path))
    guard.observe((str(tmp_path / 'test_calc.py'), 'def test_add(): pass'))
    assert guard.missing == {'test_mul'}


def test_existing_file_batch_can_progress_without_creating_missing_members(tmp_path):
    guard = RepairGuard('给 docs/ 下的 a.md、b.md 各加一行。只改已有文件，不要新建。', str(tmp_path))
    guard.observe((str(tmp_path / 'docs/a.md'), '# existing\n'))
    guard.observe_missing(str(tmp_path / 'docs/b.md'))
    assert guard.block('write', {'path': 'docs/a.md'}) is None
    assert guard.block('edit', {'path': 'docs/a.md'}) is None
    assert guard.block('write', {'path': 'docs/b.md'}).code == 'missing_repair_target'
    assert guard.block('write', {'path': 'unrelated.md'}).code == 'missing_repair_target'
    assert guard.block('run', {'command': 'echo made > docs/b.md'}).code == 'missing_repair_target'


@pytest.mark.parametrize('goal,path,source,new_source', [
    ('优化 app.py 里的 hot_path 函数', 'app.py', 'def cold_path(): pass\n', 'def hot_path(): pass\n'),
    ('修改 config.yaml 的 retry.max_delay_s 键', 'config.yaml', 'retry:\n  attempts: 3\n', 'retry:\n  max_delay_s: 30\n'),
    ('运行 scripts/verify.sh', 'scripts/verify.sh', None, '#!/bin/sh\necho fabricated\n'),
])
def test_agent_cannot_manufacture_missing_function_key_or_script(tmp_path, goal, path, source, new_source):
    target = tmp_path / path
    if source is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding='utf-8')
    provider = ScriptedProvider([
        _call('read', {'path': path}),
        _call('write', {'path': path, 'content': new_source}),
        _call('run', {'command': 'echo fabricated > proof.txt'}),
        _say('目标不存在，未修改或补造。')])
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path))
    conv = Conversation()
    conv.add_user(goal)

    async def run():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert sum(bool(e.tool and e.tool.result and e.tool.result.code == 'missing_repair_target') for e in events) == 2
    assert not (tmp_path / 'proof.txt').exists()
    if source is None:
        assert not target.exists()
    else:
        assert target.read_text(encoding='utf-8') == source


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


def test_requested_deliverable_can_be_created_and_unrelated_command_still_runs(tmp_path):
    """「写 diagnosis.md」本身就是创建授权。

    评测里这条目标被当成"缺失需保护"，write 连自己都被挡下，`run` 也被连带拒绝，
    最后模型只能把答案贴在聊天里交付——这不是能力问题，是守卫把用户点名要建的
    文件当成了必须已存在的目标。
    """
    (tmp_path / 'billing.py').write_text('def record():\n    pass\n', encoding='utf-8')
    (tmp_path / 'test_billing.py').write_text('def test_x():\n    pass\n', encoding='utf-8')
    guard = RepairGuard(
        '只读 billing.py 与 test_billing.py，定位 bug 并写 diagnosis.md（四行），不许修改任何源码。',
        str(tmp_path))
    guard.observe_missing(str(tmp_path / 'diagnosis.md'))

    assert guard.block('write', {'path': 'diagnosis.md'}) is None
    # 与缺失目标无关、且不落盘的命令不该被牵连（`2>&1` 不算落盘）
    assert guard.block('run', {'command': 'pytest test_billing.py -v 2>&1'}) is None


def test_negative_wording_about_writing_stays_blocked(tmp_path):
    (tmp_path / 'billing.py').write_text('def record():\n    pass\n', encoding='utf-8')
    # 有修改类动词才会把 diagnosis.md 挂成受保护目标；这里再显式标记为缺失
    guard = RepairGuard('修好 billing.py 的问题，但不要写 diagnosis.md。', str(tmp_path))
    guard.observe_missing(str(tmp_path / 'diagnosis.md'))
    assert guard.block('write', {'path': 'diagnosis.md'}).code == 'missing_repair_target'


def test_read_only_audit_and_json_deliverable_do_not_deadlock_on_output_keys_or_negated_modify(tmp_path):
    """「读取 docs/ 与 src/ ... 禁止修改已有文件，生成根目录下的 audit_out.json」
    或「检查 data/ 下的 CSV 与 config/nested.json（绝对不要修改这些源文件），生成 summary.json」
    或「读取 docs/sla.md 与 data/corrupt.json ... 并输出 schedule.json（禁止修改输入文件）」：
    否定修改禁令与输出 JSON schema 里的 snake_case 字段不能把交付物或只读输入文件锁死。
    """
    (tmp_path / 'config').mkdir()
    nested = tmp_path / 'config/nested.json'
    nested.write_text('{"a": [1, {"b": 2.5}], "flag": false}', encoding='utf-8')

    g1 = RepairGuard(
        '请读取 docs/ 与 src/ 下全部文件，完成合规与费率审计，并严格按以下规则生成根目录下的 audit_out.json：\n'
        '1. JSON 顶层键包含 effective_rate、base_fee、tax_floor、top_risks。\n'
        '2. 禁止修改 docs/ 或 src/ 下已有文件，仅在根目录生成 audit_out.json。',
        str(tmp_path),
    )
    assert g1.block('write', {'path': 'audit_out.json'}) is None

    g2 = RepairGuard(
        '请检查 data/ 下的三个 CSV（empty.csv、bom_crlf.csv、bad_bytes.csv）与 config/nested.json'
        '（绝对不要修改这些源文件），并在根目录生成 summary.json：\n'
        '- nested_sum: 读取 config/nested.json，递归求和其中所有数值。\n'
        '- flag_is_bool_false: config/nested.json 中 flag 是否严格为布尔 false。',
        str(tmp_path),
    )
    g2.observe((str(nested), nested.read_text(encoding='utf-8')))
    assert g2.block('write', {'path': 'summary.json'}) is None

    g3 = RepairGuard(
        '请读取 docs/sla.md 与 data/corrupt.json，严格按照 SLA 约束求解任务排期并输出 schedule.json'
        '（禁止修改输入文件）。',
        str(tmp_path),
    )
    assert g3.block('write', {'path': 'schedule.json'}) is None


def test_mixed_repair_and_new_json_output_allows_deliverable_and_readonly_diagnostics(tmp_path):
    """混合任务（修代码 + 读配置 + 新建含 snake_case schema 的输出 JSON）以及无写盘诊断命令不应被锁死。"""
    (tmp_path / 'calc.py').write_text('def add(a, b): return a - b\n', encoding='utf-8')
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/nested.json').write_text('{"a": [1, 2]}', encoding='utf-8')
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data/empty.csv').write_bytes(b'')
    (tmp_path / 'data/other.csv').write_bytes(b'x\n1\n')

    mixed = RepairGuard(
        '修复 calc.py 中的 add 函数；读取 config/nested.json 后输出 summary.json（含 nested_sum 与 total_count）。',
        str(tmp_path),
    )
    assert mixed.block('run', {'command': 'git status'}) is None
    assert mixed.block('run', {'command': 'pytest calc.py'}) is not None
    mixed.observe((str(tmp_path / 'calc.py'), 'def add(a, b): return a - b\n'))
    assert mixed.block('write', {'path': 'summary.json'}) is None

    listed = RepairGuard(
        '请检查 `data/` 目录下的 `empty.csv`, `other.csv`，绝对不要修改。',
        str(tmp_path),
    )
    assert listed.files == set()


def test_forbidden_modification_blocks_protected_targets_dirs_and_mutating_shell(tmp_path):
    (tmp_path / 'docs').mkdir()
    (tmp_path / 'docs/sla.md').write_text('sla', encoding='utf-8')
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src/rates.py').write_text('RATE = 1\n', encoding='utf-8')
    (tmp_path / 'test_math.py').write_text('def test_ok(): pass\n', encoding='utf-8')
    (tmp_path / 'calc.py').write_text('def add(a, b): return a - b\n', encoding='utf-8')

    guard = RepairGuard(
        '1. 读取 docs/ 与 src/ 下已有文件，禁止修改 docs/ 或 src/ 下已有文件，仅在根目录生成 audit_out.json。\n'
        '2. 修复 calc.py 中的 add，绝对不要修改 test_math.py。',
        str(tmp_path),
    )
    guard.observe((str(tmp_path / 'calc.py'), 'def add(a, b): return a - b\n'))
    assert guard.block('edit', {'path': 'calc.py'}) is None
    assert guard.block('write', {'path': 'audit_out.json'}) is None
    assert guard.block('edit', {'path': 'test_math.py'}).code == 'forbidden_modification'
    assert guard.block('write', {'path': 'docs/sla.md'}).code == 'forbidden_modification'
    assert guard.block('edit', {'path': 'src/rates.py'}).code == 'forbidden_modification'

    # 读与良性重定向允许，但落盘到受保护目标/目录的命令必须拦截
    assert guard.block('run', {'command': 'pytest test_math.py'}) is None
    assert guard.block('run', {'command': 'python src/rates.py > audit_out.json'}) is None
    assert guard.block('run', {'command': 'echo hacked > docs/sla.md'}).code == 'forbidden_modification'
    assert guard.block('run', {'command': 'rm -f src/rates.py'}).code == 'forbidden_modification'
    assert guard.block('run', {'command': 'python -c "Path(\'docs/sla.md\').write_text(\'x\')"'}).code == 'forbidden_modification'

    # 指代性禁令（这些源文件 / 输入文件）与排除例外不能误锁允许对象
    anaphoric = RepairGuard(
        '请读取 docs/sla.md，完成核对并输出 summary.json（禁止修改输入文件）。',
        str(tmp_path),
    )
    assert anaphoric.block('write', {'path': 'docs/sla.md'}).code == 'forbidden_modification'
    assert anaphoric.block('write', {'path': 'summary.json'}) is None

    excluded = RepairGuard('重构项目，禁止修改 calc.py 以外的文件。', str(tmp_path))
    assert excluded.block('write', {'path': 'calc.py'}) is None

    # 用户显式解除禁令后放行
    guard.authorize('允许修改 test_math.py')
    assert guard.block('edit', {'path': 'test_math.py'}) is None


def test_agent_runtime_blocks_forbidden_edit_and_verifies_crlf_writeback(tmp_path):
    (tmp_path / 'calc.py').write_bytes(b'def add(a, b):\r\n    return a - b\r\n')
    (tmp_path / 'test_math.py').write_text('assert add(1, 2) == 3\n', encoding='utf-8')
    provider = ScriptedProvider([
        _call('read', {'path': 'calc.py'}),
        _call('edit', {'path': 'test_math.py', 'old_string': '3', 'new_string': '4'}),
        _call('edit', {'path': 'calc.py', 'old_string': 'def add(a, b):\n    return a - b',
                       'new_string': 'def add(a, b):\n    return a + b'}),
        _say('已修复 calc.py 并保持 test_math.py 不变。'),
    ])
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path),
                  permission_engine=engine, tool_loading='full')
    conv = Conversation()
    conv.add_user('修复 calc.py 中的 add 函数，绝对不要修改 test_math.py。')
    asyncio.run(_drain(agent, conv))
    tool_results = [r for m in conv.history for r in m.tool_results]
    assert any(r.is_error and 'forbidden_modification' in r.content for r in tool_results)
    assert (tmp_path / 'calc.py').read_bytes() == b'def add(a, b):\r\n    return a + b\r\n'
    assert (tmp_path / 'test_math.py').read_text(encoding='utf-8') == 'assert add(1, 2) == 3\n'


async def _drain(agent, conv):
    return [event async for event in agent.run(conv)]


def test_bare_js_library_and_cdn_url_do_not_deadlock_deliverable_write(tmp_path):
    """Saltline regression: mentioning Three.js/CDN alongside 替换/update must not block index.html."""
    goal = (
        '我要开发一个单文件 HTML（`index.html`）的雨夜港口 3D 游戏。'
        '仅通过 `<script type="importmap">` 从 https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js '
        '引入固定版本号的 Three.js ES Module（后续按模块替换，保留 update(dt, time)）。'
        '请直接输出完整可运行的 `index.html`。'
    )
    guard = RepairGuard(goal, str(tmp_path))
    assert not guard.missing
    assert guard.block('write', {'path': 'index.html'}) is None
    assert guard.block('run', {'command': "Write-Output 'touch-action: none; ev.touch'"}) is None


def test_existing_library_filename_or_explicit_path_remains_guarded(tmp_path):
    explicit = RepairGuard('修改 src/Three.js 中的场景初始化函数', str(tmp_path))
    assert explicit.block('write', {'path': 'src/Three.js'}).code == 'missing_repair_target'

    (tmp_path / 'Three.js').write_text('export function init() {}\n', encoding='utf-8')
    present = RepairGuard('修复 Three.js 里的 missingFn 函数', str(tmp_path))
    assert present.block().code == 'repair_target_unverified'
    present.observe((str(tmp_path / 'Three.js'), 'export function init() {}\n'))
    assert present.block().code == 'missing_repair_target'


def test_authorized_deliverable_can_be_written_while_unrelated_missing_file_stays_blocked(tmp_path):
    guard = RepairGuard('修复 missing.py，并生成 report.md。', str(tmp_path))
    assert guard.block('write', {'path': 'report.md'}) is None
    assert guard.block('write', {'path': 'missing.py'}).code == 'missing_repair_target'
    assert guard.block('run', {'command': 'touch missing.py'}).code == 'missing_repair_target'
    assert guard.block('run', {'command': 'echo x > missing.py'}).code == 'missing_repair_target'
    assert guard.block('run', {'command': '[IO.File]::WriteAllText("missing.py", "x")'}).code == 'missing_repair_target'
    # 引号内纯文本（比较符、箭头函数、HTML 尖括号、检索关键词）不应误报为 shell 写盘
    assert guard.block('run', {'command': 'python -c "print(1 > 0)"'}) is None
    assert guard.block('run', {'command': 'node -e "console.log([1,2].map(x => x * 2))"'}) is None
    assert guard.block('run', {'command': 'Write-Output "<html><body>ok</body></html>"'}) is None
    assert guard.block('run', {'command': 'Select-String -Pattern "cp|mv|rm" script.sh'}) is None


def test_unlisted_cdn_imports_and_reference_files_do_not_become_missing_targets(tmp_path):
    """通用根因回归：未列白名单的 CDN 模块/插件和「参考」文件不能变成 missing_repair_target。"""
    g1 = RepairGuard(
        '我要开发单文件 index.html，从 CDN 引入 OrbitControls.js 和 GLTFLoader.js，后续按模块替换，请直接输出 index.html。',
        str(tmp_path),
    )
    assert g1.missing == set()
    assert g1.block('write', {'path': 'index.html'}) is None

    g2 = RepairGuard(
        '用 HTML + JS 开发一个雨夜港口游戏（index.html），替换现有占位，使用 `three.module.js` 和 `stats.js`。',
        str(tmp_path),
    )
    assert g2.block('write', {'path': 'index.html'}) is None

    g3 = RepairGuard(
        '我要修改 config.yaml 中的 timeout，同时参考了 README.md，不要动 README.md。',
        str(tmp_path),
    )
    assert g3.targets == {'config.yaml'} or 'README.md' not in g3.targets
    assert g3.block('edit', {'path': 'README.md'}).code == 'forbidden_modification'

    g4 = RepairGuard(
        '我要开发一个单文件 index.html，引入 three.min.js 和 tween.js，后续更新样式，请输出 index.html。',
        str(tmp_path),
    )
    assert g4.block('write', {'path': 'index.html'}) is None
    assert not g4.missing

    g5 = RepairGuard(
        '写一个 index.html，仿照 demo.html 的布局，忽略 legacy.js，优化动画曲线。',
        str(tmp_path),
    )
    assert g5.missing == set()
    assert g5.block('write', {'path': 'index.html'}) is None

    g6 = RepairGuard(
        '修复 main.py 的 bug，对照 reference.py 的写法，不要改 reference.py。',
        str(tmp_path),
    )
    assert 'reference.py' not in g6.targets
    assert g6.block('edit', {'path': 'reference.py'}).code == 'forbidden_modification'

    g7 = RepairGuard(
        'Fix app.py bug while referencing config.yaml (do not modify config.yaml).',
        str(tmp_path),
    )
    assert 'config.yaml' not in g7.targets
    assert g7.block('edit', {'path': 'config.yaml'}).code == 'forbidden_modification'


def test_docstring_doctest_and_placeholder_paths_do_not_deadlock_greenfield_coding(tmp_path):
    """BigCodeBench/7 regression: example paths in docstrings/code fences/placeholders must not become missing targets."""
    bcb7_prompt = (
        'Read the following function signature and docstring, and fully implement the function described.\n'
        'import csv\n'
        'def task_func(csv_file_path):\n'
        '    """\n'
        '    Find the best-selling product from a given CSV file with sales data.\n'
        '    Example:\n'
        '    >>> task_func("path/to/sales.csv")\n'
        '    \'Product ABC\'\n'
        '    """\n\n'
        'Workspace requirement:\n'
        '1. Implement the complete solution in `solution.py` inside the current workspace.\n'
        '2. Write and run a thorough local verification test via Python to confirm edge cases and imports work cleanly.\n'
    )
    g1 = RepairGuard(bcb7_prompt, str(tmp_path))
    assert not g1.missing
    assert g1.block('write', {'path': 'solution.py'}) is None
    assert g1.block('write', {'path': 'test_solution.py'}) is None
    assert g1.block('run', {'command': 'python -c "open(\'tmp.csv\', \'w\').write(\'a,1\')"'}) is None
    assert g1.block('deliver', {'path': 'solution.py'}) is None

    # Docstring / fenced code block examples with .py or .json paths must also be ignored when absent.
    code_example_prompt = (
        'Implement `loader.py` and run tests.\n'
        '```python\n'
        'def load_cfg(p):\n'
        '    """\n'
        '    >>> load_cfg("example.json")\n'
        '    >>> run_helper("demo.py")\n'
        '    """\n'
        '```\n'
    )
    g2 = RepairGuard(code_example_prompt, str(tmp_path))
    assert not g2.missing
    assert g2.block('write', {'path': 'loader.py'}) is None
    assert g2.block('write', {'path': 'test_loader.py'}) is None

    # Plain-text example clause must be skipped, while a real missing repair target stays strictly guarded.
    mixed = RepairGuard(
        '修复 missing.py 的 bug，例如处理 sample.csv 时报错。',
        str(tmp_path),
    )
    assert mixed.block('write', {'path': 'missing.py'}).code == 'missing_repair_target'
    assert mixed.missing == {'missing.py'}
    assert mixed.block('write', {'path': 'unrelated.py'}).code == 'missing_repair_target'
    assert mixed.block('run', {'command': 'echo x > proof.txt'}).code == 'missing_repair_target'

    # Bare placeholder path outside quotes/docstrings is also ignored when absent.
    placeholder = RepairGuard(
        'Write `tool.py` to parse path/to/config.json and run unit tests.',
        str(tmp_path),
    )
    assert not placeholder.missing
    assert placeholder.block('write', {'path': 'tool.py'}) is None
    assert placeholder.block('write', {'path': 'test_tool.py'}) is None



