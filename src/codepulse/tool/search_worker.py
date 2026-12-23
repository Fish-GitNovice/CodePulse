"""Small reusable subprocess pool, independent of asyncio loop lifetime.

Each process handles one JSON-lines request at a time. Cancellation kills the
owning process, so a pathological Python regex cannot survive its tool call.
"""
from __future__ import annotations

import atexit
import asyncio
import json
import os
import subprocess
import threading
import time
from typing import Any

from ..child_env import filtered_environment
from ..worker_launch import worker_argv
from .base import Result

MAX_PACKET_BYTES = 8 * 1024 * 1024


def _kill(process: subprocess.Popen[Any] | None) -> None:
    if process is not None and process.poll() is None:
        try:
            process.kill()
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _stop(process: subprocess.Popen[Any] | None) -> None:
    # 搜索 worker 是无子进程的裸 python 进程，kill() 足够，不需要
    # kill_process_tree_sync 的 taskkill/进程组开销（那会为清理多起一个进程）。
    if process is None:
        return
    _kill(process)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _kill(process)
    finally:
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, RuntimeError, ValueError):
                    pass


class _Job:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cancelled = False
        self.process: subprocess.Popen[Any] | None = None

    def attach(self, process: subprocess.Popen[Any]) -> None:
        with self.lock:
            self.process = process
            if self.cancelled:
                _kill(process)
                raise InterruptedError('search cancelled')

    def cancel(self) -> None:
        with self.lock:
            self.cancelled = True
            _kill(self.process)


class _Worker:
    def __init__(self) -> None:
        self.process: subprocess.Popen[Any] | None = None
        self.busy = True
        self.last_used = time.monotonic()


class SearchPool:
    def __init__(self, *, capacity: int | None = None, idle_seconds: float = 30.) -> None:
        self.capacity = min(4, max(2, os.cpu_count() or 2)) if capacity is None else capacity
        self.idle_seconds = idle_seconds
        self.workers: list[_Worker] = []
        self.condition = threading.Condition()
        self.closed = False
        self.reaper = threading.Thread(target=self._reap, daemon=True, name='codepulse-search-idle')
        self.reaper.start()

    def _lease(self, job: _Job) -> _Worker:
        with self.condition:
            while not self.closed and not job.cancelled:
                for worker in self.workers:
                    if not worker.busy:
                        worker.busy = True
                        return worker
                if len(self.workers) < self.capacity:
                    worker = _Worker()
                    self.workers.append(worker)
                    self.condition.notify_all()
                    return worker
                self.condition.wait(.1)
        raise InterruptedError('search pool closed or request cancelled')

    @staticmethod
    def _spawn_process() -> subprocess.Popen[Any]:
        extra: dict[str, Any] = ({'creationflags': subprocess.CREATE_NO_WINDOW}
                                 if os.name == 'nt' else {})
        return subprocess.Popen(
            worker_argv('codepulse.tool._grep_worker', '--serve'),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=filtered_environment(internal_worker=True), **extra,
        )

    def warm(self) -> None:
        """Start one idle worker early so directory listing can overlap cold Python startup."""
        with self.condition:
            if self.closed or self.workers:
                return
            worker = _Worker()
            self.workers.append(worker)
        process: subprocess.Popen[Any] | None = None
        ready = False
        try:
            process = self._spawn_process()
            with self.condition:
                if not self.closed:
                    worker.process = process
                    worker.busy = False
                    worker.last_used = time.monotonic()
                    ready = True
                    self.condition.notify_all()
        except OSError:
            pass
        finally:
            if not ready:
                with self.condition:
                    if worker in self.workers:
                        self.workers.remove(worker)
                    self.condition.notify_all()
                _stop(process)

    def _run(self, job: _Job, payload: dict[str, Any]) -> Result:
        worker = None
        healthy = False
        try:
            encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8') + b'\n'
            if len(encoded) > MAX_PACKET_BYTES:
                return Result('搜索文件清单过大，请缩小搜索范围。', True, 'size_limit')
            worker = self._lease(job)
            process = worker.process
            if process is not None and process.poll() is not None:
                _stop(process)
                process = None
            if process is None:
                # Publish the handle to the job immediately after creation;
                # cancellation during Popen is remembered and kills it here.
                process = self._spawn_process()
                worker.process = process
            job.attach(process)
            if self.closed:
                raise InterruptedError('search pool closed')
            if process.stdin is None or process.stdout is None:
                # 构造时 stdin/stdout 都是 PIPE，运行时不可达；写这条守卫让类型收窄。
                raise ValueError('search worker pipes unavailable')
            process.stdin.write(encoded)
            process.stdin.flush()
            raw = process.stdout.readline(MAX_PACKET_BYTES + 1)
            if not raw.endswith(b'\n') or len(raw) > MAX_PACKET_BYTES:
                raise ValueError('invalid search worker response')
            result = Result(**json.loads(raw))
            healthy = True
            return result
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            return Result('搜索进程异常退出或响应无效，请重试。', True, 'search_error')
        finally:
            if worker is not None:
                # Detach before offering the worker to another caller: a late
                # cancellation must never terminate the next caller's search.
                with self.condition:
                    with job.lock:
                        healthy = healthy and not job.cancelled and not self.closed
                        job.process = None
                    if not healthy:
                        if worker in self.workers:
                            self.workers.remove(worker)
                    else:
                        worker.busy = False
                        worker.last_used = time.monotonic()
                    self.condition.notify_all()
                if not healthy:
                    _stop(worker.process)

    async def execute(self, args: dict[str, Any], files: list[str]) -> Result:
        job = _Job()
        task = asyncio.create_task(asyncio.to_thread(self._run, job, {'args': args, 'files': files}))
        # A caller can be cancelled while its thread is still acquiring a slot.
        # That thread observes job.cancelled before starting any later search.
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            job.cancel()
            raise

    def _reap(self) -> None:
        while True:
            with self.condition:
                if self.closed:
                    return
                now = time.monotonic()
                expired = [w for w in self.workers if not w.busy and now - w.last_used >= self.idle_seconds]
                for worker in expired:
                    self.workers.remove(worker)
                self.condition.notify_all()
                if not expired:
                    if not self.workers:
                        self.condition.wait()
                    else:
                        self.condition.wait(min(self.idle_seconds, 1.))
            for worker in expired:
                _stop(worker.process)

    def close(self) -> None:
        with self.condition:
            self.closed = True
            idle = [w for w in self.workers if not w.busy]
            busy = [w for w in self.workers if w.busy]
            self.workers = [w for w in self.workers if w.busy]
            self.condition.notify_all()
        for worker in idle:
            _stop(worker.process)
        # Only terminate busy worker processes here; their owning _run() thread closes
        # pipes in finally so BufferedReader/BufferedWriter never sees a reentrant close().
        for worker in busy:
            _kill(worker.process)


_pool: SearchPool | None = None
_pool_lock = threading.Lock()


def search_pool() -> SearchPool:
    global _pool
    with _pool_lock:
        if _pool is None or _pool.closed:
            _pool = SearchPool()
            atexit.register(_pool.close)
        return _pool
