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
import sys
import threading
import time

from ..child_env import filtered_environment
from .base import Result

MAX_PACKET_BYTES = 8 * 1024 * 1024


def _kill(process):
    if process is not None and process.poll() is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass


def _stop(process):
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
                stream.close()


class _Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = False
        self.process = None

    def attach(self, process):
        with self.lock:
            self.process = process
            if self.cancelled:
                _kill(process)
                raise InterruptedError('search cancelled')

    def cancel(self):
        with self.lock:
            self.cancelled = True
            _kill(self.process)


class _Worker:
    def __init__(self):
        self.process = None
        self.busy = True
        self.last_used = time.monotonic()


class SearchPool:
    def __init__(self, *, capacity=2, idle_seconds=30.):
        self.capacity, self.idle_seconds = capacity, idle_seconds
        self.workers = []
        self.condition = threading.Condition()
        self.closed = False
        self.reaper = threading.Thread(target=self._reap, daemon=True, name='codepulse-search-idle')
        self.reaper.start()

    def _lease(self, job):
        with self.condition:
            while not self.closed and not job.cancelled:
                for worker in self.workers:
                    if not worker.busy:
                        worker.busy = True
                        return worker
                if len(self.workers) < self.capacity:
                    worker = _Worker()
                    self.workers.append(worker)
                    return worker
                self.condition.wait(.1)
        raise InterruptedError('search pool closed or request cancelled')

    def _run(self, job, payload):
        worker = None
        healthy = False
        try:
            encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8') + b'\n'
            if len(encoded) > MAX_PACKET_BYTES:
                return Result('搜索文件清单过大，请缩小搜索范围。', True, 'size_limit')
            worker = self._lease(job)
            if worker.process is not None and worker.process.poll() is not None:
                _stop(worker.process)
                worker.process = None
            if worker.process is None:
                # Publish the handle to the job immediately after creation;
                # cancellation during Popen is remembered and kills it here.
                worker.process = subprocess.Popen(
                    [sys.executable, '-m', 'codepulse.tool._grep_worker', '--serve'],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=filtered_environment(),
                    **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}),
                )
            job.attach(worker.process)
            if self.closed:
                raise InterruptedError('search pool closed')
            worker.process.stdin.write(encoded)
            worker.process.stdin.flush()
            raw = worker.process.stdout.readline(MAX_PACKET_BYTES + 1)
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

    async def execute(self, args, files):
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

    def _reap(self):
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
                    self.condition.wait(min(self.idle_seconds, 1.))
            for worker in expired:
                _stop(worker.process)

    def close(self):
        with self.condition:
            self.closed = True
            workers, self.workers = self.workers, []
            self.condition.notify_all()
        for worker in workers:
            _stop(worker.process)


_pool = None
_pool_lock = threading.Lock()


def search_pool():
    global _pool
    with _pool_lock:
        if _pool is None or _pool.closed:
            _pool = SearchPool()
            atexit.register(_pool.close)
        return _pool
