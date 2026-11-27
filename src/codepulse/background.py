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
from typing import Callable, Iterator

# 单个任务保留的输出上限（字节）。与 WorkBuddy 的 clampOutputBytes 一致。
OUTPUT_LIMIT = 2 * 1024 * 1024
_READ_CHUNK = 65536
# 输出通知的最小间隔：日志刷屏时不要让订阅方跟着刷 1000 次/秒。
_NOTIFY_INTERVAL = 0.05
# 单个会话保留的已结束任务数：超出后淘汰最早的，避免长会话累积。
_MAX_FINISHED = 24

running = "running"
completed = "completed"
failed = "failed"
killed = "killed"

_SCOPE: ContextVar[tuple[str, str] | None] = ContextVar("codepulse_background_scope", default=None)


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


def decode_prefix(data: bytes) -> tuple[str, int]:
    """UTF-8 前缀安全解码，返回 (文本, 已消费字节数)。"""
    if not data:
        return "", 0
    cut = complete_prefix_length(data)
    return data[:cut].decode("utf-8", "replace"), cut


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


class _Task:
    __slots__ = ("terminal_id", "command", "cwd", "description", "scope", "output",
                 "process", "started_at", "ended_at", "exit_code", "signal_name",
                 "interrupted", "truncated", "drained", "notified_at", "lock")

    def __init__(self, terminal_id: str, command: str, cwd: str, description: str,
                 scope: tuple[str, str]) -> None:
        self.terminal_id = terminal_id
        self.command = command
        self.cwd = cwd
        self.description = description
        self.scope = scope
        self.output = bytearray()
        self.process: subprocess.Popen | None = None
        self.started_at = time.time()
        self.ended_at: float | None = None
        self.exit_code: int | None = None
        self.signal_name = ""
        self.interrupted = False
        self.truncated = False
        self.drained = threading.Event()
        self.notified_at = 0.0
        self.lock = threading.Lock()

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
                output_bytes=len(self.output),
                truncated=self.truncated,
            )


def _terminate(process: subprocess.Popen) -> bool:
    """尽力终止整棵进程树；返回是否确认送达。"""
    if process.poll() is not None:
        return True
    try:
        if os.name == "nt":
            done = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                  capture_output=True, timeout=10,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
            return done.returncode == 0 or process.poll() is not None
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and process.poll() is None:
            time.sleep(0.02)
        if process.poll() is None:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        return True
    except (OSError, ProcessLookupError, subprocess.SubprocessError):
        return process.poll() is not None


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
        process = (subprocess.Popen(command, shell=True, executable=executable, **options)
                   if argv is None else subprocess.Popen(argv, **options))
        task = _Task(self._next_id(), command, work_dir, description, scope)
        task.process = process
        with self._lock:
            self._tasks[task.terminal_id] = task
            self._order.append(task.terminal_id)
            self._prune(scope)
        threading.Thread(target=self._pump, args=(task,), daemon=True,
                         name=f"bg-read-{task.terminal_id}").start()
        threading.Thread(target=self._await, args=(task,), daemon=True,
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
        """淘汰最早的已结束任务，只保留最近 _MAX_FINISHED 条。"""
        idle = [tid for tid in self._order
                if (task := self._tasks.get(tid)) is not None
                and task.scope == scope and task.ended_at is not None]
        for tid in (idle[:-_MAX_FINISHED] if len(idle) > _MAX_FINISHED else []):
            self._order.remove(tid)
            self._tasks.pop(tid, None)

    def _pump(self, task: _Task) -> None:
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
                    room = OUTPUT_LIMIT - len(task.output)
                    if room > 0:
                        task.output += chunk[:room]
                        if len(chunk) > room:
                            task.truncated = True
                self._notify(task)
        finally:
            task.drained.set()
            try:
                stream.close()
            except (OSError, ValueError):
                pass
            self._notify(task, force=True)

    def _await(self, task: _Task) -> None:
        process = task.process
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

    def active_count(self, scope: tuple[str, str] | None = None) -> int:
        return sum(1 for view in self.snapshot(scope) if view.running)

    def has_active_tasks(self) -> bool:
        """账号目录切换前检查所有会话，避免终止其它会话里的后台命令。"""
        with self._lock:
            return any(task.ended_at is None for task in self._tasks.values())

    def output_text(self, terminal_id: str, offset: int = 0) -> tuple[str, int]:
        """取 offset 之后的新输出；返回 (文本, 新 offset)，offset 只落在字符边界。"""
        with self._lock:
            task = self._tasks.get(terminal_id)
        if task is None:
            return "", 0
        with task.lock:
            data = bytes(task.output)
        if offset >= len(data):
            return "", len(data)
        text, consumed = decode_prefix(data[offset:])
        return text, offset + consumed

    def full_output(self, terminal_id: str) -> str:
        with self._lock:
            task = self._tasks.get(terminal_id)
        if task is None:
            return ""
        with task.lock:
            data = bytes(task.output)
        return decode_prefix(data)[0]

    # ── 取消与清理 ────────────────────────────────────────────────
    def cancel(self, terminal_id: str) -> str:
        """返回 cancelled / already_exited / not_found / cancel_failed。"""
        with self._lock:
            task = self._tasks.get(terminal_id)
        if task is None:
            return "not_found"
        process = task.process
        with task.lock:
            # 进程自己刚好退出的情况必须先判：否则会把它记成"被用户取消"。
            if task.ended_at is not None or (process is not None and process.poll() is not None):
                return "already_exited"
            task.interrupted = True
            task.signal_name = "SIGTERM"
        if process is None or not _terminate(process):
            with task.lock:
                if task.ended_at is None:
                    task.interrupted = False
                    task.signal_name = ""
            return "cancel_failed"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and process.poll() is None:
            time.sleep(0.02)
        with task.lock:
            if task.ended_at is None:
                task.ended_at = time.time()
        self._notify(task, force=True)
        return "cancelled"

    def kill_scope(self, scope: tuple[str, str] | None = None) -> int:
        """关会话 / 关窗口：把该会话还在跑的任务全部终止。"""
        scope = scope or current_scope()
        with self._lock:
            targets = [task.terminal_id for task in self._tasks.values()
                       if task.scope == scope and task.ended_at is None]
        return sum(1 for tid in targets if self.cancel(tid) in {"cancelled", "already_exited"})

    def kill_all(self) -> int:
        with self._lock:
            targets = [task.terminal_id for task in self._tasks.values() if task.ended_at is None]
        return sum(1 for tid in targets if self.cancel(tid) in {"cancelled", "already_exited"})

    def clear(self) -> None:
        """测试用：终止全部并清空登记。"""
        self.kill_all()
        with self._lock:
            self._tasks.clear()
            self._order.clear()
            self._subscribers.clear()


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


_HUB = BackgroundTasks()


def background_hub() -> BackgroundTasks:
    return _HUB
