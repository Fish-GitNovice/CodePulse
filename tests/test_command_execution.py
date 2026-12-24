"""Real shell execution, including Windows quoting and native exit codes."""
import asyncio
import json
import os
import shutil
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from codepulse.tool import new_default_registry
from codepulse.tool.bash import Bash
from codepulse.compact.const import SINGLE_RESULT_CHARS


def execute(tmp_path, arguments):
    return asyncio.run(new_default_registry(tmp_path).execute('run', arguments))


@pytest.mark.parametrize("case", ["complete", "clipped", "unwritable"])
def test_large_command_masked_archive_and_truthful_completeness(tmp_path, monkeypatch, case):
    from codepulse.agent.context import active_agent
    from codepulse.compact import new_session_runtime
    from codepulse.conversation import Conversation
    from codepulse.tool import base, bash

    runtime = new_session_runtime(tmp_path)
    actor = SimpleNamespace(context_manager=SimpleNamespace(runtime=runtime), cwd=tmp_path, is_subagent=False)
    script = tmp_path / "long output.py"
    script.write_text(
        'import sys\n'
        'print("token=demo_private_value_123456789")\n'
        'print("证" * 60000 + "tail-stdout")\n'
        'print("e" * 45000 + "tail-stderr", file=sys.stderr)\n'
        'sys.exit(7)\n', encoding="utf-8")
    if case == "clipped":
        monkeypatch.setattr(bash, "ARCHIVE_STREAM_BYTES", 130001)
    if case == "unwritable":
        def denied(*args, **kwargs):
            raise PermissionError("read-only")
        monkeypatch.setattr(base, "atomic_write", denied)
    argv = [sys.executable, str(script)]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    with active_agent(actor, Conversation()):
        result = execute(tmp_path, {"command": command, "shell": "cmd" if os.name == "nt" else "bash"})
    assert result.is_error and result.code == "nonzero_exit"
    assert result.truncated and "demo_private_value" not in result.content
    data = json.loads(result.content)
    assert data["exit_code"] == 7 and data["output_truncated"]
    assert ("tail-stdout" in data["stdout"]) == (case != "clipped")
    assert "中间已省略" in data["stdout"] and "证" * 40000 not in data["stdout"]
    assert data["archive_complete"] == (case == "complete")
    if case == "unwritable":
        assert not result.archive_path and "archive_path" not in data and "partial_archive_path" not in data
        return
    if case == "clipped":
        assert not result.archive_path and "archive_path" not in data
        path = Path(data["partial_archive_path"])
    else:
        assert result.archive_path == data["archive_path"]
        path = Path(result.archive_path)
    assert path.parent == runtime.tool_results_dir
    archived = json.loads(path.read_bytes())
    assert "demo_private_value" not in archived["stdout"] and "证" * 40000 in archived["stdout"]
    assert "tail-stderr" in archived["stderr"] and archived["exit_code"] == 7
    assert archived["output_complete"] == ("tail-stdout" in archived["stdout"]) == (case == "complete")


@pytest.mark.parametrize('character', ['证', '😀'])
@pytest.mark.parametrize('size', [30_000, 31_000])
def test_output_budget_counts_characters_in_both_native_streams(tmp_path, character, size):
    script = tmp_path / 'emit output.py'
    script.write_text('import sys\n'
                      f'data = (chr({ord(character)}) * {size}).encode("utf-8")\n'
                      'sys.stdout.buffer.write(data)\nsys.stderr.buffer.write(data)\n', encoding='utf-8')
    argv = [sys.executable, str(script)]
    command = subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)
    result = execute(tmp_path, {'command': command, 'shell': 'cmd' if os.name == 'nt' else 'bash'})
    assert not result.is_error, result.content
    payload = json.loads(result.content)
    if size <= 30_000:
        expected = character * 30_000
    elif character == '😀':
        # 4-byte UTF-8 exceeds the 120,000-byte pipe cap before _bound_stream runs.
        expected = character * 30_000 + '\n[truncated]'
    else:
        marker = f'\n[…中间已省略（原 {size:,} 字符，共保留首尾）…]\n'
        usable = 30_000 - len(marker)
        head = usable // 5
        expected = character * head + marker + character * (usable - head)
    assert payload['stdout'] == payload['stderr'] == expected
    assert payload['output_truncated'] == (size > 30_000)
    assert payload['output_complete']
    assert len(result.to_content()) < SINGLE_RESULT_CHARS


