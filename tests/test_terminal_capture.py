"""Permission, evidence and lifecycle regressions for real terminal capture.

Native tests need an unlocked Windows desktop. Opt in with
CODEPULSE_TERMINAL_SCREENSHOT_TESTS=1; headless CI still runs the boundary tests.
"""
import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

from codepulse.permission import PermissionEngine
from codepulse.tool.terminal import TerminalScreenshot
from codepulse.terminal_capture import _publish


@pytest.mark.parametrize('update', [
    {'command': ''}, {'command': 'echo x\0'}, {'path': 'image.jpg'}, {'path': ''},
    {'timeout': 0}, {'timeout': True}, {'timeout': 1801}, {'shell': 'sh'}, {'unused': 'x'},
])
def test_invalid_requests_are_rejected_at_both_boundaries(tmp_path, update):
    args = {'command': 'echo hello', 'path': 'capture.png', **update}
    assert asyncio.run(TerminalScreenshot(tmp_path).execute(args)).code == 'invalid_arguments'
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'home')
    assert engine.check('terminal_screenshot', args).code == 'invalid_arguments'


def test_permissions_compose_command_and_write_and_scope_grants(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'home')
    args = {'command': 'echo hello', 'path': 'capture.png'}
    assert engine.check('terminal_screenshot', args).effect == 'ask'
    engine.allow_for_session('terminal_screenshot', args)
    assert engine.check('terminal_screenshot', args).allowed
    assert engine.check('terminal_screenshot', {**args, 'command': 'echo changed'}).effect == 'ask'
    assert engine.check('terminal_screenshot', {**args, 'path': 'changed.png'}).effect == 'ask'
    engine.set_mode('bypassPermissions')
    assert engine.check('terminal_screenshot', args).allowed
    assert engine.check('terminal_screenshot', {**args, 'command': 'git reset --hard HEAD'}).code == 'dangerous_command'
    assert engine.check('terminal_screenshot', {**args, 'command': 'taskkill /IM python.exe /F'}).code == 'process_protected'
    assert engine.check('terminal_screenshot', {**args, 'path': str(tmp_path.parent / 'escape.png')}).effect == 'deny'
    engine.set_mode('plan')
    assert engine.check('terminal_screenshot', args).code == 'plan_mode_blocked'


@pytest.mark.parametrize('rule', ['run', 'write', 'terminal_screenshot'])
def test_explicit_denies_win_over_full_access_and_screenshot_grants(tmp_path, rule):
    (tmp_path / '.codepulse').mkdir()
    (tmp_path / '.codepulse' / 'permissions.yaml').write_text(
        f'rules:\n  - rule: "{rule}"\n    effect: deny\n', encoding='utf-8')
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'home')
    args = {'command': 'echo hello', 'path': 'capture.png'}
    engine.allow_for_session('terminal_screenshot', args)
    assert engine.check('terminal_screenshot', args).effect == 'deny'


def test_existing_capture_never_executes_the_command(tmp_path, monkeypatch):
    import codepulse.terminal_capture as backend
    async def unexpected(*args):
        pytest.fail('command must not be executed when target exists')
    monkeypatch.setattr(backend, 'capture_terminal', unexpected)
    target = tmp_path / 'capture.png'
    target.write_bytes(b'keep existing file')
    result = asyncio.run(TerminalScreenshot(tmp_path).execute({'command': 'echo x', 'path': target.name}))
    assert result.code == 'file_exists'
    assert target.read_bytes() == b'keep existing file'


def test_terminal_cannot_bypass_document_scope(tmp_path):
    from codepulse.permission.scope import TaskScope
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'home')
    engine.set_scope(TaskScope(active=True))
    args = {'command': 'python manage.py migrate', 'path': 'migration.png'}
    engine.allow_for_session('terminal_screenshot', args)
    decision = engine.check('terminal_screenshot', args)
    assert decision.effect == 'ask' and decision.code == 'task_scope'


def test_registered_terminal_is_discoverable_and_has_capability_guidance(tmp_path):
    from codepulse.agent.tool_loading import ToolLoading
    from codepulse.prompt.capabilities import render_capabilities
    from codepulse.tool import new_default_registry
    registry = new_default_registry(tmp_path)
    loader = ToolLoading()
    result = loader.discover({'names': ['terminal_screenshot']}, registry.definitions())
    assert not result.is_error
    selected, _ = loader.select(registry.definitions())
    assert 'terminal_screenshot' in {item['name'] for item in selected}
    assert '真实终端运行截图' in render_capabilities(['terminal_screenshot'])


