"""Real command lifecycle and permission → journal → UI/Agent regressions."""
import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from unittest.mock import AsyncMock, Mock

import pytest

from codepulse import process_runtime
from codepulse.agent.progress import ToolProgress
from codepulse.execution import ExecutionJournal, mutation_uncertain
from codepulse.llm import ToolCallComplete, ToolResultBlock, StreamEnd, TextDelta
from codepulse.permission import PermissionEngine
from codepulse.permission.blacklist import dangerous_command_reason
from codepulse.process_runtime import run_process
from codepulse.tool import new_default_registry
from codepulse.tool.bash import Bash, _shell_output


def test_terminated_job_waits_for_exit_without_killing_pid_again(monkeypatch):
    async def exercise():
        job, transport = Mock(assigned=True), Mock()
        job.terminate.return_value = True
        transport.get_returncode.return_value = None
        loop = asyncio.get_running_loop()
        protocol = Mock(exited=loop.create_future())
        spawn = loop.create_future()
        spawn.set_result((transport, protocol))
        killer = AsyncMock()
        monkeypatch.setattr(process_runtime, "_terminate_windows_tree", killer)
        loop.call_soon(protocol.exited.set_result, 1)
        assert await process_runtime._stop_spawn(spawn, job)
        job.terminate.assert_called_once_with(1)
        killer.assert_not_called()
        transport.kill.assert_not_called()
        transport.close.assert_called_once()

    asyncio.run(exercise())


@pytest.mark.skipif(os.name != "nt", reason="Windows process tree cleanup")
def test_taskkill_second_timeout_still_stops_parent_and_closes_pipes(monkeypatch):
    async def exercise():
        killer = Mock(wait=AsyncMock(side_effect=TimeoutError))
        spawn = AsyncMock(return_value=killer)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(process_runtime, "runtime_environment", lambda: {"PATH": "filtered"})
        transport = Mock()
        transport.get_pid.return_value = 12345
        transport.get_returncode.return_value = None
        protocol = Mock(exited=asyncio.get_running_loop().create_future())
        transport.kill.side_effect = lambda: protocol.exited.set_result(1)

        assert not await process_runtime._stop(transport, protocol)
        assert killer.wait.await_count == 2
        killer.kill.assert_called_once()
        transport.kill.assert_called_once()
        transport.close.assert_called_once()
        assert os.path.isabs(spawn.call_args.args[0])
        assert spawn.call_args.kwargs["env"] == {"PATH": "filtered"}

    asyncio.run(exercise())


@pytest.mark.skipif(os.name != "nt", reason="Windows process tree cleanup")
@pytest.mark.parametrize("failure", ["timeout", "nonzero", "unavailable"])
def test_parent_reaped_does_not_imply_windows_tree_stopped(monkeypatch, failure):
    process = Mock(pid=12345)
    process.poll.return_value = None
    result = Mock(returncode=1)
    error = {"timeout": subprocess.TimeoutExpired("taskkill", 1), "unavailable": OSError()}.get(failure)
    run = Mock(return_value=result, side_effect=error)
    monkeypatch.setattr(subprocess, "run", run)
    assert not process_runtime.kill_process_tree_sync(process, timeout=1)
    assert os.path.isabs(run.call_args.args[0][0])
    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=1)


@pytest.mark.skipif(os.name != "nt", reason="Windows process tree cleanup")
def test_async_tree_cleanup_preserves_uncertainty_if_parent_exits(monkeypatch):
    process = Mock(pid=12345, returncode=None, wait=AsyncMock(return_value=0))

    async def finish_parent():
        process.returncode = 0
        return 1

    killer = Mock(wait=finish_parent)
    spawn = AsyncMock(return_value=killer)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert not asyncio.run(process_runtime.kill_process_tree(process, killer_env={}))
    assert spawn.call_args.kwargs["env"] == {}
    process.kill.assert_not_called()
    process.wait.assert_awaited_once()


def python_command(source):
    argv = [sys.executable, '-c', source]
    return subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)


def execute(root, args):
    return asyncio.run(new_default_registry(root).execute('run', args))


