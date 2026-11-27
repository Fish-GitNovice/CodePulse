"""每个收件人一个 JSON 邮箱；跨线程/进程互斥，原子替换。"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from contextlib import contextmanager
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
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"等待文件锁超时：{path.name}")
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
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02)
    finally:
        tmp.unlink(missing_ok=True)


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


class FileMailbox:
    def __init__(self, directory: str | Path, recipient: str) -> None:
        if not re.fullmatch(r"[\w-]+", recipient, re.UNICODE):
            raise ValueError("无效的邮箱收件人")
        self.recipient = recipient
        self.path = Path(directory) / "mailboxes" / f"{recipient}.json"
        self.lock = self.path.with_suffix(".lock")

    def _read(self) -> list[dict]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def send(self, sender: str, text: str, *, summary: str = "", type: str = "text", payload: dict | None = None) -> MailMessage:
        message = MailMessage(sender, self.recipient, text, summary, type, payload or {})
        with file_lock(self.lock):
            messages = self._read()
            messages.append(message.to_dict())
            atomic_json(self.path, messages)
        return message

    def read(self) -> list[MailMessage]:
        with file_lock(self.lock):
            return [MailMessage.from_dict(m) for m in self._read() if not m.get("read")]

    def receive(self) -> list[MailMessage]:
        with file_lock(self.lock):
            messages = self._read()
            unread = [MailMessage.from_dict(m) for m in messages if not m.get("read")]
            if unread:
                for message in messages:
                    message["read"] = True
                atomic_json(self.path, messages)
            return unread
