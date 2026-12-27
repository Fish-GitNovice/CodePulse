"""工具的真实磁盘、子进程、超时和参数边界验证。"""
import asyncio
import json
import re
import subprocess
import sys

import pytest

from codepulse.llm.tools import preview_tool_arguments
from codepulse.tool import BaseTool, Registry, Result, new_default_registry
from codepulse.tool.search import matches
from codepulse.git_specs import GIT_TOOL_NAMES


def run(registry, name, args, timeout=30):
    return asyncio.run(registry.execute(name, args, timeout))


def test_registry_definitions_and_enable_disable(tmp_path):
    registry = new_default_registry(tmp_path)
    assert [d['name'] for d in registry.definitions()] == ['read', 'read_image', 'review_ui', 'read_document_image', 'validate_file', 'write', 'edit', 'apply_patch', 'deliver', 'start_preview', 'verify_task', 'task_executions', 'continue_task', 'generate_image', 'generate_video', 'run', 'read_process', 'kill_process', 'terminal_screenshot', *GIT_TOOL_NAMES, 'find', 'search', 'ask_user', 'update_plan', 'web_search', 'web_fetch', 'get_weather', 'browser', 'browser_snapshot', 'schedule', 'schedule_list']
    definitions = registry.definitions()
    definitions[0]['input_schema']['properties'].clear()
    assert registry.definitions()[0]['input_schema']['properties']
    with pytest.raises(ValueError):
        registry.register(registry.get('read'))
    registry.disable('read')
    assert run(registry, 'read', {'path': 'a'}).code == 'unknown_tool'
    assert len(registry.definitions()) == len(definitions) - 1
    registry.enable('read')
    assert len(registry.definitions()) == len(definitions)
    assert registry.get('write').requires_permission


@pytest.mark.parametrize('read_only', [False, True])
def test_filtered_definitions_skip_unselected_schemas_and_keep_system_tools(tmp_path, read_only):
    class Selected(BaseTool):
        name = 'selected'
        read_only = True
        parameters = {'type': 'object', 'properties': {'value': {'type': 'string'}}}

    class System(Selected):
        name = 'system'
        is_system = True

    class Hidden(BaseTool):
        name = 'hidden'

        @property
        def parameters(self):
            raise AssertionError('unselected schema must not be accessed')

    class Disabled(Hidden):
        name = 'disabled'

    registry = Registry(tmp_path)
    for cls in (Selected, System, Hidden, Disabled):
        registry.register(cls(tmp_path))
    registry.disable('disabled')
    assert registry.names() == ['selected', 'system', 'hidden']
    definitions = registry.definitions_filtered(['selected', 'disabled'], read_only_only=read_only)
    assert [item['name'] for item in definitions] == ['selected', 'system']
    definitions[0]['input_schema']['properties'].clear()
    assert registry.get('selected').parameters['properties']
    assert [item['name'] for item in registry.definitions_filtered([])] == ['system']


def test_filtered_definitions_apply_plan_mode_to_system_tools(tmp_path):
    class MutatingSystem(BaseTool):
        name = 'system_write'
        is_system = True
        read_only = False

    registry = Registry(tmp_path)
    registry.register(MutatingSystem(tmp_path))
    assert len(registry.definitions_filtered([])) == 1
    assert registry.definitions_filtered([], read_only_only=True) == []


def test_deliver_registers_real_files_inside_and_outside_the_project(tmp_path):
    registry = new_default_registry(tmp_path)
    homework = tmp_path / '作业.txt'
    homework.write_text('实际作业内容', encoding='utf-8')
    result = run(registry, 'deliver', {'path': '作业.txt'})
    assert not result.is_error and json.loads(result.content)['path'] == str(homework)
    assert result.verification['status'] == 'passed'
    # 成品常在项目外（如桌面）：登记不受沙箱限制，也不需要授权。
    desktop = tmp_path.parent / (tmp_path.name + '-desktop') / '报告.pdf'
    desktop.parent.mkdir()
    desktop.write_bytes(b'%PDF')
    assert not run(registry, 'deliver', {'path': str(desktop)}).is_error
    missing = run(registry, 'deliver', {'path': 'no-such-file.md'})
    assert missing.is_error and missing.code == 'file_not_found'
    directory = run(registry, 'deliver', {'path': str(desktop.parent)})
    assert directory.is_error and directory.code == 'not_a_file'