def launcher(marker='child-ready.txt'):
    child = ('import time,pathlib; flag=pathlib.Path("release-child"); deadline=time.monotonic()+30\n'
             'while not flag.exists() and time.monotonic()<deadline: time.sleep(.02)\n'
             f'pathlib.Path({marker!r}).write_text("ready")')
    return (
        'import subprocess,sys,pathlib; '
        'p=pathlib.Path("launch-count.txt"); p.write_text(p.read_text()+"x" if p.exists() else "x"); '
        f'subprocess.Popen([sys.executable,"-c",{child!r}], '
        'stdout=sys.stdout,stderr=sys.stderr,stdin=subprocess.DEVNULL, '
        'creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)); print("LAUNCHED",flush=True)'
    )


def test_launcher_exit_does_not_wait_for_inherited_pipes_or_kill_background_child(tmp_path):
    async def exercise():
        started = time.monotonic()
        result = await new_default_registry(tmp_path).execute('run', {
            'command': python_command(launcher()), 'timeout': 10,
        })
        (tmp_path / 'release-child').touch()
        assert not result.is_error, result.content
        payload = json.loads(result.content)
        assert not result.is_error, result.content
        assert payload['exit_code'] == 0 and payload['exit_code_accepted']
        assert payload['output_complete'] is False and 'output_note' in payload, result.content
        assert not payload.get('timed_out') and not mutation_uncertain(result)
        assert 'LAUNCHED' in payload['stdout']
        assert time.monotonic() - started < 10
        for _ in range(100):
            if (tmp_path / 'child-ready.txt').exists():
                break
            await asyncio.sleep(.05)
        assert (tmp_path / 'child-ready.txt').read_text() == 'ready'
        assert (tmp_path / 'launch-count.txt').read_text() == 'x'
    asyncio.run(exercise())


@pytest.mark.parametrize('shell', [None, 'powershell', 'pwsh'])
def test_environment_values_are_exact_and_do_not_leak_to_later_calls(tmp_path, shell, monkeypatch):
    if shell and not shutil.which(shell):
        pytest.skip(f'{shell} unavailable')
    key = 'CODEPULSE_ENV_LIFECYCLE'
    monkeypatch.setenv(key, 'parent value')
    path = str(tmp_path / 'Program Files' / '中文 JDK')
    if shell:
        command = f"Write-Output $env:{key}"
    else:
        command = python_command(f'import os; print(os.environ[{key!r}])')
    result = execute(tmp_path, {'command': command, 'env': {key: path}, **({'shell': shell} if shell else {})})
    assert not result.is_error, result.content
    assert json.loads(result.content)['stdout'].strip() == path
    result = execute(tmp_path, {'command': command, **({'shell': shell} if shell else {})})
    assert json.loads(result.content)['stdout'].strip() == 'parent value'
    assert os.environ[key] == 'parent value'


def test_python_diagnostics_can_print_unicode_without_changing_parent_environment(tmp_path, monkeypatch):
    monkeypatch.setenv('PYTHONUTF8', '0')
    monkeypatch.setenv('PYTHONIOENCODING', 'gbk')
    command = python_command('import sys; print(chr(0x2764) + chr(0x4e2d)); print(chr(0x1f680), file=sys.stderr)')
    result = execute(tmp_path, {'command': command})
    assert not result.is_error, result.content
    payload = json.loads(result.content)
    assert payload['stdout'].strip() == '❤中'
    assert payload['stderr'].strip() == '🚀'
    assert payload['exit_code'] == 0
    assert os.environ['PYTHONUTF8'] == '0' and os.environ['PYTHONIOENCODING'] == 'gbk'


def test_python_encoding_defaults_preserve_explicit_command_overrides(tmp_path):
    command = python_command('import sys; print(sys.flags.utf8_mode); print(sys.stdout.encoding)')
    keys = ('pythonutf8', 'pythonioencoding') if os.name == 'nt' else ('PYTHONUTF8', 'PYTHONIOENCODING')
    result = execute(tmp_path, {'command': command, 'env': {keys[0]: '0', keys[1]: 'ascii'}})
    assert not result.is_error, result.content
    assert json.loads(result.content)['stdout'].splitlines() == ['0', 'ascii']
    result = execute(tmp_path, {'command': command})
    assert not result.is_error, result.content
    assert json.loads(result.content)['stdout'].splitlines() == ['1', 'utf-8']