@pytest.mark.parametrize('shell', ['powershell', 'pwsh'])
def test_powershell_preserves_quotes_unicode_and_working_directory(tmp_path, shell):
    if not shutil.which(shell):
        pytest.skip(f'{shell} unavailable')
    folder = tmp_path / 'project with spaces'
    folder.mkdir()
    result = execute(folder, {'shell': shell, 'command': "Write-Output '你好，CodePulse'; Write-Output (Get-Location).Path"})
    payload = json.loads(result.content)
    assert not result.is_error, result.content
    assert '你好，CodePulse' in payload['stdout']
    assert str(folder) in payload['stdout']
    assert payload['shell'] == shell and payload['cwd'] == str(folder)


@pytest.mark.parametrize('shell', ['powershell', 'pwsh'])
def test_powershell_propagates_native_program_failure(tmp_path, shell):
    if not shutil.which(shell):
        pytest.skip(f'{shell} unavailable')
    executable = sys.executable.replace("'", "''")
    result = execute(tmp_path, {'shell': shell, 'command': f"& '{executable}' -c 'import sys; sys.exit(7)'"})
    assert result.code == 'nonzero_exit'
    assert json.loads(result.content)['exit_code'] == 7
    error = execute(tmp_path, {'shell': shell, 'command': "Write-Error 'specific error'"})
    assert error.is_error and 'specific error' in json.loads(error.content)['stderr']


def test_missing_shell_reports_environment_problem(tmp_path, monkeypatch):
    monkeypatch.setattr('codepulse.shell_runtime.shutil.which', lambda _name: None)
    result = execute(tmp_path, {'shell': 'bash', 'command': 'pwd'})
    assert result.code == 'shell_unavailable'
    assert 'bash' in json.loads(result.content)['error']


def test_json_string_numeric_timeout_and_finite_validation(tmp_path):
    tool = Bash(tmp_path)
    result = asyncio.run(tool.execute(json.dumps({'command': 'echo ok', 'timeout': 5})))
    assert not result.is_error
    for value in ('nan', 'inf', '-inf'):
        result = execute(tmp_path, {'command': 'echo unused', 'timeout': value})
        assert result.code == 'invalid_arguments'


@pytest.mark.skipif(os.name != 'nt', reason='Windows cmd')
def test_cmd_reports_missing_program_and_does_not_wait_for_stdin(tmp_path):
    result = execute(tmp_path, {'command': 'codepulse_nonexistent_command_1234'})
    assert result.code == 'nonzero_exit'
    payload = json.loads(result.content)
    assert payload['exit_code'] != 0
    assert 'codepulse_nonexistent_command_1234' in payload['stderr']
    result = execute(tmp_path, {'command': 'set /p INPUT=prompt', 'timeout': 2})
    assert result.code != 'timeout'


@pytest.mark.parametrize('shell', ['powershell', 'pwsh'])
def test_powershell_timeout_reaps_native_child(tmp_path, shell):
    if not shutil.which(shell):
        pytest.skip(f'{shell} unavailable')
    executable = sys.executable.replace("'", "''")
    command = (f"& '{executable}' -c 'import time,pathlib; time.sleep(2); "
               'pathlib.Path("late.txt").write_text("survived")' + "'")

    async def exercise():
        result = await new_default_registry(tmp_path).execute('run', {
            'shell': shell, 'command': command, 'timeout': 0.8,
        })
        assert result.code == 'timeout', result.content
        await asyncio.sleep(2.2)
        assert not (tmp_path / 'late.txt').exists()

    asyncio.run(exercise())


def test_desktop_worker_loop_can_execute_commands(tmp_path):
    from codepulse.desktop.shell.desktop_loop import TurnRunner

    worker = TurnRunner()
    try:
        result = worker._submit_worker(new_default_registry(tmp_path).execute('run', {
            # This verifies execution on the worker loop, not interpreter startup
            # latency (Windows cmd AutoRun hooks may initialize an environment).
            'command': 'python --version', 'timeout': 30,
        }))
        assert not result.is_error, result.content
        assert 'Python' in json.loads(result.content)['stdout']
    finally:
        loop = worker._worker_loop
        loop.call_soon_threadsafe(loop.stop)
        worker._worker_thread.join(timeout=5)
        assert not worker._worker_thread.is_alive()
        loop.close()
