"""后台 shell 任务的底座：真实子进程、有界输出、可取消。

设计约束（来自 WorkBuddy 逆向方案，但按本项目既有边界重写）：

* **真进程，不是假进度。** `run` 工具带 ``run_in_background`` 时在这里真正把
  命令拉起来，立刻把 terminal id 交回模型；进程活过整轮对话，直到自己退出或
  被用户取消。
* **输出硬截 2 MB。** 后台跑 dev server / watch 会持续吐日志，无上限的话内存
  只涨不落；截断后只保留前 2 MB，并在快照里标 ``truncated``。
* **UTF-8 前缀安全解码。** 读取是按字节块来的，块尾经常落在多字节汉字中间。
  直接 ``bytes.decode`` 会把半个汉字炸成 ``�``，所以解码前先回退到完整字符
  边界，下一次从那里接着读。
* **会话归属。** 工具执行时用 ContextVar 带出 ``(项目, session_id)``，后台任务
  按会话分红，切换会话看不到别的会话的任务，关窗时按会话清理。

本模块**不依赖 Qt**，TUI 与桌面端共用。
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from . import background_registry
from .child_env import runtime_environment
from .secret_guard import redact
from .permission.os_sandbox import create_run_job, sandbox_enabled, spawn_restricted_windows
from .process_runtime import _taskkill_argv, kill_process_tree_sync

# 单个任务保留的输出上限（字节）：前 256 KB 固定头部 + 其余 1.75 MB 滚动尾部环形缓冲，
# 既保留启动横幅/监听端口，也始终保留最新运行日志与错误栈。
OUTPUT_LIMIT = 2 * 1024 * 1024
HEAD_LIMIT = 256 * 1024
# 批量终止的总预算：关窗 / 退出时所有任务并发收，最多等这么久。
# 预算耗尽仍存活的**信号已经同步发出**（见 ``_force_kill_async``），只剩"等它
# 真正退出"没做完——那部分交给 Job Object（KILL_ON_JOB_CLOSE）和下次启动对账。
# 所以这里可以收紧到 2 s：关窗时多等的每一秒都是用户能感觉到的卡顿，而杀不杀
# 得掉并不取决于等多久。
KILL_ALL_BUDGET = 2.0
_READ_CHUNK = 65536
# 输出通知的最小间隔：日志刷屏时不要让订阅方跟着刷 1000 次/秒。
_NOTIFY_INTERVAL = 0.05
# 单个会话保留的已结束任务数：超出后淘汰最早的，避免长会话累积。
_MAX_FINISHED = 24
# 已结束任务跨会话的两道总账。上面的单会话上限只管自己那一栏：会话切得多了，
# 每个会话都留一份「最近 24 条已结束任务」（每条最多 OUTPUT_LIMIT）就没人回收了。
_MAX_FINISHED_TOTAL = 64
_FINISHED_OUTPUT_BUDGET = 64 * 1024 * 1024

running = "running"
completed = "completed"
failed = "failed"
killed = "killed"

_SCOPE: ContextVar[tuple[str, str] | None] = ContextVar("codepulse_background_scope", default=None)


class _RestrictedProcess:
    """Expose the suspended Windows launcher to the synchronous task monitor."""

    def __init__(self):
        reader, writer = os.pipe()
        self.stdout = os.fdopen(reader, "rb")
        self._output = os.fdopen(writer, "wb", buffering=0)
        self._lock = threading.Lock()
        self._streams = 2
        self._done = threading.Event()
        self._transport = None
        self._returncode: int | None = None

    def connection_made(self, transport):
        with self._lock:
            self._transport = transport
            self.pid = transport.get_pid()

    def pipe_data_received(self, fd, data):
        with self._lock:
            if not self._output.closed:
                try:
                    self._output.write(data)
                except (OSError, ValueError):
                    pass

    def pipe_connection_lost(self, fd, exc):
        with self._lock:
            self._streams -= 1
            if self._streams <= 0 and not self._output.closed:
                try:
                    self._output.close()
                except (OSError, ValueError):
                    pass

    def process_exited(self):
        with self._lock:
            transport = self._transport
            if transport is not None:
                self._returncode = transport.get_returncode()
                self._transport = None
        if transport is not None:
            transport.close()
        self._done.set()

    def poll(self):
        with self._lock:
            transport = self._transport
            returncode = self._returncode
        if transport is not None:
            return transport.get_returncode()
        return returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("background", timeout)
        return self.poll()

    def kill(self):
        with self._lock:
            transport = self._transport
        if transport is not None:
            transport.kill()


def scope_key(project, session_id) -> tuple[str, str]:
    """把项目与会话归一成后台任务的分组键。"""
    try:
        root = str(Path(project).resolve()) if project else ""
    except (OSError, ValueError):
        root = str(project or "")
    return root, str(session_id or "")


@contextmanager
def background_scope(project, session_id) -> Iterator[None]:
    """在 with 块内把后台任务记到指定会话名下。"""
    token = _SCOPE.set(scope_key(project, session_id))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def current_scope() -> tuple[str, str]:
    return _SCOPE.get() or ("", "")


def complete_prefix_length(data: bytes) -> int:
    """返回末尾完整字符的切点；尾部不完整的多字节序列留给下一块。"""
    limit = min(len(data), 4)
    for back in range(1, limit + 1):
        byte = data[-back]
        if byte < 0x80:
            return len(data)  # ASCII 结尾：没有待续字节
        if byte & 0xC0 == 0x80:
            continue  # 续字节，继续往前找首字节
        needed = 2 if byte & 0xE0 == 0xC0 else 3 if byte & 0xF0 == 0xE0 else 4 if byte & 0xF8 == 0xF0 else 1
        return len(data) if back >= needed else len(data) - back
    return len(data)


def _decode_text(data: bytes) -> str:
    """Decode subprocess bytes as UTF-8 with per-line OEM/locale fallback."""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        import locale

        fallback = "oem" if os.name == "nt" else locale.getpreferredencoding(False)
        out: list[str] = []
        for line in data.splitlines(keepends=True):
            try:
                out.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                out.append(line.decode(fallback, errors="replace"))
        return "".join(out)


def decode_prefix(data: bytes) -> tuple[str, int]:
    """UTF-8 前缀安全解码（非 UTF-8 字节按行回退 OEM/locale），返回 (文本, 已消费字节数)。"""
    if not data:
        return "", 0
    cut = complete_prefix_length(data)
    return _decode_text(data[:cut]), cut


def status_of(exit_code: int | None, interrupted: bool) -> str:
    """状态口径唯一入口：被取消 → killed；0 → completed；其他 → failed。"""
    if interrupted:
        return killed
    if exit_code is None:
        return running
    return completed if exit_code == 0 else failed


def format_duration(started: float, ended: float | None) -> str:
    span = max(0.0, (ended or time.time()) - started)
    total = int(span)
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60}s"
    return f"{total // 3600}h{total % 3600 // 60}m{total % 60}s"


@dataclass(frozen=True)
class TerminalView:
    """一条后台任务的只读投影；UI 只认这个结构，不碰进程对象。"""

    terminal_id: str
    command: str
    cwd: str
    description: str
    status: str
    started_at: float
    ended_at: float | None
    exit_code: int | None
    signal: str
    output_bytes: int
    truncated: bool

    @property
    def title(self) -> str:
        return self.description or self.command

    @property
    def running(self) -> bool:
        return self.status == running

    def duration(self) -> str:
        return format_duration(self.started_at, self.ended_at)


class _TaskOutputProxy:
    """Bytearray-compatible view over a task's head+tail ring buffer."""

    __slots__ = ("_task",)

    def __init__(self, task: "_Task") -> None:
        self._task = task

    def _bytes(self) -> bytes:
        return bytes(self._task.head) + bytes(self._task.tail)

    def extend(self, chunk: bytes | bytearray | memoryview) -> None:
        with self._task.lock:
            self._task.append_output(bytes(chunk))

    def clear(self) -> None:
        with self._task.lock:
            self._task.head.clear()
            self._task.tail.clear()
            self._task.total_bytes = 0
            self._task.truncated = False

    def decode(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        return self._bytes().decode(encoding, errors)

    def __bytes__(self) -> bytes:
        return self._bytes()

    def __len__(self) -> int:
        return len(self._task.head) + len(self._task.tail)

    def __bool__(self) -> bool:
        return bool(self._task.head or self._task.tail)

    def __getitem__(self, item):
        return self._bytes()[item]

    def __contains__(self, item) -> bool:
        return item in self._bytes()

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _TaskOutputProxy):
            return self._bytes() == other._bytes()
        if isinstance(other, (bytes, bytearray)):
            return self._bytes() == bytes(other)
        return NotImplemented