def test_explicit_query_exit_code_stays_one_through_result_and_agent_progress(tmp_path):
    command = ('echo codepulse | findstr codepulse_never_matches_1234' if os.name == 'nt'
               else 'printf codepulse | grep codepulse_never_matches_1234')
    assert execute(tmp_path, {'command': command}).is_error
    result = execute(tmp_path, {'command': command, 'expected_exit_codes': [0, 1]})
    payload = json.loads(result.to_content())
    assert not result.is_error and result.code == 'ok'
    assert payload['exit_code'] == 1 and payload['exit_code_accepted'] is True
    assert payload['stdout'] == payload['stderr'] == ''
    tracker = ToolProgress()
    call = ToolCallComplete('query', 'run', {'command': command, 'expected_exit_codes': [0, 1]})
    tracker.observe([call], [ToolResultBlock('query', result.to_content(), result.is_error)])
    assert tracker.routine_success and tracker.failure_rounds == 0
    # A genuine error outside the declared set must retain its failure signal.
    failed = execute(tmp_path, {'command': python_command('raise SystemExit(7)'), 'expected_exit_codes': [0, 1]})
    assert failed.is_error and json.loads(failed.content)['exit_code'] == 7


def test_expected_exit_policy_cannot_turn_timeout_into_success(tmp_path):
    result = execute(tmp_path, {'command': python_command('import time; time.sleep(5)'),
                                'timeout': 0.2, 'expected_exit_codes': [-1, 0, 1]})
    assert result.is_error and result.code == 'timeout'
    assert json.loads(result.content.split('\n命令超过')[0])['cleanup_complete']


def test_command_that_finished_at_the_deadline_is_not_reported_as_timeout(tmp_path, monkeypatch):
    """deadline 与子进程退出撞在一起时，不能既给 exit_code=0 又说 timed_out。

    真实形态是 `spawn` 的返回值比 `protocol.process_exited` 晚到：`run_process`
    手里还没有 transport，旧代码据此判成超时，上层于是把一条已经跑完的命令报成
    「命令超过 N 秒未结束，已终止」。
    """
    async def exercise():
        loop = asyncio.get_running_loop()
        original = process_runtime._spawn_command
        original_timeout = asyncio.timeout
        deadline = None

        def capture_timeout(delay):
            nonlocal deadline
            deadline = original_timeout(delay)
            return deadline

        async def late_return(**kwargs):
            transport, protocol = await original(**kwargs)
            # 进程已经退出（退出码已交给 protocol），transport 还在交还的路上。
            await asyncio.wait_for(asyncio.shield(protocol.exited), 5)
            # Start the boundary race only after exit, independently of OS
            # process startup time on a loaded CI worker.
            deadline.reschedule(loop.time() + .05)
            await asyncio.sleep(1)
            return transport, protocol

        monkeypatch.setattr(process_runtime, '_spawn_command', late_return)
        monkeypatch.setattr(asyncio, 'timeout', capture_timeout)
        argv = ['cmd.exe', '/c', 'echo ok'] if os.name == 'nt' else ['sh', '-c', 'echo ok']
        result = await run_process(argv=argv, cwd=str(tmp_path), timeout=10, output_limit=1024)
        assert result.exit_code == 0, result
        assert result.timed_out is False, result
        assert b'ok' in result.stdout
    asyncio.run(exercise())


@pytest.mark.parametrize('extra', [
    {'env': {'BAD=NAME': 'x'}}, {'env': {'': 'x'}}, {'env': {'A': 3}},
    {'env': {'A': 'x\0y'}}, {'env': {'A\0B': 'x'}}, {'env': []},
    {'expected_exit_codes': []}, {'expected_exit_codes': [True]},
    {'expected_exit_codes': [1.5]}, {'expected_exit_codes': ['1']},
    {'expected_exit_codes': [2**40]}, {'expected_exit_codes': list(range(33))},
])
def test_execution_and_permission_validate_structured_options_identically(tmp_path, extra):
    args = {'command': 'echo unused', **extra}
    assert execute(tmp_path, args).code == 'invalid_arguments'
    assert asyncio.run(Bash(tmp_path).execute(args)).code == 'invalid_arguments'
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'rules')
    assert engine.check('run', args).code == 'invalid_arguments'


