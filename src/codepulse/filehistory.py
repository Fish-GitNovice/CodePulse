"""Checkpoint files changed by built-in write/edit tools, including created files."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .llm import Message
from .memory.manager import atomic_write
from .sessions import _message_from_dict, _message_to_dict, get_session_file_path

MAX_SNAPSHOTS = 100


@dataclass
class Snapshot:
    label: str
    messages: list[dict]
    backups: dict[str, str | None] = field(default_factory=dict)


class FileHistory:
    def __init__(self, work_dir: str | Path, session_id: str) -> None:
        self.root = Path(work_dir).resolve()
        self.directory = get_session_file_path(self.root, session_id).parent / "file-history"
        self.snapshots: list[Snapshot] = []
        self.tracked: dict[str, str | None] = {}
        try:
            data = json.loads((self.directory / "checkpoints.json").read_text(encoding="utf-8"))
            self.snapshots = [Snapshot(**item) for item in data["snapshots"]][-MAX_SNAPSHOTS:]
            raw = data.get("tracked", {})
            self.tracked = raw if isinstance(raw, dict) else {name: None for name in raw}
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _path(self, path: str | Path) -> Path:
        path = Path(path)
        resolved = (path if path.is_absolute() else self.root / path).resolve()
        if not resolved.is_relative_to(self.root) or resolved.is_relative_to(self.root / ".codepulse" / "sessions"):
            raise ValueError("检查点只支持项目内普通文件")
        return resolved

    def _backup(self, path: Path) -> str | None:
        if not path.exists():
            return None
        content = path.read_bytes()
        name = hashlib.sha256(content).hexdigest() + ".bak"
        self.directory.mkdir(parents=True, exist_ok=True)
        backup = self.directory / name
        if not backup.exists():
            backup.write_bytes(content)
        return name

    def make_snapshot(self, messages: list[Message], user_text: str) -> None:
        # ``tracked`` contains the bytes captured before the latest edits.
        # Capture those as the checkpoint, then refresh the working baseline
        # for the next user turn.
        backups = dict(self.tracked)
        label = " ".join(user_text.split())
        self.snapshots.append(Snapshot(label[:60] + ("…" if len(label) > 60 else ""), [_message_to_dict(m) for m in messages], backups))
        self.snapshots = self.snapshots[-MAX_SNAPSHOTS:]
        self.tracked = {name: self._backup(self._path(name)) for name in self.tracked}
        self.save()

    def track_edit(self, value: str) -> None:
        path = self._path(value)
        name = str(path.relative_to(self.root))
        backup = self._backup(path)
        # Checkpoints are created before a user turn. Files first touched later
        # were unchanged at all earlier checkpoints, so fill their baselines.
        for snapshot in self.snapshots:
            snapshot.backups.setdefault(name, backup)
        self.tracked[name] = backup
        self.save()

    def rewind(self, index: int, *, restore_files: bool = True) -> tuple[list[str], list[Message]]:
        snapshot = self.snapshots[index]
        messages = [_message_from_dict(d) for d in snapshot.messages]
        changes = []
        prepared: list[tuple[Path, bytes | None]] = []
        if restore_files:
            # Validate every path and backup before making changes.
            for name, backup_name in snapshot.backups.items():
                path = self._path(name)
                content = None
                if backup_name is not None:
                    if not isinstance(backup_name, str) or not re.fullmatch(r"[0-9a-f]{64}\.bak", backup_name):
                        raise ValueError("检查点备份无效")
                    backup = self.directory / backup_name
                    if not backup.resolve().is_relative_to(self.directory.resolve()):
                        raise ValueError("备份路径越界")
                    content = backup.read_bytes()
                prepared.append((path, content))
            for path, content in prepared:
                if content is None:
                    if path.exists():
                        path.unlink()
                        changes.append(str(path.relative_to(self.root)))
                elif not path.exists() or path.read_bytes() != content:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temp = path.with_name(f".codepulse-rewind-{secrets.token_hex(4)}")
                    try:
                        temp.write_bytes(content)
                        temp.replace(path)
                    finally:
                        temp.unlink(missing_ok=True)
                    changes.append(str(path.relative_to(self.root)))
        self.snapshots = self.snapshots[:index + 1]
        self.tracked = dict(snapshot.backups)
        self.save()
        return changes, messages

    def save(self) -> None:
        atomic_write(self.directory / "checkpoints.json", json.dumps({"tracked": self.tracked, "snapshots": [asdict(s) for s in self.snapshots]}, ensure_ascii=False))
