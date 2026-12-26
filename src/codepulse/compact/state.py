"""Per-process session state used by context management."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
import asyncio
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any

from ..mutations import win_long_path
from .const import AUTO_FAILURE_COOLDOWN_SECONDS, AUTO_FAILURE_LIMIT, MESSAGE_RESULT_CHARS, SINGLE_RESULT_CHARS

if TYPE_CHECKING:
    pass


@dataclass
class ReplacementState:
    seen_ids: set[str] = field(default_factory=set)
    replacements: dict[str, str] = field(default_factory=dict)
    replacement_meta: dict[str, tuple[str, str]] = field(default_factory=dict, repr=False)
    archive_hashes: dict[str, str] = field(default_factory=dict, repr=False)
    archive_reads: Counter[str] = field(default_factory=Counter)
    projection_counts: Counter[str] = field(default_factory=Counter)
    mutations_elided: bool = False
    elided_image_ids: set[str] = field(default_factory=set)
    image_elide_watermark: int = 0
    elided_messages: dict[tuple[int, str, tuple[tuple[str, str], ...]], tuple[Any, Any]] = field(
        default_factory=dict, repr=False
    )
    large_digests: dict[tuple[str, str, int, int], tuple[str, bytes]] = field(
        default_factory=dict, repr=False
    )
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)


@dataclass(frozen=True)
class FileReadRecord:
    path: str
    content: str
    read_at: float
    read_order: int = 0


@dataclass
class RecoveryState:
    files: dict[str, FileReadRecord] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _sequence: int = field(default=0, repr=False)

    def record_file(self, path: str, content: str) -> None:
        with self.lock:
            limit = int(5_000 * 3.5)
            snapshot = content[:limit] + ("\n(content truncated)" if len(content) > limit else "")
            self._sequence += 1
            self.files[path] = FileReadRecord(path, snapshot, time.time(), self._sequence)
            # Recovery needs only the five most recently read files.
            while len(self.files) > 5:
                del self.files[min(self.files, key=lambda key: self.files[key].read_order)]

    def recent_files(self, limit: int = 5) -> list[FileReadRecord]:
        with self.lock:
            return sorted(self.files.values(), key=lambda item: item.read_order, reverse=True)[:limit]


@dataclass
class AutoCompactState:
    consecutive_failures: int = 0
    cooldown_seconds: float = AUTO_FAILURE_COOLDOWN_SECONDS
    tripped_at: float | None = field(default=None, repr=False)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def failed(self) -> bool:
        with self.lock:
            self.consecutive_failures += 1
            if self.consecutive_failures >= AUTO_FAILURE_LIMIT:
                self.tripped_at = time.monotonic()
                return True
            return False

    def succeeded(self) -> None:
        with self.lock:
            self.consecutive_failures = 0
            self.tripped_at = None

    def tripped(self) -> bool:
        with self.lock:
            if self.consecutive_failures < AUTO_FAILURE_LIMIT:
                return False
            if (
                self.tripped_at is not None
                and self.cooldown_seconds > 0
                and (time.monotonic() - self.tripped_at) >= self.cooldown_seconds
            ):
                return False
            return True


@dataclass
class SessionRuntime:
    root: Path
    session_id: str
    replacements: ReplacementState = field(default_factory=ReplacementState)
    recovery: RecoveryState = field(default_factory=RecoveryState)
    auto_compact: AutoCompactState = field(default_factory=AutoCompactState)
    # Names and SOP bodies are held by the UI's ActiveSkills object; this field
    # keeps the session runtime extensible and makes reset semantics explicit.
    active_skills: object | None = field(default=None, repr=False)
    compact_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # Hook 的 prompt 动作注入的提醒文本：只在下一轮请求装配时取用，不进对话历史
    # （与 plan reminder 同语义）。
    pending_reminders: list[str] = field(default_factory=list, repr=False)
    hook_engine: object | None = field(default=None, repr=False)
    reminder_lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    # L2 初始归档阈值配置；可在运行期按实际 Token 消耗动态调整。
    single_result_chars: int = SINGLE_RESULT_CHARS
    message_result_chars: int = MESSAGE_RESULT_CHARS
    # 会话级自动压缩开关（None 时回退进程默认开关，避免跨会话全局污染）。
    auto_compact_enabled: bool | None = None
    # 归档回读内联上限（窄窗口或压缩后自动收窄，防止溢出→回读→再压缩抖动）。
    archive_reread_chars: int = 8_000

    preview_only: bool = False

    def projection_preview(self) -> SessionRuntime:
        """Isolate candidate preparation from the live per-session ledger."""
        ledger = self.replacements
        with ledger.lock:
            snapshot = ReplacementState(
                seen_ids=ledger.seen_ids.copy(),
                replacements=ledger.replacements.copy(),
                replacement_meta=ledger.replacement_meta.copy(),
                archive_hashes=ledger.archive_hashes.copy(),
                archive_reads=ledger.archive_reads.copy(),
                mutations_elided=ledger.mutations_elided,
                elided_image_ids=ledger.elided_image_ids.copy(),
                image_elide_watermark=ledger.image_elide_watermark,
            )
        return replace(self, replacements=snapshot, preview_only=True)

    @property
    def tool_results_dir(self) -> Path:
        path = self.session_dir / "tool-results"
        if not self.preview_only:
            directory = win_long_path(path)
            if not directory.is_dir():
                directory.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def session_dir(self) -> Path:
        """会话目录；必须经 `sessions.sessions_dir` 取，才带上客户端作用域。

        这里曾手写 `root/".codepulse"/"sessions"/<id>`：路径写死之后，桌面端的
        工具结果与压缩归档会落进终端的会话目录，两端又串在一起。
        """
        from ..sessions import sessions_dir
        return sessions_dir(self.root) / self.session_id

    def append_reminders(self, prompts: list[str]) -> None:
        texts = [text for text in prompts if text and text.strip()]
        if not texts:
            return
        with self.reminder_lock:
            self.pending_reminders.extend(texts)

    def take_reminders(self) -> list[str]:
        """取出并清空：reminder 只对紧接着的那次请求有效。"""
        with self.reminder_lock:
            texts, self.pending_reminders = self.pending_reminders, []
        return texts

    def reset_for_new_session(self) -> None:
        """新会话清空 Hook 的会话级状态：待注入提醒与 only_once 标记。"""
        with self.reminder_lock:
            self.pending_reminders.clear()
        engine = self.hook_engine
        reset = getattr(engine, "reset_for_new_session", None)
        if callable(reset):
            reset()


def new_session_runtime(root: str | Path) -> SessionRuntime:
    from ..sessions import new_session_id
    runtime = SessionRuntime(Path(root).resolve(), new_session_id())
    return runtime