def test_environment_changes_require_matching_approval_without_persisting_values(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'rules')
    plain = {'command': 'python --version'}
    assert engine.check('run', plain).allowed
    env = {**plain, 'env': {'PATH': 'private-context-value'}}
    assert engine.check('run', env).effect == 'ask'
    engine.allow_for_session('run', env)
    assert engine.check('run', env).allowed
    assert engine.check('run', {**env, 'env': {'PATH': 'changed'}}).effect == 'ask'
    assert engine.check('run', {**env, 'expected_exit_codes': [0, 1]}).effect == 'ask'
    target = engine.allow_always('run', env)
    assert 'private-context-value' not in target.read_text(encoding='utf-8')
    reloaded = PermissionEngine(tmp_path, user_dir=tmp_path / 'rules')
    assert reloaded.check('run', env).allowed
    assert reloaded.check('run', {**env, 'env': {'PATH': 'changed'}}).effect == 'ask'


@pytest.mark.parametrize('command', [
    'Get-ChildItem | Format-Table', 'Get-Date -Format HHmmss', 'Get-Date -Format "yyyy-MM-dd"',
    'python format.py', 'dotnet format --verify-no-changes',
    'Remove-Item ./build -Recurse -Force; Get-Item C:\\',
    'del ./temp.txt & dir C:\\',
])
def test_normal_format_and_separate_statements_are_not_hard_denied(command):
    assert dangerous_command_reason(command) is None


@pytest.mark.parametrize('command', [
    'format C:', 'format.com D:', 'diskpart.exe /s script.txt',
    'cmd /c "format D:"', 'powershell -Command "format C:"',
    r'"C:\Program Files\format.com" C:', r'C:\Windows\System32\diskpart.exe',
    'Get-Date; Remove-Item C:\\ -Recurse -Force', 'del C:\\ & echo done',
    'echo "$(format C:)"',
    'start /b format C:', 'Start-Process -FilePath format.com -ArgumentList C:',
    'call format C:', 'sudo env -i diskpart.exe', 'for %a in (C:) do format %a',
])
def test_real_destructive_commands_remain_denied(command):
    assert dangerous_command_reason(command)


def test_incomplete_output_does_not_become_a_routine_success():
    tracker = ToolProgress()
    call = ToolCallComplete('launch', 'run', {'command': 'start app'})
    result = ToolResultBlock('launch', json.dumps({'stdout': '', 'stderr': '', 'exit_code': 0,
                                                  'output_complete': False, 'exit_code_accepted': True}))
    tracker.observe([call], [result])
    assert not tracker.routine_success and not tracker.stalled


def test_powershell_clixml_errors_are_readable_without_losing_real_diagnostics():
    xml = b'#< CLIXML\r\n<Objs xmlns="http://schemas.microsoft.com/powershell/2004/04"><S S="Error">bad argument_x000D__x000A_</S><Obj S="progress" /></Objs>'
    assert _shell_output(xml, 'powershell') == 'bad argument\r\n'
    assert _shell_output(xml[:-12], 'powershell') == xml[:-12].decode()
    assert _shell_output(xml, 'cmd') == xml.decode()


def test_cancel_during_process_creation_still_reaps_the_spawned_process(tmp_path, monkeypatch):
    async def exercise():
        original = process_runtime._spawn_command
        async def delayed(**kwargs):
            result = await original(**kwargs)
            if kwargs['argv'][0] == sys.executable:
                await asyncio.sleep(0.25)
            return result
        monkeypatch.setattr(process_runtime, '_spawn_command', delayed)
        command = 'import time,pathlib; time.sleep(1.4); pathlib.Path("leaked.txt").write_text("bad")'
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(run_process(argv=[sys.executable, '-c', command], cwd=str(tmp_path),
                                               timeout=10, output_limit=1024), 0.1)
        await asyncio.sleep(1.5)
        assert not (tmp_path / 'leaked.txt').exists()
    asyncio.run(exercise())