def test_write_read_edit_and_crlf_preservation(tmp_path):
    registry = new_default_registry(tmp_path)
    assert not run(registry, 'write', {'path': 'nested/a.txt', 'content': 'hello\r\nworld\r\n'}).is_error
    result = run(registry, 'read', {'path': 'nested/a.txt'})
    assert '1\thello' in result.content and '2\tworld' in result.content
    assert not run(registry, 'edit', {'path': 'nested/a.txt', 'old_string': 'hello', 'new_string': '你好'}).is_error
    assert (tmp_path / 'nested/a.txt').read_bytes() == '你好\r\nworld\r\n'.encode('utf-8')
    assert not run(registry, 'write', {'path': 'nested/a.txt', 'content': ''}).is_error
    assert (tmp_path / 'nested/a.txt').read_bytes() == b''


@pytest.mark.parametrize('args', ['{', '[]', {'path': 1}, {}, {'path': ''}, {'path': 'a', 'extra': 'x'}])
def test_invalid_arguments(tmp_path, args):
    result = run(new_default_registry(tmp_path), 'read', args)
    assert result.is_error and result.code == 'invalid_arguments'


@pytest.mark.parametrize('old, count', [('missing', 0), ('same', 2)])
def test_edit_failure_does_not_change_file(tmp_path, old, count):
    path = tmp_path / 'a.txt'
    path.write_text('same same', encoding='utf-8')
    result = run(new_default_registry(tmp_path), 'edit', {'path': str(path), 'old_string': old, 'new_string': 'changed'})
    assert result.is_error and f'{count} 处' in result.content
    assert path.read_text(encoding='utf-8') == 'same same'


def test_read_limits_binary_missing_and_directory(tmp_path):
    registry = new_default_registry(tmp_path)
    (tmp_path / 'large.txt').write_text('line\n' * 3000, encoding='utf-8')
    assert '[truncated]' in run(registry, 'read', {'path': 'large.txt'}).content
    (tmp_path / 'binary').write_bytes(b'a\x00b')
    assert run(registry, 'read', {'path': 'binary'}).code == 'binary_file'
    assert run(registry, 'read', {'path': 'missing'}).is_error
    assert run(registry, 'read', {'path': '.'}).is_error


@pytest.mark.parametrize('suffix', [b'', b'x' * 100])
@pytest.mark.parametrize('corrupt', [b'\xff', b'\xe4\xb8', b'\xed\xa0\x80'])
def test_read_rejects_invalid_utf8_even_when_byte_truncated(tmp_path, monkeypatch, suffix, corrupt):
    from codepulse.tool import files
    monkeypatch.setattr(files, 'MAX_READ_BYTES', 64)
    (tmp_path / 'bad.csv').write_bytes(b'id,value\n1,' + corrupt + b'\n' + suffix)
    result = run(new_default_registry(tmp_path), 'read', {'path': 'bad.csv'})
    assert result.is_error and result.code == 'decode_error'
    assert 'UTF-8' in result.content and result.file_snapshot is None


@pytest.mark.parametrize('char', ['é', '中', '😀'])
@pytest.mark.parametrize('bom', [b'', b'\xef\xbb\xbf'])
def test_read_buffers_only_incomplete_utf8_at_byte_boundary(tmp_path, monkeypatch, char, bom):
    from codepulse.tool import files
    monkeypatch.setattr(files, 'MAX_READ_BYTES', 64)
    encoded = char.encode('utf-8')
    prefix = bom + b'header\n'
    padding = b'a' * (64 - len(prefix) - 1)
    (tmp_path / 'valid.txt').write_bytes(prefix + padding + encoded + b'\nlast\n')
    registry = new_default_registry(tmp_path)
    first = run(registry, 'read', {'path': 'valid.txt'})
    assert not first.is_error and 'offset=2' in first.content
    assert '\ufffd' not in first.content and first.file_snapshot is None
    following = run(registry, 'read', {'path': 'valid.txt', 'offset': 2})
    assert not following.is_error and char in following.content
    last = run(registry, 'read', {'path': 'valid.txt', 'offset': 3})
    assert not last.is_error and 'last' in last.content


