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
from collections.abc import Callable

from .process_guard import check_process_command

OUTPUT_DRAIN_SECONDS = 0.25
CLEANUP_SECONDS = 5.0
_pending_cleanup: set[asyncio.Task] = set()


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


async def _stop(transport, protocol) -> bool:
    """Kill a still-running foreground tree, then reap it within a bound."""
    complete = True
    try:
        if transport.get_returncode() is None:
            if os.name == 'nt':
                try:
                    killer = await asyncio.create_subprocess_exec(
                        'taskkill', '/PID', str(transport.get_pid()), '/T', '/F',
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    try:
                        await asyncio.wait_for(killer.wait(), CLEANUP_SECONDS)
                    except TimeoutError:
                        killer.kill()
                        await killer.wait()
                        complete = False
                    if killer.returncode != 0 and transport.get_returncode() is None:
                        complete = False
                except OSError:
                    complete = False
            else:
                try:
                    os.killpg(transport.get_pid(), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if transport.get_returncode() is None:
                try:
                    transport.kill()
                except ProcessLookupError:
                    pass
        try:
            await asyncio.wait_for(asyncio.shield(protocol.exited), CLEANUP_SECONDS)
        except TimeoutError:
            complete = False
    finally:
        _close(transport)
    return complete


async def _stop_spawn(spawn) -> bool:
    try:
        transport, protocol = await asyncio.wait_for(asyncio.shield(spawn), CLEANUP_SECONDS)
    except TimeoutError:
        # Keep ownership even if OS process creation finishes after cancellation.
        def late_cleanup(done):
            if done.cancelled() or done.exception() is not None:
                return
            _own_cleanup(asyncio.create_task(_stop(*done.result())))
        spawn.add_done_callback(late_cleanup)
        return False
    except OSError:
        return True
    return await _stop(transport, protocol)


async def run_process(*, command: str | None = None, argv: list[str] | None = None,
                      executable: str | None = None, cwd: str | None = None,
                      env: dict[str, str] | None = None, stdin: bytes | None = None,
                      timeout: float, output_limit: int,
                      on_output: Callable[[int, bytes], None] | None = None) -> ProcessResult:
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
    spawn = asyncio.ensure_future(
        loop.subprocess_shell(lambda: protocol, command, executable=executable, **options)
        if command is not None else loop.subprocess_exec(lambda: protocol, *argv, **options))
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
            # The exit callback and deadline can become ready in the same loop
            # turn. A captured exit code outranks the deadline: `process_exited`
            # can run before `spawn` hands back the transport, so a missing
            # transport (or a not-yet-reaped returncode) is not proof of a hang.
            # Declaring a timeout here would ship a result that says "exit_code
            # 0" and "timed out" at once, and callers report that as a failed
            # command with a scary kill notice.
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
                cleanup_complete = await _stop_spawn(spawn)
        if not timed_out:
            try:
                await asyncio.wait_for(asyncio.shield(protocol.drained), OUTPUT_DRAIN_SECONDS)
                output_complete = not protocol.pipe_error
            except TimeoutError:
                pass
        else:
            output_complete = protocol.drained.done() and not protocol.pipe_error
    except asyncio.CancelledError:
        cleanup = _own_cleanup(asyncio.create_task(_stop_spawn(spawn)))
        # Repeated user cancellation must not cancel the tree cleanup itself.
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()
        raise
    finally:
        if transport is not None:
            _close(transport)
    return ProcessResult(bytes(protocol.buffers[1]), bytes(protocol.buffers[2]),
                         protocol.exited.result() if protocol.exited.done() else None,
                         timed_out, output_complete, protocol.truncated[1],
                         protocol.truncated[2], cleanup_complete)
