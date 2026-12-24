"""Short-lived, owned conhost worker with exact HWND capture and bounded commands.

The window belongs to the helper, not cmd's PID (Terminal/ConPTY can host cmd
elsewhere). No terminal defaults or registry settings are changed. All Win32
and imaging imports stay outside desktop startup and outside the Qt process.
"""
from __future__ import annotations

import asyncio
import codecs
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

from .child_env import filtered_environment
from .process_runtime import kill_process_tree


async def _kill_tree(process: asyncio.subprocess.Process) -> None:
    # 终止整棵进程树并回收；超时预算与兜底统一走共享实现。
    await kill_process_tree(process)


def _publish(image_path: Path, target: Path) -> list[int]:
    from PIL import Image
    with Image.open(image_path) as image:
        image.load()
        if image.format != 'PNG' or not 100 <= image.width <= 8192 or not 100 <= image.height <= 8192:
            raise ValueError('终端截图尺寸或格式无效')
        if all(low == high for low, high in image.convert('RGB').getextrema()):
            raise ValueError('终端截图为空白画面')
        size = list(image.size)
    data = image_path.read_bytes()
    if len(data) > 5 * 1024 * 1024:
        raise ValueError('终端截图超过 5 MiB')
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('xb') as handle:
        handle.write(data)
    return size


async def capture_terminal(args: dict[str, Any], cwd: str, target: Path) -> dict[str, Any]:
    executable = Path(sys.executable)
    if executable.name.lower() == 'pythonw.exe':
        executable = executable.with_name('python.exe')
    host = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'conhost.exe'
    if not executable.is_file() or not host.is_file():
        return {'code': 'terminal_unavailable', 'command_started': False,
                'error': '找不到终端截图所需的 Python 或 Windows Console Host。'}
    with tempfile.TemporaryDirectory(prefix='codepulse-terminal-') as directory:
        root = Path(directory)
        request = root / 'request.json'
        request.write_text(json.dumps({**args, 'cwd': cwd, 'parent_pid': os.getpid()}, ensure_ascii=False), encoding='utf-8')
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            str(host), '-ForceNoHandoff', '--', str(executable), '-u', str(Path(__file__).resolve()), str(request),
            cwd=cwd, creationflags=subprocess.CREATE_NEW_CONSOLE,
            # 承载进程同样过滤：worker 内部起命令时还会再过一遍，
            # 但这一层不能留"以后加一行日志就把环境打出来"的口子。
            env=filtered_environment(),
        ))
        try:
            process = await asyncio.shield(spawn)
            deadline = time.monotonic() + args.get('timeout', 120) + 25
            while not (root / 'result.json').exists():
                if process.returncode is not None or time.monotonic() >= deadline:
                    return {'code': 'terminal_capture_failed', 'command_started': 'unknown',
                            'error': '终端截图助手未返回执行回执；请先核对命令副作用，勿直接重跑。'}
                await asyncio.sleep(0.05)
            payload = json.loads((root / 'result.json').read_text(encoding='utf-8'))
            if payload.get('screenshot_captured'):
                try:
                    payload['size'] = await asyncio.to_thread(_publish, root / 'capture.png', target)
                    payload['path'] = str(target)
                except (OSError, ValueError) as exc:
                    payload.update(code='terminal_capture_failed', screenshot_captured=False, error=str(exc))
            return payload
        finally:
            # The helper deliberately stays alive until its result has been read.
            # Closing this owned tree also closes its console; never close user windows.
            from .process_runtime import _own_cleanup
            async def cleanup():
                try:
                    launched = await asyncio.wait_for(asyncio.shield(spawn), 5)
                except TimeoutError:
                    def late_cleanup(done):
                        if not done.cancelled() and done.exception() is None:
                            _own_cleanup(asyncio.create_task(_kill_tree(done.result())))
                    spawn.add_done_callback(late_cleanup)
                    return
                except OSError:
                    return
                await _kill_tree(launched)
            pending = _own_cleanup(asyncio.create_task(cleanup()))
            # A second stop click must not cancel cleanup or leave a console behind.
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    continue
            pending.result()


