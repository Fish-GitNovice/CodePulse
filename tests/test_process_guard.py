"""The airplane-preview incident must never kill the desktop host again."""
import asyncio
import base64
import json
import os
import subprocess
import sys

import pytest

from codepulse import process_guard
from codepulse.execution import mutation_uncertain
from codepulse.permission import PermissionEngine
from codepulse.process_guard import ProcessProtectionError, check_process_command
from codepulse.process_runtime import run_process
from codepulse.tool import new_default_registry
from codepulse.prompt.environment import gather_environment


INCIDENT_COMMANDS = [
    'powershell -Command "Stop-Process -Name pythonw -Force -ErrorAction SilentlyContinue; '
    'Stop-Process -Name python -Force -ErrorAction SilentlyContinue; Start-Sleep 2"',
    r'cd C:\Users\admin\.codepulse\chats && taskkill /F /IM pythonw.exe /IM python.exe > nul 2>&1 '
    '& timeout /t 2 /nobreak > nul && echo clean done',
]


@pytest.mark.parametrize('command', INCIDENT_COMMANDS + [
    'Stop-Process -Name python* -Force',
    'Get-Process python | Stop-Process -Force',
    'Get-Process python | Stop-Process -Id 123 -Force',
    '$servicePid = 123; Stop-Process -Id $servicePid -Force',
    'foreach ($servicePid in $procs) { Stop-Process -Id $servicePid -Force }',
    'taskkill /f /im node.exe',
    'taskkill /PID %SERVICE_PID% /F',
    r'"C:\Windows\System32\taskkill.exe" /f /im python.exe',
    'cmd /c "taskkill /f /im pythonw.exe"',
    'spps -Name python', 'kill -Name python', 'pkill -f http.server', 'killall python',
    'kill 0', 'kill -1',
])
def test_bulk_or_dynamic_termination_is_rejected(command):
    with pytest.raises(ProcessProtectionError):
        check_process_command(command)


@pytest.mark.parametrize('mode', ['default', 'acceptEdits', 'bypassPermissions'])
@pytest.mark.parametrize('command', INCIDENT_COMMANDS)
def test_incident_commands_are_denied_even_with_full_access(tmp_path, mode, command):
    engine = PermissionEngine(tmp_path, mode=mode, user_dir=tmp_path / 'rules')
    decision = engine.check('run', {'command': command})
    assert not decision.allowed and decision.code == 'process_protected'


@pytest.mark.parametrize('command', [
    'taskkill /PID 999 /T /F', 'Stop-Process -Id 999 -Force', 'kill 999',
    'taskkill /PID 123 /F /PID 999', 'kill 123 999',
])
def test_current_host_and_ancestors_are_rejected(monkeypatch, command):
    monkeypatch.setattr(process_guard, 'protected_process_ids', lambda: {0, 999})
    with pytest.raises(ProcessProtectionError):
        check_process_command(command)


@pytest.mark.parametrize('command', [
    'taskkill /PID 123 /T /F', 'Stop-Process -Id 123 -Force', 'kill 123',
    'netstat -ano | findstr 8765', 'Get-NetTCPConnection -LocalPort 8765',
    'rg -n "Stop-Process; taskkill /IM pythonw.exe" src',
    'echo "Stop-Process -Name python; taskkill /IM pythonw.exe"',
])
def test_scoped_service_pids_and_read_only_commands_are_allowed(monkeypatch, command):
    monkeypatch.setattr(process_guard, 'protected_process_ids', lambda: {0, 999})
    check_process_command(command)


def test_native_process_snapshot_protects_running_host_and_parent():
    protected = process_guard.protected_process_ids()
    assert {0, os.getpid(), os.getppid()} <= protected
    for target in (os.getpid(), os.getppid()):
        with pytest.raises(ProcessProtectionError):
            check_process_command(f'taskkill /PID {target} /T /F')


def test_ordinary_commands_do_not_inspect_os_processes(monkeypatch):
    def forbidden():
        pytest.fail('ordinary commands must not enumerate processes')
    monkeypatch.setattr(process_guard, '_parents', forbidden)
    check_process_command('python -m pytest tests -q')
    check_process_command('Get-Process | Select-Object Id,Path')


def test_failed_process_inspection_still_blocks_termination(monkeypatch):
    def denied():
        raise OSError('snapshot unavailable')
    monkeypatch.setattr(process_guard, '_parents', denied)
    with pytest.raises(ProcessProtectionError):
        check_process_command('taskkill /PID 123 /F')


def test_nested_encoded_powershell_cannot_hide_bulk_termination():
    source = 'Stop-Process -Name pythonw -Force'
    for _ in range(2):
        source = 'powershell -EncodedCommand ' + base64.b64encode(source.encode('utf-16-le')).decode()
    with pytest.raises(ProcessProtectionError):
        check_process_command(source)


def test_registry_replay_blocks_before_os_spawn_and_is_safe_to_retry(tmp_path, monkeypatch):
    def forbidden_spawn(*args, **kwargs):
        pytest.fail('incident command reached OS process creation')
    async def exercise():
        monkeypatch.setattr(asyncio.get_running_loop(), 'subprocess_shell', forbidden_spawn)
        registry = new_default_registry(tmp_path)
        for command in INCIDENT_COMMANDS:
            result = await registry.execute('run', {'command': command})
            assert result.is_error and result.code == 'process_protected'
            assert 'PID' in result.content
            assert not mutation_uncertain(result)
    asyncio.run(exercise())


def test_argv_encoded_command_is_guarded_before_os_spawn():
    encoded = base64.b64encode(INCIDENT_COMMANDS[0].encode('utf-16-le')).decode()
    with pytest.raises(ProcessProtectionError):
        asyncio.run(run_process(argv=['powershell', '-EncodedCommand', encoded],
                                timeout=1, output_limit=100))


def test_pythonw_environment_recommends_console_python_for_services(tmp_path, monkeypatch):
    windowed = tmp_path / 'pythonw.exe'
    console = tmp_path / 'python.exe'
    console.touch()
    monkeypatch.setattr(sys, 'executable', str(windowed))
    environment = gather_environment('test', 'test', tmp_path, include_git=False)
    assert environment.python_executable == str(windowed)
    assert environment.command_python == str(console)
    assert str(console) in environment.render()


@pytest.mark.skipif(os.name != 'nt', reason='Windows incident and real taskkill semantics')
def test_real_single_service_shutdown_leaves_host_running(tmp_path):
    # The target belongs to this test; never execute a broad kill in regression QA.
    # Use the base Python executable so a venv trampoline shim does not race
    # ahead of `taskkill /T` and exit before taskkill terminates the parent PID.
    python_exe = getattr(sys, '_base_executable', sys.executable)
    child = subprocess.Popen([python_exe, '-c', 'import time; time.sleep(30)'],
                             creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        result = asyncio.run(new_default_registry(tmp_path).execute('run', {
            # This checks process ownership, not taskkill startup latency on a
            # Windows worker running the full suite under coverage.
            'command': f'taskkill /PID {child.pid} /T /F', 'timeout': 20,
        }))
        assert not result.is_error, result.content
        assert json.loads(result.content)['exit_code'] == 0
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