def test_publish_checks_evidence_and_never_overwrites(tmp_path):
    from PIL import Image, ImageDraw
    source = tmp_path / 'source.png'
    target = tmp_path / 'capture.png'
    image = Image.new('RGB', (300, 200))
    image.save(source)
    with pytest.raises(ValueError, match='空白'):
        _publish(source, target)
    ImageDraw.Draw(image).text((20, 20), 'real terminal output', fill='white')
    image.save(source)
    assert _publish(source, target) == [300, 200]
    original = target.read_bytes()
    with pytest.raises(FileExistsError):
        _publish(source, target)
    assert target.read_bytes() == original


def test_live_output_is_bounded_and_does_not_change_capture(tmp_path):
    from codepulse.process_runtime import run_process
    chunks = []
    result = asyncio.run(run_process(argv=[sys.executable, '-c', "print('x'*1000)"],
                                     timeout=10, output_limit=100,
                                     on_output=lambda fd, data: chunks.append((fd, data))))
    assert result.exit_code == 0 and result.stdout_truncated
    assert b''.join(data for fd, data in chunks if fd == 1) == result.stdout
    assert len(result.stdout) == 100


native = pytest.mark.skipif(os.name != 'nt' or os.environ.get('CODEPULSE_TERMINAL_SCREENSHOT_TESTS') != '1',
                            reason='requires an interactive Windows desktop and explicit native-test opt-in')


@native
@pytest.mark.parametrize(('shell', 'command', 'exit_code', 'expected'), [
    ('cmd', 'echo terminal-native-ok && python -c "print(\'中文真实输出\')"', 0, '中文真实输出'),
    ('cmd', 'python -c "import sys; print(\'actual failure\',file=sys.stderr); sys.exit(7)"', 7, 'actual failure'),
    ('powershell', "Write-Output 'PowerShell 中文'; exit 4", 4, 'PowerShell 中文'),
])
def test_native_terminal_captures_actual_result_in_unicode_directory(tmp_path, shell, command, exit_code, expected):
    from PIL import Image
    root = tmp_path / '中文 & spaced path'
    root.mkdir()
    result = asyncio.run(TerminalScreenshot(root).execute({
        'command': command, 'shell': shell, 'path': 'terminal.png', 'timeout': 20,
    }))
    payload = json.loads(result.content)
    assert payload['exit_code'] == exit_code, result.to_content()
    assert result.is_error == (exit_code != 0)
    assert payload['screenshot_captured'] and payload['capture_method'] == 'window'
    assert expected in payload['stdout'] + payload['stderr']
    with Image.open(payload['path']) as image:
        assert image.width < 1400 and image.height < 1000
        image.verify()


@native
def test_native_timeout_and_cancellation_clean_up_child_process(tmp_path):
    import ctypes
    from ctypes import wintypes
    script = tmp_path / 'sleep.py'
    script.write_text("import os,time\nfrom pathlib import Path\nPath('pid.txt').write_text(str(os.getpid()))\nprint('before timeout',flush=True)\ntime.sleep(60)\n")
    async def exercise(cancel):
        (tmp_path / 'pid.txt').unlink(missing_ok=True)
        tool = TerminalScreenshot(tmp_path)
        task = asyncio.create_task(tool.execute({'command': 'python sleep.py', 'path': 'cancel.png' if cancel else 'timeout.png',
                                                 'timeout': 30 if cancel else 2}))
        if cancel:
            for _ in range(400):
                if (tmp_path / 'pid.txt').exists():
                    break
                await asyncio.sleep(0.05)
            assert (tmp_path / 'pid.txt').exists(), 'child never started'
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            payload = json.loads(result.content)
            assert result.code == 'timeout', result.to_content()
            assert payload['screenshot_captured'] and payload['cleanup_complete']
            assert 'before timeout' in payload['stdout']
        pid = int((tmp_path / 'pid.txt').read_text())
        kernel = ctypes.WinDLL('kernel32')
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if handle:
            code = wintypes.DWORD()
            try:
                assert kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259
            finally:
                kernel.CloseHandle(handle)
    asyncio.run(exercise(False))
    asyncio.run(exercise(True))
