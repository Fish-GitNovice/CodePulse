"""Bounded subprocess capture with independent process-exit and pipe lifetimes.

Only public asyncio transport/protocol APIs are used. Descendants may inherit
stdout after the launching shell exits; that is incomplete output, not a timeout.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
import signal
import subprocess
import time
from collections.abc import Callable

from .child_env import runtime_environment
from .permission.os_sandbox import (
    create_run_job,
    sandbox_enabled,
    spawn_restricted_windows,
)
from .process_guard import check_process_command

OUTPUT_DRAIN_SECONDS = 0.25
CLEANUP_SECONDS = 5.0
_pending_cleanup: set[asyncio.Task] = set()


def _taskkill_argv(pid: int) -> list[str]:
    root = os.environ.get("SystemRoot", r"C:\Windows")
    if not os.path.isabs(root) or not isinstance(pid, int) or pid <= 0:
        raise OSError("无法确定系统进程清理程序或目标进程")
    return [os.path.join(root, "System32", "taskkill.exe"), "/PID", str(pid), "/T", "/F"]


async def _terminate_windows_tree(pid: int, timeout: float, env: dict[str, str] | None) -> bool:
    """Bound both waits, leaving the caller responsible for the parent fallback."""
    try:
        killer = await asyncio.create_subprocess_exec(
            *_taskkill_argv(pid), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env=env if env is not None else runtime_environment(),
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            return await asyncio.wait_for(killer.wait(), timeout) == 0
        except TimeoutError:
            try:
                killer.kill()
                await asyncio.wait_for(killer.wait(), timeout)
            except (OSError, TimeoutError):
                pass
            return False
    except OSError:
        return False


def kill_process_tree_sync(process: subprocess.Popen, *, timeout: float = 10.0,
                           grace_seconds: float = 0.0,
                           killer_env: dict[str, str] | None = None) -> bool:
    """终止一棵同步（subprocess.Popen）进程树并回收。

    Windows 用 taskkill /T /F；POSIX 先对进程组 SIGTERM 并留 `grace_seconds`
    优雅期（后台常驻服务要机会收尾），再 SIGKILL。所有等待都有界，返回是否
    确认整树退出。此前 taskkill+killpg+wait 的组合在 automation/background/
    document_layout 各写一份，POSIX 侧有的忘了优雅期、有的收尾不等回收——
    统一到这份，按参数取回各自原本的语义。
    （伪终端 winpty 的 Process 不是 Popen 接口，终端关闭走自己的 close(force)。）
    """
    if process.poll() is not None:
        return True
    complete = True
    if os.name == 'nt':
        try:
            result = subprocess.run(
                _taskkill_argv(process.pid), capture_output=True, timeout=timeout,
                env=killer_env if killer_env is not None else runtime_environment(),
                creationflags=subprocess.CREATE_NO_WINDOW)
            complete = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            complete = False
    else:
        try:
            pgid = os.getpgid(process.pid)
            sig = signal.SIGTERM if grace_seconds > 0 else signal.SIGKILL
            if pgid == process.pid and pgid != os.getpgrp():
                os.killpg(pgid, sig)
            else:
                os.kill(process.pid, sig)
        except (OSError, ProcessLookupError, PermissionError):
            pass
        if grace_seconds > 0:
            deadline = time.monotonic() + grace_seconds
            while time.monotonic() < deadline and process.poll() is None:
                time.sleep(0.02)
        if process.poll() is None:
            try:
                pgid = os.getpgid(process.pid)
                if pgid == process.pid and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    os.kill(process.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError, PermissionError):
                pass
    if process.poll() is None:
        try:
            process.kill()
        except (OSError, ProcessLookupError, subprocess.SubprocessError):
            pass
    try:
        process.wait(timeout=timeout)
        return complete
    except subprocess.TimeoutExpired:
        return False


def _own_cleanup(task):
    _pending_cleanup.add(task)
    def finished(done):
        _pending_cleanup.discard(done)
        if not done.cancelled() and done.exception() is not None:
            logging.getLogger(__name__).error('Subprocess cleanup failed', exc_info=done.exception())
    task.add_done_callback(finished)
    return task


@dataclass(frozen=True)
class ProcessResult:
    stdout: bytes
    stderr: bytes
    exit_code: int | None
    timed_out: bool
    output_complete: bool
    stdout_truncated: bool
    stderr_truncated: bool
    cleanup_complete: bool = True


class _Capture(asyncio.SubprocessProtocol):
    def __init__(self, limit: int, stdin: bytes | None, on_output: Callable[[int, bytes], None] | None = None):
        loop = asyncio.get_running_loop()
        self.exited = loop.create_future()
        self.drained = loop.create_future()
        self.buffers = {1: bytearray(), 2: bytearray()}
        self.truncated = {1: False, 2: False}
        self.open_pipes = {1, 2}
        self.pipe_error = False
        self.limit = limit
        self.stdin = stdin
        self.on_output = on_output

    def connection_made(self, transport):
        self.transport = transport
        pipe = transport.get_pipe_transport(0)
        if pipe is not None:
            if self.stdin:
                pipe.write(self.stdin)
            pipe.close()

    def should_drop(self, fd: int) -> bool:
        return fd in self.buffers and self.truncated[fd]

    def pipe_data_received(self, fd, data):
        if fd not in self.buffers:
            return
        buffer = self.buffers[fd]
        available = max(0, self.limit - len(buffer))
        buffer.extend(data[:available])
        self.truncated[fd] |= len(data) > available
        if self.on_output is not None and available:
            self.on_output(fd, data[:available])

    def pipe_connection_lost(self, fd, exc):
        if fd in self.buffers:
            self.pipe_error |= exc is not None
            self.open_pipes.discard(fd)
            if not self.open_pipes and not self.drained.done():
                self.drained.set_result(None)

    def process_exited(self):
        if not self.exited.done():
            self.exited.set_result(self.transport.get_returncode())


def _close(transport):
    for fd in (0, 1, 2):
        pipe = transport.get_pipe_transport(fd)
        if pipe is not None:
            if fd == 0:
                pipe.abort()
            else:
                pipe.close()
    transport.close()


async def kill_process_tree(process, *, timeout: float = CLEANUP_SECONDS,
                            killer_env: dict[str, str] | None = None) -> bool:
    """终止一棵 asyncio 子进程树并回收：Windows 用 taskkill /T /F，POSIX 杀进程组。

    工具/钩子/终端/MCP 此前各持一份拷贝，超时与兜底各不相同——有的
    killer.wait() 无界（清理可能被挂死的 taskkill 拖住），有的 killer 超时后
    不杀 killer（残留一枚 taskkill 进程）。统一为：killer 有界等待、超时先杀
    killer、主进程未退补一次 kill()、回收等待有界。返回是否确认整树退出。
    """
    complete = True
    pid = getattr(process, 'pid', None)
    if getattr(process, 'returncode', None) is None:
        if os.name == 'nt':
            complete = await _terminate_windows_tree(pid, timeout, killer_env)
        else:
            # 非进程组长（没 start_new_session）时 killpg 找不到组，落到 kill()。
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        if getattr(process, 'returncode', None) is None:
            try:
                process.kill()
            except (ProcessLookupError, PermissionError, OSError):
                pass
    try:
        await asyncio.wait_for(process.wait(), timeout)
    except TimeoutError:
        complete = False
    except (ProcessLookupError, OSError):
        pass
    return complete


async def _stop(transport, protocol, *, job_terminated: bool = False) -> bool:
    """Kill a still-running foreground tree, then reap it within a bound."""
    complete = True
    try:
        # Job termination covers all descendants. The exit notification may
        # still be queued, so don't issue a second kill against a stale PID.
        if not job_terminated and transport.get_returncode() is None:
            if os.name == 'nt':
                complete = await _terminate_windows_tree(transport.get_pid(), CLEANUP_SECONDS, None)
            else:
                try:
                    os.killpg(transport.get_pid(), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    complete = False
            if transport.get_returncode() is None:
                try:
                    transport.kill()
                except ProcessLookupError:
                    pass
                except OSError:
                    complete = False
        try:
            await asyncio.wait_for(asyncio.shield(protocol.exited), CLEANUP_SECONDS)
        except TimeoutError:
            complete = False
    finally:
        _close(transport)
    return complete


async def _stop_spawn(spawn, run_job=None) -> bool:
    job_terminated = bool(run_job is not None and run_job.assigned and run_job.terminate(1))
    try:
        transport, protocol = await asyncio.wait_for(asyncio.shield(spawn), CLEANUP_SECONDS)
    except TimeoutError:
        # Keep ownership even if OS process creation finishes after cancellation.
        def late_cleanup(done):
            if done.cancelled() or done.exception() is not None:
                return
            _own_cleanup(asyncio.create_task(_stop(*done.result(), job_terminated=job_terminated)))
        spawn.add_done_callback(late_cleanup)
        return False
    except OSError:
        return True
    return await _stop(transport, protocol, job_terminated=job_terminated)


async def _spawn_command(*, loop, protocol, command, argv, executable, stdin, run_job, options):
    if run_job is not None:
        restricted = spawn_restricted_windows(
            loop, lambda: protocol, command=command, argv=argv, executable=executable,
            cwd=options["cwd"], env=options["env"], stdin=stdin, run_job=run_job,
        )
        if restricted is None:
            raise PermissionError("无法创建受限令牌，命令未启动")
        return restricted
    if command is not None:
        return await loop.subprocess_shell(lambda: protocol, command, executable=executable, **options)
    return await loop.subprocess_exec(lambda: protocol, *argv, **options)


async def run_process(*, command: str | None = None, argv: list[str] | None = None,
                      executable: str | None = None, cwd: str | None = None,
                      env: dict[str, str] | None = None, stdin: bytes | None = None,
                      timeout: float, output_limit: int,
                      on_output: Callable[[int, bytes], None] | None = None,
                      sandbox_job: bool = True) -> ProcessResult:
    """Run one shell or argv invocation; timeout includes process creation.

    A completed launcher is never killed just because its descendants hold pipes.
    Callers must verify a background service separately and redirect its logs.
    """
    if (command is None) == (argv is None):
        raise ValueError('Provide exactly one of command or argv')
    # This invariant applies to run, skill tools and hooks, including full-access
    # permission mode. Do it before any OS process is created.
    check_process_command(command if command is not None else ' '.join(argv))
    loop = asyncio.get_running_loop()
    protocol = _Capture(output_limit, stdin, on_output)
    options = dict(cwd=cwd, env=env, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    options.update({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt'
                   else {'start_new_session': True})
    require_job = sandbox_job and os.name == 'nt' and sandbox_enabled()
    run_job = create_run_job() if require_job else None
    if require_job and run_job is None:
        raise PermissionError("无法创建 Windows 作业对象，命令未启动")
    spawn = asyncio.ensure_future(_spawn_command(
        loop=loop, protocol=protocol, command=command, argv=argv, executable=executable,
        stdin=stdin, run_job=run_job, options=options,
    ))
    transport = None
    timed_out = False
    cleanup_complete = True
    output_complete = False
    try:
        try:
            async with asyncio.timeout(timeout):
                transport, _ = await asyncio.shield(spawn)
                await asyncio.shield(protocol.exited)
        except TimeoutError:
            exited = protocol.exited.done() and protocol.exited.result() is not None
            if exited:
                if transport is None:
                    # Recover it only so the pipes get closed below.
                    try:
                        transport, _ = await asyncio.wait_for(asyncio.shield(spawn), CLEANUP_SECONDS)
                    except TimeoutError:
                        pass
            elif transport is None or transport.get_returncode() is None:
                timed_out = True
                cleanup_complete = await _stop_spawn(spawn, run_job)
        if not timed_out:
            try:
                await asyncio.wait_for(asyncio.shield(protocol.drained), OUTPUT_DRAIN_SECONDS)
                output_complete = not protocol.pipe_error
            except TimeoutError:
                pass
        else:
            output_complete = protocol.drained.done() and not protocol.pipe_error
    except asyncio.CancelledError:
        cleanup = _own_cleanup(asyncio.create_task(_stop_spawn(spawn, run_job)))
        # Repeated user cancellation must not cancel the tree cleanup itself.
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()
        raise
    finally:
        if run_job is not None:
            run_job.close()
        if transport is not None:
            _close(transport)
    return ProcessResult(bytes(protocol.buffers[1]), bytes(protocol.buffers[2]),
                         protocol.exited.result() if protocol.exited.done() else None,
                         timed_out, output_complete, protocol.truncated[1],
                         protocol.truncated[2], cleanup_complete)
