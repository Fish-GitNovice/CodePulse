"""工具的真实磁盘、子进程、超时和参数边界验证。"""
import asyncio
import json
import subprocess
import sys

import pytest

from codepulse.tool import BaseTool, Registry, Result, new_default_registry
from codepulse.tool.search import matches


def run(registry, name, args, timeout=30):
    return asyncio.run(registry.execute(name, args, timeout))


def test_registry_definitions_and_enable_disable(tmp_path):
    registry = new_default_registry(tmp_path)
    assert [d['name'] for d in registry.definitions()] == ['read_file', 'read_image', 'write_file', 'edit_file', 'bash', 'glob', 'grep']
    definitions = registry.definitions()
    definitions[0]['input_schema']['properties'].clear()
    assert registry.definitions()[0]['input_schema']['properties']
    with pytest.raises(ValueError):
        registry.register(registry.get('read_file'))
    registry.disable('read_file')
    assert run(registry, 'read_file', {'path': 'a'}).code == 'unknown_tool'
    assert len(registry.definitions()) == 6
    registry.enable('read_file')
    assert len(registry.definitions()) == 7
    assert registry.get('write_file').requires_permission


def test_write_read_edit_and_crlf_preservation(tmp_path):
    registry = new_default_registry(tmp_path)
    assert not run(registry, 'write_file', {'path': 'nested/a.txt', 'content': 'hello\r\nworld\r\n'}).is_error
    result = run(registry, 'read_file', {'path': 'nested/a.txt'})
    assert '1\thello' in result.content and '2\tworld' in result.content
    assert not run(registry, 'edit_file', {'path': 'nested/a.txt', 'old_string': 'hello', 'new_string': '你好'}).is_error
    assert (tmp_path / 'nested/a.txt').read_bytes() == '你好\r\nworld\r\n'.encode('utf-8')
    assert not run(registry, 'write_file', {'path': 'nested/a.txt', 'content': ''}).is_error
    assert (tmp_path / 'nested/a.txt').read_bytes() == b''


@pytest.mark.parametrize('args', ['{', '[]', {'path': 1}, {}, {'path': ''}, {'path': 'a', 'extra': 'x'}])
def test_invalid_arguments(tmp_path, args):
    result = run(new_default_registry(tmp_path), 'read_file', args)
    assert result.is_error and result.code == 'invalid_arguments'


@pytest.mark.parametrize('old, count', [('missing', 0), ('same', 2)])
def test_edit_failure_does_not_change_file(tmp_path, old, count):
    path = tmp_path / 'a.txt'
    path.write_text('same same', encoding='utf-8')
    result = run(new_default_registry(tmp_path), 'edit_file', {'path': str(path), 'old_string': old, 'new_string': 'changed'})
    assert result.is_error and f'{count} 处' in result.content
    assert path.read_text(encoding='utf-8') == 'same same'


def test_read_limits_binary_missing_and_directory(tmp_path):
    registry = new_default_registry(tmp_path)
    (tmp_path / 'large.txt').write_text('line\n' * 3000, encoding='utf-8')
    assert '[truncated]' in run(registry, 'read_file', {'path': 'large.txt'}).content
    (tmp_path / 'binary').write_bytes(b'a\x00b')
    assert run(registry, 'read_file', {'path': 'binary'}).code == 'binary_file'
    assert run(registry, 'read_file', {'path': 'missing'}).is_error
    assert run(registry, 'read_file', {'path': '.'}).is_error


def test_search_root_nested_filter_and_empty(tmp_path):
    (tmp_path / 'a.py').write_text('needle\nother\n', encoding='utf-8')
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub/b.py').write_text('needle\n', encoding='utf-8')
    (tmp_path / 'a.txt').write_text('needle\n', encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = run(registry, 'glob', {'pattern': '**/*.py'})
    assert 'a.py' in result.content and 'b.py' in result.content and 'a.txt' not in result.content
    assert 'b.py' not in run(registry, 'glob', {'pattern': '*.py'}).content
    result = run(registry, 'grep', {'pattern': 'needle', 'glob': '**/*.py'})
    assert 'a.py:1:needle' in result.content and 'b.py:1:needle' in result.content
    assert 'a.txt' not in result.content
    assert '未找到' in run(registry, 'glob', {'pattern': '*.none'}).content
    assert not run(registry, 'grep', {'pattern': 'absent'}).is_error
    assert run(registry, 'grep', {'pattern': '['}).code == 'invalid_regex'
    assert run(registry, 'glob', {'pattern': '*', 'path': 'missing'}).is_error


def test_path_glob_segments():
    assert matches('a.py', '**/*.py')
    assert matches('src/sub/a.py', 'src/**/*.py')
    assert not matches('src/sub/a.py', 'src/*.py')


def test_result_count_limit(tmp_path):
    for i in range(110):
        (tmp_path / f'{i:03d}.txt').write_text('needle', encoding='utf-8')
    registry = new_default_registry(tmp_path)
    for name, args in [('glob', {'pattern': '**/*.txt'}), ('grep', {'pattern': 'needle'})]:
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
    result = run(registry, 'bash', {'command': python_command('import os,sys; print(os.getcwd()); print("error",file=sys.stderr); sys.exit(3)')})
    payload = json.loads(result.content)
    assert result.is_error and payload['exit_code'] == 3
    assert str(tmp_path) in payload['stdout'] and 'error' in payload['stderr']
    result = run(registry, 'bash', {'command': python_command('print("a"*50000)')})
    assert not result.is_error and 'truncated' in result.content
    assert len(result.content) < 31000


def test_command_timeout_kills_child(tmp_path):
    registry = new_default_registry(tmp_path)
    code = 'import time,pathlib; time.sleep(2); pathlib.Path("late.txt").write_text("bad")'
    async def exercise():
        result = await registry.execute('bash', {'command': python_command(code)}, timeout=0.4)
        assert result.code == 'timeout'
        await asyncio.sleep(2.2)
        assert not (tmp_path / 'late.txt').exists()
    asyncio.run(exercise())


def test_regex_pathological_input_is_terminated(tmp_path):
    (tmp_path / 'a.txt').write_text('a' * 1000 + '!', encoding='utf-8')
    result = run(new_default_registry(tmp_path), 'grep', {'pattern': '(a+)+$'}, timeout=0.5)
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