def test_read_rejects_incomplete_utf8_at_real_eof(tmp_path):
    (tmp_path / 'bad.txt').write_bytes(b'header\nvalue\xe4\xb8')
    result = run(new_default_registry(tmp_path), 'read', {'path': 'bad.txt'})
    assert result.is_error and result.code == 'decode_error'


def test_read_defaults_to_one_full_page_but_allows_explicit_larger_ranges(tmp_path):
    """默认一页 800 行：多数文件一次读完，不必为同一文件连发三次读取。"""
    path = tmp_path / 'source.py'
    path.write_text(''.join(f'line_{i}\n' for i in range(1, 2101)), encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = run(registry, 'read', {'path': path.name})
    assert '   800\tline_800' in result.content and '\tline_801\n' not in result.content
    assert 'offset=801，limit=800' in result.content
    assert result.file_snapshot is None
    result = run(registry, 'read', {'path': path.name, 'offset': 601, 'limit': 1500})
    assert '   601\tline_601' in result.content and '  2100\tline_2100' in result.content
    assert '[truncated]' not in result.content


def test_read_output_budget_paginates_without_losing_or_repeating_lines(tmp_path):
    from codepulse.tool.files import MAX_READ_OUTPUT_CHARS
    source = [f'row_{i}: ' + '中文😀' * 180 for i in range(80)]
    (tmp_path / 'source.txt').write_text('\n'.join(source), encoding='utf-8')
    registry = new_default_registry(tmp_path)
    offset, captured = 1, []
    while True:
        result = run(registry, 'read', {'path': 'source.txt', 'offset': offset, 'limit': 2000})
        assert not result.is_error and len(result.content) <= MAX_READ_OUTPUT_CHARS
        lines = [line for line in result.content.splitlines() if not line.startswith('[truncated]')]
        captured.extend(line.split('\t', 1)[1] for line in lines)
        match = re.search(r'下一页：offset=(\d+)', result.content)
        if match is None:
            break
        next_offset = int(match[1])
        assert next_offset == offset + len(lines)
        offset = next_offset
    assert captured == source


def test_read_oversized_line_has_a_bounded_result_and_advancing_next_page(tmp_path):
    from codepulse.tool.files import MAX_READ_OUTPUT_CHARS
    (tmp_path / 'packed.js').write_text('first\n' + '😀' * 80000 + '\nlast\n', encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = run(registry, 'read', {'path': 'packed.js'})
    assert not result.is_error and len(result.content) <= MAX_READ_OUTPUT_CHARS
    assert '长行已截断' in result.content and 'offset=3' in result.content
    assert result.file_snapshot is None
    following = run(registry, 'read', {'path': 'packed.js', 'offset': 3})
    assert following.content == '     3\tlast'


def test_clipped_single_line_never_becomes_a_full_file_recovery_snapshot(tmp_path):
    (tmp_path / 'packed.txt').write_text('x' * 12000, encoding='utf-8')
    result = run(new_default_registry(tmp_path), 'read', {'path': 'packed.txt'})
    assert not result.is_error and '[truncated]' in result.content
    assert '长行已截断' in result.content and '下一页' not in result.content
    assert result.file_snapshot is None


def test_search_root_nested_filter_and_empty(tmp_path):
    (tmp_path / 'a.py').write_text('needle\nother\n', encoding='utf-8')
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub/b.py').write_text('needle\n', encoding='utf-8')
    (tmp_path / 'a.txt').write_text('needle\n', encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = run(registry, 'find', {'pattern': '**/*.py'})
    assert 'a.py' in result.content and 'b.py' in result.content and 'a.txt' not in result.content
    assert 'b.py' not in run(registry, 'find', {'pattern': '*.py'}).content
    result = run(registry, 'search', {'pattern': 'needle', 'glob': '**/*.py'})
    assert 'a.py:1:needle' in result.content and 'b.py:1:needle' in result.content
    assert 'a.txt' not in result.content
    assert '未找到' in run(registry, 'find', {'pattern': '*.none'}).content
    assert not run(registry, 'search', {'pattern': 'absent'}).is_error
    assert run(registry, 'search', {'pattern': '['}).code == 'invalid_regex'
    missing = run(registry, 'find', {'pattern': '*', 'path': 'missing'})
    assert missing.is_error and missing.code == 'file_not_found'
    assert '不存在' in missing.content and '继续' in missing.content


def test_tool_argument_preview_tolerates_incomplete_json():
    assert preview_tool_arguments('') == {}
    assert preview_tool_arguments('{"path": "C:\\\\Users\\\\ad') == {'path': 'C:\\Users\\ad'}
    assert preview_tool_arguments('{"path": "C:\\\\Users\\\\admin\\\\a.txt"}') == {'path': 'C:\\Users\\admin\\a.txt'}
    assert preview_tool_arguments('{"query": "玉林 明日天气"') == {'query': '玉林 明日天气'}
    assert preview_tool_arguments('{"command": "pytest -q"') == {'command': 'pytest -q'}
    # 不在摘要字段里的长参数不进入每次界面更新。
    assert preview_tool_arguments('{"content": "' + 'x' * 10000 + '", "path": "late.txt"') == {}


def test_path_glob_segments():
    assert matches('a.py', '**/*.py')
    assert matches('src/sub/a.py', 'src/**/*.py')
    assert not matches('src/sub/a.py', 'src/*.py')


def test_result_count_limit(tmp_path):
    for i in range(110):
        (tmp_path / f'{i:03d}.txt').write_text('needle', encoding='utf-8')
    registry = new_default_registry(tmp_path)
    for name, args in [('find', {'pattern': '**/*.txt'}), ('search', {'pattern': 'needle'})]:
        result = run(registry, name, args)
        assert 'truncated' in result.content
        assert len([line for line in result.content.splitlines() if not line.startswith('[truncated')]) == 100


def python_command(code):
    # Shell argument quoting, using actual OS conventions.
    import os
    import shlex
    return subprocess.list2cmdline([sys.executable, '-c', code]) if os.name == 'nt' else shlex.join([sys.executable, '-c', code])


def test_command_stdout_stderr_exit_cwd_and_output_limit(tmp_path):
    registry = new_default_registry(tmp_path)
    result = run(registry, 'run', {'command': python_command('import os,sys; print(os.getcwd()); print("error",file=sys.stderr); sys.exit(3)')})
    payload = json.loads(result.content)
    assert result.is_error and payload['exit_code'] == 3
    assert str(tmp_path) in payload['stdout'] and 'error' in payload['stderr']
    result = run(registry, 'run', {'command': python_command('print("a"*50000)')})
    assert not result.is_error and 'truncated' in result.content
    assert len(result.content) < 31000


def test_command_timeout_kills_child(tmp_path):
    registry = new_default_registry(tmp_path)
    code = 'import time,pathlib; time.sleep(2); pathlib.Path("late.txt").write_text("bad")'
    async def exercise():
        result = await registry.execute('run', {'command': python_command(code)}, timeout=0.4)
        assert result.code == 'timeout'
        await asyncio.sleep(2.2)
        assert not (tmp_path / 'late.txt').exists()
    asyncio.run(exercise())


def test_regex_pathological_input_is_terminated(tmp_path):
    (tmp_path / 'a.txt').write_text('a' * 1000 + '!', encoding='utf-8')
    result = run(new_default_registry(tmp_path), 'search', {'pattern': '(a+)+$'}, timeout=0.5)
    assert result.code == 'timeout'


def test_registry_exception_and_timeout(tmp_path):
    class Slow(BaseTool):
        name = 'slow'
        async def _execute(self, args):
            await asyncio.sleep(10)
            return Result('late')
    registry = Registry()
    registry.register(Slow(tmp_path))
    assert run(registry, 'slow', {}, timeout=0.01).code == 'timeout'


def test_bash_timeout_budget_is_configurable(tmp_path, monkeypatch):
    from codepulse.tool import DEFAULT_BASH_TIMEOUT, MAX_BASH_TIMEOUT
    monkeypatch.delenv('CODEPULSE_BASH_TIMEOUT', raising=False)
    assert new_default_registry(tmp_path).get('run').default_timeout == DEFAULT_BASH_TIMEOUT
    assert new_default_registry(tmp_path, bash_timeout=5).get('run').default_timeout == 5.0
    monkeypatch.setenv('CODEPULSE_BASH_TIMEOUT', '7.5')
    assert new_default_registry(tmp_path).get('run').default_timeout == 7.5
    # 环境变量写坏不能拖垮启动，退回内置默认值
    monkeypatch.setenv('CODEPULSE_BASH_TIMEOUT', 'nonsense')
    assert new_default_registry(tmp_path).get('run').default_timeout == DEFAULT_BASH_TIMEOUT
    # 超上限收敛；外层护栏始终高于内层上限，保证内层先触发
    run = new_default_registry(tmp_path, bash_timeout=99_999).get('run')
    assert run.default_timeout == MAX_BASH_TIMEOUT
    assert run.timeout > MAX_BASH_TIMEOUT


def test_bash_timeout_argument_parsing(tmp_path):
    registry = new_default_registry(tmp_path)
    assert registry.get('run')._limit(None) == registry.get('run').default_timeout
    assert registry.get('run')._limit('') == registry.get('run').default_timeout
    assert registry.get('run')._limit('15') == 15.0
    assert registry.get('run')._limit('999999') == registry.get('run').max_timeout
    for bad in ('abc', '0', '-3'):
        assert run(registry, 'run', {'command': 'echo hi', 'timeout': bad}).code == 'invalid_arguments'
    # 模型把数值写成 JSON number 也要能用，不能白扔一轮往返
    # Verify a numeric argument without also imposing a short OS startup budget.
    result = run(registry, 'run', {'command': python_command('print("ok")'), 'timeout': 20})
    assert not result.is_error and 'ok' in json.loads(result.content)['stdout']


def test_bash_inner_timeout_kills_process_tree(tmp_path):
    registry = new_default_registry(tmp_path, bash_timeout=1.5)
    code = 'import time,pathlib; time.sleep(4); pathlib.Path("late.txt").write_text("bad")'

    async def exercise():
        result = await registry.execute('run', {'command': python_command(code)}, timeout=30)
        assert result.code == 'timeout'
        payload = json.loads(result.content.splitlines()[0])
        assert payload['timed_out'] is True and payload['timeout_seconds'] == 1.5
        # 内层超时同样必须回收进程树，而不是只停止等待
        await asyncio.sleep(3.5)
        assert not (tmp_path / 'late.txt').exists(), 'child survived the inner timeout'

    asyncio.run(exercise())


def test_edit_preserves_bom_and_crlf_on_multiline_lf_edits(tmp_path):
    target = tmp_path / 'win_bom.py'
    target.write_bytes(b'\xef\xbb\xbfa = 1\r\nb = 2\r\nc = 3\r\n')
    registry = new_default_registry(tmp_path)
    shown = run(registry, 'read', {'path': 'win_bom.py'})
    assert not shown.is_error and '1\ta = 1' in shown.content
    edited = run(registry, 'edit', {
        'path': 'win_bom.py',
        'old_string': 'a = 1\nb = 2',
        'new_string': 'a = 10\nb = 20',
    })
    assert not edited.is_error
    assert target.read_bytes() == b'\xef\xbb\xbfa = 10\r\nb = 20\r\nc = 3\r\n'


def test_file_tools_return_structured_errors_on_directory_missing_and_bad_utf8(tmp_path):
    registry = new_default_registry(tmp_path)
    (tmp_path / 'subdir').mkdir()
    (tmp_path / 'bad.txt').write_bytes(b'ok\n\xff\n')

    for tool, extra in (
        ('read', {}),
        ('write', {'content': 'x'}),
        ('edit', {'old_string': 'a', 'new_string': 'b'}),
    ):
        res = run(registry, tool, {'path': 'subdir', **extra})
        assert res.is_error and res.code == 'is_a_directory', (tool, res)

    missing_edit = run(registry, 'edit', {'path': 'missing.py', 'old_string': 'a', 'new_string': 'b'})
    assert missing_edit.is_error and missing_edit.code == 'file_not_found'

    bad_edit = run(registry, 'edit', {'path': 'bad.txt', 'old_string': 'ok', 'new_string': 'good'})
    assert bad_edit.is_error and bad_edit.code == 'decode_error'
    assert (tmp_path / 'bad.txt').read_bytes() == b'ok\n\xff\n'


def test_verify_task_rejects_nonstandard_json_constants(tmp_path):
    (tmp_path / 'nan.json').write_text('{"score": NaN}', encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = run(registry, 'verify_task', {'checks': [
        {'kind': 'json_value', 'path': 'nan.json', 'key': 'score', 'expected': None},
    ]})
    payload = json.loads(result.content)
    assert payload['status'] == 'failed'
    assert not payload['checks'][0]['passed']
    assert '非标准数值常量' in payload['checks'][0]['error']


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows cmd newline guard')
def test_windows_cmd_rejects_multiline_command_while_powershell_runs(tmp_path):
    registry = new_default_registry(tmp_path)
    blocked = run(registry, 'run', {'command': 'echo line1\necho line2'})
    assert blocked.is_error and blocked.code == 'multiline_cmd_unsupported'

    ok = run(registry, 'run', {'command': 'Write-Output "line1"\nWrite-Output "line2"', 'shell': 'powershell'})
    assert not ok.is_error
    stdout = json.loads(ok.content)['stdout']
    assert 'line1' in stdout and 'line2' in stdout


def test_load_skill_strips_zero_width_chars_and_lists_available_skills(tmp_path):
    from codepulse.skills import ActiveSkills, Catalog, Skill, SkillMeta
    from codepulse.tool.load_skill import LoadSkillTool

    skill_dir = tmp_path / 'demo-skill'
    skill_dir.mkdir()
    (skill_dir / 'SKILL.md').write_text('---\nname: demo-skill\ndescription: demo\n---\nbody\n', encoding='utf-8')
    skill = Skill(
        meta=SkillMeta(name='demo-skill', description='demo'),
        prompt_body='body',
        source='user',
        source_dir=skill_dir,
    )
    catalog = Catalog()
    catalog.register(skill)
    registry = new_default_registry(tmp_path)
    tool = LoadSkillTool(catalog, ActiveSkills(), registry)
    assert tool.registry is registry

    ok = asyncio.run(tool.execute({'name': 'de\u200bmo-skill'}))
    assert not ok.is_error

    missing = asyncio.run(tool.execute({'name': 'nonexistent'}))
    assert missing.is_error and missing.code == 'unknown_skill'
    assert 'demo-skill' in missing.content

    # LoadSkillTool must not keep its owning session registry alive.
    import gc
    del registry
    gc.collect()
    assert tool.registry is None
    closed = asyncio.run(tool.execute({'name': 'demo-skill'}))
    assert closed.is_error and closed.code == 'registry_closed'


def test_base_tool_validates_number_and_union_schema_types(tmp_path):
    from codepulse.tool.base import BaseTool, Result

    class MixedTool(BaseTool):
        name = 'mixed_schema'
        description = 'test number and union schema types'
        parameters = {
            'type': 'object',
            'properties': {
                'ratio': {'type': 'number', 'minimum': 0.0, 'maximum': 1.0},
                'target': {'type': ['string', 'integer']},
            },
            'required': ['ratio', 'target'],
        }

        async def _execute(self, args):
            return Result(content=f"{args['ratio']}:{args['target']}")

    tool = MixedTool(tmp_path)
    ok_float = asyncio.run(tool.execute({'ratio': 0.5, 'target': 42}))
    assert not ok_float.is_error and ok_float.content == '0.5:42'
    ok_int_as_number = asyncio.run(tool.execute({'ratio': 1, 'target': 'abc'}))
    assert not ok_int_as_number.is_error and ok_int_as_number.content == '1:abc'

    bad_bool = asyncio.run(tool.execute({'ratio': True, 'target': 'abc'}))
    assert bad_bool.is_error and bad_bool.code == 'invalid_arguments'
    bad_range = asyncio.run(tool.execute({'ratio': 1.5, 'target': 'abc'}))
    assert bad_range.is_error and bad_range.code == 'invalid_arguments'
    bad_union = asyncio.run(tool.execute({'ratio': 0.5, 'target': ['bad']}))
    assert bad_union.is_error and bad_union.code == 'invalid_arguments'
