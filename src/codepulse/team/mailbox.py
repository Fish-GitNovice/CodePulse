"""每个收件人一个 JSON 邮箱；跨线程/进程互斥，原子替换。"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path



@contextmanager
def file_lock(path: Path, *, timeout: float = 5.0):
    # A stable lock file with an OS advisory lock avoids unlink races on Windows.
    # Kernel locks are released on process death, so crashed owners cannot leave
    # a stale exclusive lock behind even if the file remains on disk.
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    handle = None
    while handle is None:
        try:
            handle = path.open("a+b")
        except PermissionError:
            # Windows 上 open() 也会吃共享冲突：杀软 / 索引器拿到一个不共享的句柄
            # 短暂独占锁文件时，Errno 13 是瞬时的，跟下面的锁等待是同一类等待，
            # 共用同一个超时预算重试，而不是当场炸掉整次收发。
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)
    acquired = False
    try:
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"等待文件锁超时：{path.name}") from exc
                time.sleep(0.01)
        if path.stat().st_size == 0:
            handle.write(b"0")
            handle.flush()
        yield
    finally:
        if acquired:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def atomic_json(path: Path, value) -> None:
    """邮箱 JSON 落盘走共享原子写（此前自带的 PermissionError 重试已被
    原语里更完整的退避重试覆盖）。"""
    from ..mutations import atomic_write

    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2))


@dataclass
class MailMessage:
    sender: str
    to: str
    text: str
    summary: str = ""
    type: str = "text"
    payload: dict = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    read: bool = False

    def to_dict(self) -> dict:
        value = asdict(self)
        value["from"] = value.pop("sender")
        return value

    @classmethod
    def from_dict(cls, value: dict) -> "MailMessage":
        raw = dict(value)
        payload = raw.get("payload")
        ts = raw.get("timestamp")
        return cls(
            sender=str(raw.get("from", raw.get("sender", ""))),
            to=str(raw.get("to", "")),
            text=str(raw.get("text", "")),
            summary=str(raw.get("summary", "")),
            type=str(raw.get("type", "text")),
            payload=payload if isinstance(payload, dict) else {},
            timestamp=float(ts) if isinstance(ts, (int, float)) else time.time(),
            id=str(raw.get("id") or uuid.uuid4().hex),
            read=bool(raw.get("read", False)),
        )


_EMPTY_MAILBOX_STAMPS: dict[Path, tuple[int, int, int]] = {}


def _mailbox_stat(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class FileMailbox:
    def __init__(self, directory: str | Path, recipient: str, *, guard=nullcontext) -> None:
        if not re.fullmatch(r"[\w-]+", recipient, re.UNICODE):
            raise ValueError("无效的邮箱收件人")
        self._guard = guard
        self.recipient = recipient
        self.path = Path(directory) / "mailboxes" / f"{recipient}.json"
        self.lock = self.path.with_suffix(".lock")

    def _read(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except ValueError as exc:
            raise ValueError(f"邮箱损坏，已保留原文件：{self.path.name}") from exc
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ValueError(f"邮箱格式错误，已保留原文件：{self.path.name}")
        return data

    def send(self, sender: str, text: str, *, summary: str = "", type: str = "text", payload: dict | None = None) -> MailMessage:
        message = MailMessage(sender, self.recipient, text, summary, type, payload or {})
        with self._guard(), file_lock(self.lock):
            messages = self._read()
            messages.append(message.to_dict())
            atomic_json(self.path, messages)
            _EMPTY_MAILBOX_STAMPS.pop(self.path, None)
        return message

    def read(self) -> list[MailMessage]:
        cached_stamp = _EMPTY_MAILBOX_STAMPS.get(self.path)
        if cached_stamp is not None and _mailbox_stat(self.path) == cached_stamp:
            return []
        with self._guard(), file_lock(self.lock):
            try:
                messages = self._read()
            except (OSError, ValueError):
                # 只读轮询暂时跳过，不缓存为空。收发操作仍须报告错误并保留原件。
                return []
            unread = [MailMessage.from_dict(m) for m in messages if not m.get("read")]
            if not unread:
                stamp = _mailbox_stat(self.path)
                if stamp is not None:
                    if len(_EMPTY_MAILBOX_STAMPS) >= 256:
                        _EMPTY_MAILBOX_STAMPS.clear()
                    _EMPTY_MAILBOX_STAMPS[self.path] = stamp
            else:
                _EMPTY_MAILBOX_STAMPS.pop(self.path, None)
            return unread

    def receive(
        self,
        *,
        exclude_types: tuple[str, ...] | set[str] = (),
        ids: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> list[MailMessage]:
        target_ids = set(ids) if ids is not None else None
        if target_ids is not None and not target_ids:
            return []
        cached_stamp = _EMPTY_MAILBOX_STAMPS.get(self.path)
        if cached_stamp is not None and _mailbox_stat(self.path) == cached_stamp:
            return []
        excluded = set(exclude_types)
        with self._guard(), file_lock(self.lock):
            messages = self._read()
            unread: list[MailMessage] = []
            still_unread = False
            changed = False
            for message in messages:
                if not message.get("read"):
                    skip_type = bool(excluded and message.get("type", "text") in excluded)
                    skip_id = target_ids is not None and str(message.get("id", "")) not in target_ids
                    if skip_type or skip_id:
                        still_unread = True
                    else:
                        unread.append(MailMessage.from_dict(message))
                        message["read"] = True
                        changed = True
            if changed:
                if len(messages) > 256:
                    # 按原序保留所有未读和最近 128 条已读。
                    remaining = 128
                    kept = []
                    for message in reversed(messages):
                        if message.get("read"):
                            if not remaining:
                                continue
                            remaining -= 1
                        kept.append(message)
                    messages = kept[::-1]
                atomic_json(self.path, messages)
            if still_unread:
                _EMPTY_MAILBOX_STAMPS.pop(self.path, None)
            else:
                stamp = _mailbox_stat(self.path)
                if stamp is not None:
                    if len(_EMPTY_MAILBOX_STAMPS) >= 256:
                        _EMPTY_MAILBOX_STAMPS.clear()
                    _EMPTY_MAILBOX_STAMPS[self.path] = stamp
            return unread

    def ack(self, ids: set[str] | list[str] | tuple[str, ...]) -> list[MailMessage]:
        """仅消费指定 ID 的消息，避免覆盖 peek 与 consume 之间新到达的投递。"""
        return self.receive(ids=ids)