def _windows():
    import ctypes
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    user = ctypes.WinDLL('user32', use_last_error=True)
    signatures = (
        (kernel, 'GetConsoleWindow', [], w.HWND),
        (kernel, 'SetConsoleTitleW', [w.LPCWSTR], w.BOOL),
        (kernel, 'SetConsoleOutputCP', [w.UINT], w.BOOL),
        (kernel, 'SetConsoleCP', [w.UINT], w.BOOL),
        (kernel, 'OpenProcess', [w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
        (kernel, 'WaitForSingleObject', [w.HANDLE, w.DWORD], w.DWORD),
        (kernel, 'CloseHandle', [w.HANDLE], w.BOOL),
        (user, 'IsWindowVisible', [w.HWND], w.BOOL),
        (user, 'ShowWindow', [w.HWND, ctypes.c_int], w.BOOL),
        (user, 'SetWindowPos', [w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT], w.BOOL),
        (user, 'GetWindowThreadProcessId', [w.HWND, ctypes.POINTER(w.DWORD)], w.DWORD),
    )
    for dll, name, params, result in signatures:
        function = getattr(dll, name)
        function.argtypes, function.restype = params, result
    # Only the helper's DPI context changes, never Qt's process-wide context.
    user.SetProcessDPIAware()
    return kernel, user


async def _worker(request: Path) -> None:
    from codepulse.git_safety import inspection_environment
    from codepulse.permission.commands import command_kind
    from codepulse.permission.sandbox import PathSandbox
    from codepulse.process_runtime import run_process
    from codepulse.python_runtime import command_environment
    from codepulse.shell_runtime import shell_argv
    from codepulse.tool.bash import _shell_output
    from PIL import ImageGrab
    kernel, user = _windows()
    args = json.loads(request.read_text(encoding='utf-8'))
    parent = kernel.OpenProcess(0x00100000, False, args['parent_pid'])  # SYNCHRONIZE
    if not parent:
        return
    payload: dict[str, Any] = {'command_started': False, 'screenshot_captured': False, 'cwd': args['cwd']}
    try:
        hwnd = kernel.GetConsoleWindow()
        if not hwnd or not user.IsWindowVisible(hwnd):
            raise RuntimeError('没有可见的独立终端窗口；命令尚未执行。请使用交互式 Windows 桌面。')
        kernel.SetConsoleTitleW('CodePulse - Terminal Screenshot')
        kernel.SetConsoleOutputCP(65001)
        kernel.SetConsoleCP(65001)
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        # Keep a consistent readable size without maximizing or taking focus.
        user.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        user.SetWindowPos(hwnd, None, 0, 0, 1100, 760, 0x0010 | 0x0002)  # NOACTIVATE | NOMOVE
        print(f"CodePulse terminal capture\nWorking directory: {args['cwd']}\nShell: {args.get('shell', 'cmd')}\n")
        print('> ' + args['command'] + '\n', flush=True)
        shell, argv = shell_argv(args['command'], args.get('shell', 'cmd'))
        # 截屏里的终端同样是子进程：`set` 一敲就能把宿主密钥打进画面上，
        # 而画面会作为图片进入模型上下文。与 run 用同一套凭据过滤。
        base_env = filtered_environment()
        if command_kind(args['command'], PathSandbox(args['cwd'])) == 'read_only':
            env = inspection_environment(base_env, work_dir=args['cwd'] if 'git' in args['command'].casefold() else None)
        else:
            env = command_environment(args['cwd'], base_env)
        env.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1')
        from .secret_guard import redact as _redact_secret
        decoders = {fd: codecs.getincrementaldecoder('utf-8')('replace') for fd in (1, 2)}
        line_bufs = {1: '', 2: ''}

        def output(fd: int, data: bytes) -> None:
            chunk = line_bufs[fd] + decoders[fd].decode(data)
            if '\n' in chunk:
                complete, line_bufs[fd] = chunk.rsplit('\n', 1)
                print(_redact_secret(complete + '\n')[0], end='', flush=True)
            elif len(chunk) > 4096:
                print(_redact_secret(chunk)[0], end='', flush=True)
                line_bufs[fd] = ''
            else:
                line_bufs[fd] = chunk

        # cmd receives the original command string, never list2cmdline-escaped /k text.
        command = 'chcp 65001 >nul & ' + args['command'] if shell == 'cmd' else None
        task = asyncio.create_task(run_process(
            command=command, argv=argv if shell != 'cmd' else None,
            executable=argv[0] if shell == 'cmd' else None,
            cwd=args['cwd'], env=env, timeout=args.get('timeout', 120), output_limit=60000,
            on_output=output,
        ))
        payload['command_started'] = True
        try:
            while not task.done():
                if kernel.WaitForSingleObject(parent, 0) == 0:
                    return
                await asyncio.sleep(0.05)
            result = await task
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        for fd, decoder in decoders.items():
            tail = line_bufs[fd] + decoder.decode(b'', final=True)
            if tail:
                print(_redact_secret(tail)[0], end='', flush=True)
        code = 'timeout' if result.timed_out else 'nonzero_exit' if result.exit_code != 0 else 'ok'
        print(f'\n\nExit code: {result.exit_code}' + (' [TIMEOUT]' if result.timed_out else ''), flush=True)
        payload.update(code=code, exit_code=result.exit_code, timed_out=result.timed_out,
                       cleanup_complete=result.cleanup_complete, output_complete=result.output_complete,
                       output_truncated=result.stdout_truncated or result.stderr_truncated,
                       stdout=_shell_output(result.stdout, shell), stderr=_shell_output(result.stderr, shell), shell=shell)
        await asyncio.sleep(0.35)  # let the console paint the final output before capture
        image = ImageGrab.grab(window=int(hwnd))
        image.save(request.parent / 'capture.png', format='PNG')
        payload.update(screenshot_captured=True, window_handle=int(hwnd), capture_method='window',
                       scope='真实独立终端当前可见区域；长输出可能已滚出窗口，完整性见输出字段。')
    except Exception as exc:
        payload.update(code='terminal_capture_failed', error=str(exc))
    finally:
        # Atomic completion marker: the parent never reads a half-written result.
        temporary = request.parent / 'result.tmp'
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        temporary.replace(request.parent / 'result.json')
        while kernel.WaitForSingleObject(parent, 200) == 0x00000102:
            await asyncio.sleep(0.1)
        kernel.CloseHandle(parent)


if __name__ == '__main__':
    # Works both in an installed wheel and an editable source checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    asyncio.run(_worker(Path(sys.argv[1])))