def test_agent_journal_resume_keeps_launcher_receipt_and_does_not_launch_twice(tmp_path):
    from test_execution_reliability import Provider, make_agent, run
    from codepulse.conversation import Conversation
    args = {'command': python_command(launcher()), 'timeout': 10}
    provider = Provider([[ToolCallComplete('launch', 'run', args), StreamEnd(stop_reason='tool_calls')],
                         [RuntimeError('simulated interruption after receipt')]])
    agent = make_agent(tmp_path, provider)
    journal = agent.execution_journal = ExecutionJournal(tmp_path)
    conversation = Conversation()
    conversation.add_user('启动一次，稍后单独核对服务状态')
    events = run(agent, conversation)
    result = next(event.tool.result for event in events if event.tool and event.tool.result)
    (tmp_path / 'release-child').touch()
    assert not result.is_error, result.content
    old = agent.execution_id
    step = journal.get(old)['steps'][0]
    assert step['status'] == 'completed'
    assert json.loads(json.loads(step['result'])['content'])['output_complete'] is False
    resumed, _ = journal.restore(old)
    provider = Provider([[ToolCallComplete('launch-again', 'run', args), StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('启动命令已退出，服务状态仍需核验。'), StreamEnd()]])
    continued = make_agent(tmp_path, provider)
    continued.execution_journal, continued.resume_execution_id = journal, old
    resumed.add_user('继续')
    run(continued, resumed)
    assert (tmp_path / 'launch-count.txt').read_text() == 'x'
    assert continued.completion_report['status'] == 'partial'
    for _ in range(100):
        if (tmp_path / 'child-ready.txt').exists():
            break
        time.sleep(.05)
    assert (tmp_path / 'child-ready.txt').exists()


def test_provider_schemas_preserve_environment_and_exit_policy():
    from codepulse.llm.tools import build_tool_definitions
    definitions = new_default_registry('.').definitions_filtered(['run'])
    for protocol in ('openai', 'openai-compat', 'anthropic'):
        built = build_tool_definitions(definitions, protocol, strict=True)
        run = next(item for item in built if item.get('name', item.get('function', {}).get('name')) == 'run')
        schema = run.get('input_schema') or run.get('parameters') or run['function']['parameters']
        assert schema['properties']['env']['additionalProperties'] == {'type': 'string'}
        assert schema['properties']['expected_exit_codes']['items']['type'] == 'integer'


def test_hook_explicit_exit_two_still_blocks_with_background_output_open(tmp_path):
    from codepulse.hook.executor import Executor
    source = launcher(str(tmp_path / 'hook-ready.txt')) + '; raise SystemExit(2)'
    # The launcher runs from this test directory so the child handshake is scoped.
    script = tmp_path / 'hook-launcher.py'
    script.write_text('import os\nos.chdir(' + repr(str(tmp_path)) + ')\n' + source, encoding='utf-8')
    argv = [sys.executable, str(script)]
    command = subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)
    try:
        result = asyncio.run(Executor()._run_shell(command, 10, {}, True, False))
        assert result.blocked and not result.error
    finally:
        (tmp_path / 'release-child').touch()


def test_repeated_cancellation_does_not_cancel_process_cleanup(tmp_path, monkeypatch):
    async def exercise():
        original = process_runtime._spawn_command
        async def delayed(**kwargs):
            result = await original(**kwargs)
            if kwargs['argv'][0] == sys.executable:
                await asyncio.sleep(.4)
            return result
        monkeypatch.setattr(process_runtime, '_spawn_command', delayed)
        task = asyncio.create_task(run_process(
            argv=[sys.executable, '-c', 'import time,pathlib; time.sleep(2); pathlib.Path("leak").touch()'],
            cwd=str(tmp_path), timeout=10, output_limit=1024))
        await asyncio.sleep(.05)
        task.cancel()
        await asyncio.sleep(.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(2.2)
        assert not (tmp_path / 'leak').exists()
    asyncio.run(exercise())


def test_skill_script_receives_large_utf8_stdin_and_uses_its_working_directory(tmp_path):
    from codepulse.skills.types import ToolSpec
    from codepulse.tool.skill_tool import SkillTool
    source = ('import json,sys,os; value=json.loads(sys.stdin.buffer.read().decode("utf-8")); '
              'print(json.dumps({"length":len(value["text"]),"cwd":os.getcwd()}))')
    tool = SkillTool(ToolSpec('inspect', [sys.executable, '-c', source], base_dir=tmp_path))
    result = asyncio.run(tool.execute({'text': '中文' * 100000}))
    assert not result.is_error, result.content
    payload = json.loads(result.content)
    assert payload['length'] == 200000 and payload['cwd'] == str(tmp_path)