class _Task:
    __slots__ = ("terminal_id", "command", "cwd", "description", "scope", "head", "tail",
                 "total_bytes", "process", "job", "started_at", "ended_at", "exit_code",
                 "signal_name", "interrupted", "truncated", "drained", "notified_at",
                 "lock", "cond")

    def __init__(self, terminal_id: str, command: str, cwd: str, description: str,
                 scope: tuple[str, str]) -> None:
        self.terminal_id = terminal_id
        self.command = command
        self.cwd = cwd
        self.description = description
        self.scope = scope
        self.head = bytearray()
        self.tail = bytearray()
        self.total_bytes = 0
        self.process: subprocess.Popen | None = None
        self.job = None
        self.started_at = time.time()
        self.ended_at: float | None = None
        self.exit_code: int | None = None
        self.signal_name = ""
        self.interrupted = False
        self.truncated = False
        self.drained = threading.Event()
        self.notified_at = 0.0
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)

    @property
    def output(self) -> _TaskOutputProxy:
        return _TaskOutputProxy(self)

    @property
    def buffered_bytes(self) -> int:
        return len(self.head) + len(self.tail)

    @property
    def dropped_bytes(self) -> int:
        return max(0, self.total_bytes - len(self.head) - len(self.tail))

    def append_output(self, chunk: bytes) -> None:
        if not chunk:
            return
        limit = max(0, int(OUTPUT_LIMIT))
        head_cap = min(HEAD_LIMIT, limit // 8) if limit >= 8 else limit
        tail_cap = max(0, limit - head_cap)
        self.total_bytes += len(chunk)
        remaining = chunk
        head_room = head_cap - len(self.head)
        if head_room > 0:
            take = remaining[:head_room]
            self.head += take
            remaining = remaining[len(take):]
        if remaining:
            if tail_cap <= 0:
                self.truncated = True
            else:
                if len(remaining) >= tail_cap:
                    self.tail = bytearray(remaining[-tail_cap:])
                    self.truncated = True
                else:
                    self.tail += remaining
                    overflow = len(self.tail) - tail_cap
                    if overflow > 0:
                        del self.tail[:overflow]
                        self.truncated = True
        self.cond.notify_all()

    def view(self) -> TerminalView:
        with self.lock:
            return TerminalView(
                terminal_id=self.terminal_id,
                command=self.command,
                cwd=self.cwd,
                description=self.description,
                status=status_of(self.exit_code, self.interrupted) if self.ended_at is not None else running,
                started_at=self.started_at,
                ended_at=self.ended_at,
                exit_code=self.exit_code,
                signal=self.signal_name,
                output_bytes=self.total_bytes,
                truncated=self.truncated,
            )


def _terminate(process: subprocess.Popen) -> bool:
    """尽力终止整棵进程树并回收；返回是否确认退出。

    POSIX 侧保留 1.5s 的 SIGTERM 优雅期：后台任务多是常驻服务，得给它
    机会收尾（写日志、关连接）。超时预算与信号策略统一走共享实现。
    """
    return kill_process_tree_sync(process, grace_seconds=1.5)


def _signal_tree(process: subprocess.Popen) -> subprocess.Popen | None:
    """**同步**发出整树终止信号，但不等进程退出。

    这一步刻意不放进后台线程：关窗流程最后会调 ``kill_all``，随后 Qt 事件循环
    返回、解释器开始退出，daemon 线程会被直接掐掉。如果"发信号"也排在线程里，
    最需要它的那一刻（用户点关闭）恰好可能还没轮到它执行，进程就成了孤儿。
    Windows 只同步启动 taskkill，等待交给回收线程，避免逐个等待拖长关窗时间。

    若进程已经退出则跳过发信号，调用方最后用 ``poll()`` 确认退出状态。
    """
    pid = getattr(process, "pid", None)
    if not pid or process.poll() is not None:
        return None
    if os.name == "nt":
        try:
            return subprocess.Popen(
                _taskkill_argv(pid),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=runtime_environment(),
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            logging.getLogger(__name__).debug("taskkill 失败 pid=%s", pid, exc_info=True)
        return None
    try:
        pgid = os.getpgid(pid)
        if pgid == pid and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except (OSError, ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError, PermissionError):
            logging.getLogger(__name__).debug("SIGKILL 失败 pid=%s", pid, exc_info=True)
    return None


def _force_kill_async(process: subprocess.Popen) -> None:
    """预算耗尽后的兜底硬杀：先同步发信号，再异步等回收。

    为什么不能整段扔进线程：``kill_process_tree_sync`` 末尾要
    ``wait(timeout=10)``，遗留 N 个进程就是 N × 10 秒，等于把刚省下来的预算
    又还回去。但"发信号"本身很便宜，而且**必须在调用方返回前完成**——主进程
    可能在下一毫秒就退出，daemon 线程来不及跑。所以拆成两段：信号同步发，
    等待交给后台线程，剩下的由 Job Object 与下次启动对账兜底。
    """
    killer = _signal_tree(process)

    def run() -> None:
        try:
            if killer is not None:
                try:
                    killer.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    killer.kill()
                    killer.wait()
                if process.poll() is not None:
                    return
            kill_process_tree_sync(process, grace_seconds=0, timeout=2.0)
        except (OSError, ValueError, subprocess.SubprocessError):
            logging.getLogger(__name__).debug("兜底硬杀失败 pid=%s", process.pid, exc_info=True)

    threading.Thread(target=run, daemon=True, name="bg-force-kill").start()


class BackgroundTasks:
    """进程内后台任务注册表；线程安全，GUI 线程只读快照。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, _Task] = {}
        self._order: list[str] = []
        self._subscribers: list[Callable[[tuple[str, str]], None]] = []
        self._counter = 0

    # ── 订阅 ──────────────────────────────────────────────────────
    def subscribe(self, callback: Callable[[tuple[str, str]], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)
        return unsubscribe

    def _notify(self, task: _Task, *, force: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if force and task.ended_at is not None:
                self._prune(task.scope)
            if not force and now - task.notified_at < _NOTIFY_INTERVAL:
                return
            task.notified_at = now
            subscribers = list(self._subscribers)
            scope = task.scope
        for callback in subscribers:
            try:
                callback(scope)
            except Exception:  # 订阅方异常不能带死读线程
                logging.getLogger(__name__).debug("background subscriber failed", exc_info=True)

    # ── 生命周期 ──────────────────────────────────────────────────
    def start(self, command: str, *, cwd: str | os.PathLike | None = None,
              argv: list[str] | None = None, executable: str | None = None,
              env: dict[str, str] | None = None, description: str = "",
              scope: tuple[str, str] | None = None) -> TerminalView:
        """拉起重定向到管道的子进程，立即返回视图；输出在后台线程里收集。"""
        work_dir = str(cwd or os.getcwd())
        scope = scope or current_scope()
        options: dict = dict(cwd=work_dir, env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            options["start_new_session"] = True
        require_job = os.name == "nt" and sandbox_enabled()
        job = create_run_job(kill_on_close=True) if require_job else None
        if require_job and job is None:
            raise PermissionError("无法创建 Windows 作业对象，后台命令未启动")
        try:
            if job is not None:
                process = _RestrictedProcess()
                try:
                    launched = spawn_restricted_windows(
                        None, lambda: process, command=command if argv is None else None,
                        argv=argv, executable=executable, cwd=work_dir, env=env, run_job=job,
                    )
                    if launched is None:
                        raise PermissionError("无法创建受限令牌，后台命令未启动")
                except BaseException:
                    process.stdout.close()
                    process._output.close()
                    raise
            else:
                process = (subprocess.Popen(command, shell=True, executable=executable, **options)
                           if argv is None else subprocess.Popen(argv, **options))
        except BaseException:
            if job is not None:
                job.close()
            raise
        task = _Task(self._next_id(), command, work_dir, description, scope)
        task.process = process
        task.job = job
        # 落盘登记：主进程崩溃后内存表就没了，只有磁盘上的 pid 还能被下次
        # 启动对账找到。失败只记日志，不影响任务本身。
        background_registry.record(
            process.pid,
            command=command if argv is None else " ".join(argv),
            started=task.started_at,
        )
        with self._lock:
            self._tasks[task.terminal_id] = task
            self._order.append(task.terminal_id)
            self._prune(scope)
        threading.Thread(target=self._pump, args=(task, process), daemon=True,
                         name=f"bg-read-{task.terminal_id}").start()
        threading.Thread(target=self._await, args=(task, process), daemon=True,
                         name=f"bg-wait-{task.terminal_id}").start()
        # 启动本身就要通知一次：安静的长驻命令可能几十分钟不吐一个字节，
        # 只靠输出事件的话胶囊要等下一次轮询才出现。
        self._notify(task, force=True)
        return task.view()

    def _next_id(self) -> str:
        with self._lock:
            self._counter += 1
            number = self._counter
        return f"term_{number}_{os.urandom(4).hex()}"

    def _prune(self, scope: tuple[str, str]) -> None:
        """淘汰最早的已结束任务。

        本会话只留最近 ``_MAX_FINISHED`` 条；所有会话合计不超过 ``_MAX_FINISHED_TOTAL``
        条、已结束任务攥着的输出不超过 ``_FINISHED_OUTPUT_BUDGET``，超出的从最早的起丢。
        """
        finished = [task for tid in self._order
                    if (task := self._tasks.get(tid)) is not None and task.ended_at is not None]
        same_scope = [task for task in finished if task.scope == scope]
        doomed = {task.terminal_id for task in same_scope[:-_MAX_FINISHED]}
        kept = [task for task in finished if task.terminal_id not in doomed]
        over = len(kept) - _MAX_FINISHED_TOTAL
        if over > 0:
            doomed.update(task.terminal_id for task in kept[:over])
            kept = kept[over:]
        held = sum(task.buffered_bytes for task in kept)
        for task in kept:
            if held <= _FINISHED_OUTPUT_BUDGET:
                break
            held -= task.buffered_bytes
            doomed.add(task.terminal_id)
        for tid in doomed:
            self._order.remove(tid)
            self._tasks.pop(tid, None)

    def _pump(self, task: _Task, process: subprocess.Popen | _RestrictedProcess | None = None) -> None:
        if process is None:
            process = task.process
        stream = getattr(process, "stdout", None)
        if stream is None:
            task.drained.set()
            return
        # read1 只做一次底层读，有多少给多少；`read(n)` 会一直等到 n 字节或 EOF，
        # 长驻命令的日志就永远等不到。也不走 `os.read(fileno)`：管道句柄在别的
        # 线程里被回收时那是 EBADF，这里的 OSError 会被当成"读完了"而静默丢输出。
        read = getattr(stream, "read1", None) or (lambda size: stream.read(size))
        try:
            while True:
                try:
                    chunk = read(_READ_CHUNK)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                with task.lock:
                    task.append_output(chunk)
                self._notify(task)
        finally:
            with task.lock:
                task.drained.set()
                task.cond.notify_all()
            try:
                stream.close()
            except (OSError, ValueError):
                pass
            if isinstance(process, _RestrictedProcess):
                with process._lock:
                    if not process._output.closed:
                        try:
                            process._output.close()
                        except (OSError, ValueError):
                            pass
            with task.lock:
                if task.ended_at is not None and task.job is None:
                    task.process = None
            self._notify(task, force=True)

    def _await(self, task: _Task, process: subprocess.Popen | _RestrictedProcess | None = None) -> None:
        if process is None:
            process = task.process
        if process is None:
            return
        try:
            code = process.wait()
        except (OSError, ValueError):
            code = None
        # 结束时刻取进程真正退出的瞬间；随后的管道排空不能算进耗时。
        ended = time.time()
        # 先让读线程把管道里剩下的字节取完，再落账；否则最后几行会丢。
        task.drained.wait(0.5)
        with task.lock:
            if task.ended_at is None:
                task.ended_at = ended
                task.exit_code = code
                if code is not None and code < 0:
                    task.signal_name = _signal_name(-code)
            task.cond.notify_all()
        background_registry.forget(process.pid)
        with task.lock:
            job = task.job
            task.job = None
            task.process = None
        if job is not None:
            job.close()
        self._notify(task, force=True)

    # ── 查询 ──────────────────────────────────────────────────────
    def get(self, terminal_id: str) -> TerminalView | None:
        with self._lock:
            task = self._tasks.get(terminal_id)
        return task.view() if task is not None else None

    def snapshot(self, scope: tuple[str, str] | None = None) -> list[TerminalView]:
        """按会话取任务列表：运行中的排前面，其余按开始时间倒序。"""
        scope = scope or current_scope()
        with self._lock:
            tasks = [self._tasks[tid] for tid in self._order
                     if (task := self._tasks.get(tid)) is not None and task.scope == scope]
        views = [task.view() for task in tasks]
        views.sort(key=lambda view: (not view.running, -view.started_at))
        return views

    def running_snapshot(self) -> list[TerminalView]:
        """Desktop task center only. Keep session-scoped snapshot() isolated."""
        with self._lock:
            tasks = [task for task in self._tasks.values() if task.ended_at is None]
        return [view for task in tasks if (view := task.view()).running]

    def active_count(self, scope: tuple[str, str] | None = None) -> int:
        return sum(1 for view in self.snapshot(scope) if view.running)

    def has_active_tasks(self) -> bool:
        """检查所有会话是否仍有运行中的后台命令。"""
        with self._lock:
            return any(task.ended_at is None for task in self._tasks.values())

    def output_text(
        self,
        terminal_id: str,
        offset: int = 0,
        *,
        scope: tuple[str, str] | None = None,
    ) -> tuple[str, int]:
        """取 offset 之后的新输出；返回 (文本, 新 offset)，offset 为单调绝对字节偏移且落在字符边界。"""
        effective_scope = scope if scope is not None else _SCOPE.get()
        with self._lock:
            task = self._tasks.get(terminal_id)
        if task is None or (effective_scope is not None and task.scope != effective_scope):
            return "", 0
        with task.lock:
            offset = max(0, offset)
            total = task.total_bytes
            if offset >= total:
                return "", total
            head = bytes(task.head)
            tail = bytes(task.tail)
            final = task.truncated or task.drained.is_set()
        text, next_offset, _skipped, _hits = _slice_redacted_window(
            head, tail, total, offset, max_bytes=None, final=final,
        )
        return text, next_offset

    def read_window(
        self,
        terminal_id: str,
        offset: int = 0,
        *,
        max_bytes: int = 32_768,
        wait_seconds: float = 0.0,
        scope: tuple[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """受会话作用域隔离的增量读取，支持最长 15s 的事件驱动等待与环缓冲跳隙报告。"""
        with self._lock:
            task = self._tasks.get(terminal_id)
        if task is None or (scope is not None and task.scope != scope):
            return None
        offset = max(0, int(offset))
        limit = max(256, int(max_bytes))
        wait = min(15.0, max(0.0, float(wait_seconds)))
        with task.lock:
            if wait > 0 and task.total_bytes <= offset and task.ended_at is None and not task.drained.is_set():
                deadline = time.monotonic() + wait
                while task.total_bytes <= offset and task.ended_at is None and not task.drained.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    task.cond.wait(timeout=remaining)
            head = bytes(task.head)
            tail = bytes(task.tail)
            total = task.total_bytes
            dropped = task.dropped_bytes
            truncated = task.truncated
            final = task.drained.is_set()
            status = status_of(task.exit_code, task.interrupted) if task.ended_at is not None else running
            exit_code = task.exit_code
            sig = task.signal_name
            command = task.command
            cwd = task.cwd
        text, next_offset, skipped, hits = _slice_redacted_window(
            head, tail, total, offset, max_bytes=limit, final=final,
        )
        return {
            "terminal_id": terminal_id,
            "status": status,
            "running": status == running,
            "exit_code": exit_code,
            "signal": sig,
            "command": command,
            "cwd": cwd,
            "output": text,
            "offset": offset,
            "next_offset": next_offset,
            "total_bytes": total,
            "dropped_bytes": dropped,
            "skipped_bytes": skipped,
            "truncated": truncated,
            "has_more": next_offset < total,
            "secrets_redacted": hits,
        }

    def full_output(self, terminal_id: str, *, scope: tuple[str, str] | None = None) -> str:
        effective_scope = scope if scope is not None else _SCOPE.get()
        with self._lock:
            task = self._tasks.get(terminal_id)
        if task is None or (effective_scope is not None and task.scope != effective_scope):
            return ""
        with task.lock:
            data = bytes(task.head) + bytes(task.tail)
            final = task.truncated or task.drained.is_set()
        text = _decode_text(data) if final else decode_prefix(data)[0]
        return redact(text)[0]

    # ── 取消与清理 ────────────────────────────────────────────────
    def cancel_scoped(self, terminal_id: str, *, scope: tuple[str, str] | None = None) -> str:
        """只允许取消指定会话作用域内的后台任务。"""
        with self._lock:
            task = self._tasks.get(terminal_id)
        if task is None or (scope is not None and task.scope != scope):
            return "not_found"
        return self.cancel(terminal_id, scope=scope)

    def cancel(self, terminal_id: str, *, scope: tuple[str, str] | None = None) -> str:
        """返回 cancelled / already_exited / not_found / cancel_failed。"""
        effective_scope = scope if scope is not None else _SCOPE.get()
        with self._lock:
            task = self._tasks.get(terminal_id)
        if task is None or (effective_scope is not None and task.scope != effective_scope):
            return "not_found"
        with task.lock:
            # 进程自己刚好退出的情况必须先判：否则会把它记成"被用户取消"。
            if task.ended_at is not None or (task.process is not None and task.process.poll() is not None):
                return "already_exited"
            task.interrupted = True
            task.signal_name = "SIGTERM"
        return self._terminate_and_wait(task)

    def cancel_async(
        self,
        terminal_id: str,
        on_done: Callable[[str], None] | None = None,
        *,
        scope: tuple[str, str] | None = None,
    ) -> str:
        """非阻塞版 :meth:`cancel`：终止与等待交给后台线程，立刻返回。

        ``cancel`` 要等进程真的退出（最长 2 s；Windows 上 ``taskkill`` 自己还要再花
        几十到几百毫秒），在界面线程上调它，点完取消之后的那几帧就卡在那里。这里
        只在调用线程做廉价的判定（``not_found`` / ``already_exited``），其余原样搬进
        线程；已有一次取消在进行时返回 ``cancelling``，不重复起线程。结束后在工作
        线程里回调 ``on_done(outcome)``，切回调用方自己的线程由调用方负责。
        """
        effective_scope = scope if scope is not None else _SCOPE.get()
        with self._lock:
            task = self._tasks.get(terminal_id)
        if task is None or (effective_scope is not None and task.scope != effective_scope):
            return "not_found"
        with task.lock:
            if task.ended_at is not None or (task.process is not None and task.process.poll() is not None):
                return "already_exited"
            if task.interrupted:
                return "cancelling"
            task.interrupted = True
            task.signal_name = "SIGTERM"

        def run() -> None:
            outcome = self._terminate_and_wait(task)
            if on_done is not None:
                try:
                    on_done(outcome)
                except Exception:  # noqa: BLE001 - 回调异常不能带死收尾线程
                    logging.getLogger(__name__).debug("cancel_async 回调失败", exc_info=True)

        threading.Thread(target=run, daemon=True, name=f"bg-cancel-{terminal_id}").start()
        return "cancelling"

    def _terminate_and_wait(self, task: _Task) -> str:
        """``task.interrupted`` 已置位之后的部分：发终止信号、等退出、落账。"""
        process = task.process
        with task.lock:
            job = task.job
            task.job = None
        terminated = False
        if job is not None:
            try:
                terminated = bool(job.terminate())
            finally:
                job.close()
        if process is not None and not terminated:
            terminated = _terminate(process)
        elif process is not None and process.poll() is None:
            _terminate(process)
        if not terminated or process is None:
            with task.lock:
                if task.ended_at is None:
                    task.interrupted = False
                    task.signal_name = ""
            return "cancel_failed"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and process.poll() is None:
            time.sleep(0.02)
        code = process.poll()
        if code is not None:
            background_registry.forget(process.pid)
            with task.lock:
                if task.ended_at is None:
                    task.ended_at = time.time()
                    task.exit_code = code
                    if code < 0:
                        task.signal_name = _signal_name(-code)
                if task.drained.is_set() and task.job is None:
                    task.process = None
                task.cond.notify_all()
        else:
            # 2s 内进程未退出：不提前落账以免成为孤儿，改为异步按进程树强杀。
            _force_kill_async(process)
        self._notify(task, force=True)
        return "cancelled"

    def kill_scope(self, scope: tuple[str, str] | None = None,
                   *, budget: float = KILL_ALL_BUDGET) -> int:
        """关会话 / 关窗口：把该会话还在跑的任务全部终止。"""
        scope = scope or current_scope()
        with self._lock:
            targets = [task.terminal_id for task in self._tasks.values()
                       if task.scope == scope and task.ended_at is None]
        return self._terminate_many(targets, budget=budget)

    def kill_all(self, *, budget: float = KILL_ALL_BUDGET) -> int:
        """终止**所有会话**的后台任务（窗口关闭 / 应用退出）。

        并发终止并受 ``budget`` 总预算约束：串行时每个任务都要等自己的宽限期，
        N 个任务就是 N 倍关窗时间。预算耗尽仍未退出的不再等——调用方后面还有
        Job Object 和下次启动对账，不该为"杀干净"把关窗卡住。
        """
        with self._lock:
            targets = [task.terminal_id for task in self._tasks.values() if task.ended_at is None]
        return self._terminate_many(targets, budget=budget)

    def _terminate_many(self, targets: list[str], *, budget: float) -> int:
        """并发终止一批任务，总耗时不超过 ``budget`` 秒；返回已收掉的数量。"""
        deadline = time.monotonic() + max(0.0, budget)
        settled = 0
        pending: list[tuple[_Task, subprocess.Popen]] = []
        for tid in targets:
            with self._lock:
                task = self._tasks.get(tid)
            if task is None:
                continue
            process = task.process
            with task.lock:
                if task.ended_at is not None or (process is not None and process.poll() is not None):
                    settled += 1  # 已经退出，按已收掉计（与 cancel 的 already_exited 一致）
                    continue
                if process is None:
                    continue
                task.interrupted = True
                task.signal_name = "SIGTERM"
            pending.append((task, process))
        if not pending:
            return settled

        # 已绑定 Job 的 Windows 进程整组终止，不必再为每个任务启动 taskkill。
        # 持有任务锁，避免等待线程在 terminate 与 close 之间回收同一句柄。
        for task, process in pending:
            with task.lock:
                if task.job is not None and task.job.terminate():
                    task.job.close()
                    task.job = None
                    continue
            threading.Thread(target=_terminate, args=(process,), daemon=True,
                             name=f"bg-kill-{task.terminal_id}").start()

        def wait_until(limit: float) -> None:
            while any(p.poll() is None for _, p in pending):
                remaining = limit - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.02, remaining))

        # 在同一预算内给兜底信号留出确认时间，最后一次轮询决定实际退出数。
        wait_until(deadline - min(0.2, max(0.0, budget) / 4))
        for _, process in pending:
            if process.poll() is None:
                _force_kill_async(process)
        wait_until(deadline)
        for task, process in pending:
            code = process.poll()
            if code is None:
                # 真正存活的任务继续交给 _await 跟踪，后续清理仍可重试。
                with task.lock:
                    if task.ended_at is None:
                        task.interrupted = False
                        task.signal_name = ""
                continue
            settled += 1
            # 确认退出就立刻摘掉落盘记录：否则关窗后磁盘上会留一批
            # 指向已死 pid 的条目，只能等下次启动对账清理。
            background_registry.forget(process.pid)
            with task.lock:
                job = task.job
                task.job = None
                if task.ended_at is None:
                    task.ended_at = time.time()
                    task.exit_code = code
                    if code < 0:
                        task.signal_name = _signal_name(-code)
                if task.drained.is_set():
                    task.process = None
            if job is not None:
                job.close()
            self._notify(task, force=True)
        return settled

    def clear(self) -> None:
        """测试用：终止全部并清空登记。"""
        self.kill_all()
        with self._lock:
            self._tasks.clear()
            self._order.clear()
            self._subscribers.clear()


def _utf8_window_start(data: bytes, start: int, end: int, *, trimmed: bool) -> int:
    """Skip a split character, never an initial OEM byte at the true stream origin."""
    if start >= end or not 0x80 <= data[start] <= 0xBF:
        return start
    lead = start
    while lead > 0 and start - lead < 3 and 0x80 <= data[lead] <= 0xBF:
        lead -= 1
    stop = start
    while stop < min(end, start + 3) and 0x80 <= data[stop] <= 0xBF:
        stop += 1
    if lead == 0 and trimmed and 0x80 <= data[0] <= 0xBF:
        # The ring buffer already discarded the lead byte. Check the remaining line.
        line_end = data.find(b'\n', stop, end)
        sample = data[stop:line_end if line_end >= 0 else end]
        sample = sample[:complete_prefix_length(sample)]
    else:
        sample = data[lead:stop]
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return start
    return stop


def _redact_segment(context_bytes: bytes, rel_start: int, rel_end: int, *,
                    final: bool, trimmed: bool = False) -> tuple[str, int, int]:
    """Offsets include skipped prefix bytes. Keep redaction context before the requested slice."""
    original_start = rel_start
    head = _utf8_window_start(context_bytes, 0, rel_end, trimmed=trimmed)
    rel_start = _utf8_window_start(context_bytes, rel_start, rel_end, trimmed=trimmed)
    window = context_bytes[head:rel_end]
    if final and rel_end == len(context_bytes):
        end_cut = len(window)
        full_text = _decode_text(window)
    else:
        full_text, end_cut = decode_prefix(window)
    end_cut += head
    if end_cut < rel_start:
        return "", 0, 0
    masked, hits = redact(full_text)
    consumed = max(0, end_cut - original_start)
    if rel_start == head:
        return masked, consumed, hits
    if not hits:
        return _decode_text(context_bytes[rel_start:end_cut]), consumed, 0
    prefix = redact(_decode_text(context_bytes[head:rel_start]))[0]
    return masked[len(os.path.commonprefix([prefix, masked])):], consumed, hits


def _slice_redacted_window(
    head: bytes,
    tail: bytes,
    total_bytes: int,
    offset: int,
    *,
    max_bytes: int | None,
    final: bool,
) -> tuple[str, int, int, int]:
    """Return ``(text, next_offset, skipped_bytes, redact_hits)`` over head + rolling tail."""
    if offset >= total_bytes:
        return "", total_bytes, 0, 0
    head_len = len(head)
    tail_len = len(tail)
    tail_start = total_bytes - tail_len
    dropped = max(0, tail_start - head_len)

    if dropped == 0:
        combined = head + tail
        end = len(combined) if max_bytes is None else min(len(combined), offset + max_bytes)
        text, consumed, hits = _redact_segment(combined, offset, end, final=final)
        return text, offset + consumed, 0, hits

    if offset < head_len:
        end = head_len if max_bytes is None else min(head_len, offset + max_bytes)
        text, consumed, hits = _redact_segment(head, offset, end, final=False)
        next_off = offset + consumed
        skipped = 0
        if end == head_len:
            skipped = tail_start - next_off
            next_off = tail_start
        return text, next_off, skipped, hits

    skipped = 0
    effective = offset
    if effective < tail_start:
        skipped = tail_start - effective
        effective = tail_start
    rel_start = effective - tail_start
    rel_end = tail_len if max_bytes is None else min(tail_len, rel_start + max_bytes)
    text, consumed, hits = _redact_segment(tail, rel_start, rel_end, final=final, trimmed=True)
    return text, effective + consumed, skipped, hits


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


_HUB = BackgroundTasks()


def background_hub() -> BackgroundTasks:
    return _HUB
