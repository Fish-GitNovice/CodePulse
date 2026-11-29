"""Checkpoint files changed by built-in write/edit tools, including created files."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import os
import tempfile
from contextlib import ExitStack
import threading
from pathlib import Path

from .llm import Message
from .memory.manager import atomic_write
from .permission.rule import secret_file_name
from .sessions import _message_from_dict, _message_to_dict, get_session_file_path
from .checkpoint_store import MessageStore
from .mutations import file_lock, path_lock
from .tool.base import MAX_EDIT_BYTES

MAX_SNAPSHOTS = 100


class Snapshot:
    def __init__(self, label, messages=None, backups=None, *, message_ref=None, store=None):
        self.label = label
        self.backups = dict(backups or {})
        self._messages = messages
        self.message_ref = message_ref
        self.store = store

    @property
    def messages(self):
        return self._messages if self._messages is not None else self.store.load(self.message_ref)


class FileHistory:
    def __init__(self, work_dir: str | Path, session_id: str) -> None:
        self.root = Path(work_dir).resolve()
        self.directory = get_session_file_path(self.root, session_id).parent / "file-history"
        self._lock = threading.RLock()
        self.store = MessageStore(self.directory)
        self.snapshots: list[Snapshot] = []
        self.tracked: dict[str, str | None] = {}
        checkpoints_path = self.directory / "checkpoints.json"
        try:
            data = json.loads(checkpoints_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = None
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("读取检查点索引失败，已跳过损坏文件：%s", exc)
            data = None
        if isinstance(data, dict):
            raw_snaps = data.get("snapshots", [])
            if isinstance(raw_snaps, list):
                loaded: list[Snapshot] = []
                for item in raw_snaps:
                    if not isinstance(item, dict):
                        logging.getLogger(__name__).warning("跳过格式损坏的检查点条目")
                        continue
                    try:
                        loaded.append(Snapshot(**item, store=self.store))
                    except (TypeError, ValueError, KeyError) as exc:
                        logging.getLogger(__name__).warning("跳过损坏的检查点条目：%s", exc)
                self.snapshots = loaded[-MAX_SNAPSHOTS:]
            raw = data.get("tracked", {})
            if isinstance(raw, dict):
                self.tracked = {str(k): (v if isinstance(v, str) or v is None else None) for k, v in raw.items()}
            elif isinstance(raw, list):
                self.tracked = {str(name): None for name in raw}
        self._purge_credential_backups()

    def _is_secret_name(self, name: str) -> bool:
        try:
            return secret_file_name(str(self._path(name))) is not None
        except (OSError, ValueError):
            return False

    def _purge_credential_backups(self) -> None:
        """把凭据文件从检查点里整体摘除，并删掉历史版本留下的明文 .bak。

        2026-11-17 审计 H-4：Agent 改一次 `.env`，原文件的全部密钥就被
        全量复制进项目内的会话目录（无 ACL、随同步盘外带），且 `read`
        可以直接读回。修复分两半：此后凭据文件不再入检查点（见
        _track_edit / _make_snapshot）；启动时把旧检查点里的凭据条目
        连同它们的 .bak 一并清掉。备份名不再被任何快照引用即视为孤儿，
        与 MAX_SNAPSHOTS 裁剪留下的孤儿同类。
        """
        referenced: set[str] = set()
        changed = False
        for snapshot in self.snapshots:
            kept = {name: bak for name, bak in snapshot.backups.items()
                    if not self._is_secret_name(name)}
            if len(kept) != len(snapshot.backups):
                snapshot.backups = kept
                changed = True
            referenced.update(value for value in kept.values() if value)
        kept_tracked = {name: bak for name, bak in self.tracked.items()
                        if not self._is_secret_name(name)}
        if len(kept_tracked) != len(self.tracked):
            self.tracked = kept_tracked
            changed = True
        referenced.update(value for value in self.tracked.values() if value)
        try:
            for item in self.directory.glob("*.bak"):
                if item.name not in referenced:
                    item.unlink(missing_ok=True)
                    changed = True
        except OSError:
            logging.getLogger(__name__).warning("清理检查点孤儿备份失败", exc_info=True)
            changed = False
        if changed:
            self.save()

    def _path(self, path: str | Path) -> Path:
        path = Path(path)
        resolved = (path if path.is_absolute() else self.root / path).resolve()
        if not resolved.is_relative_to(self.root) or resolved.is_relative_to(self.root / ".codepulse" / "sessions"):
            raise ValueError("检查点只支持项目内普通文件")
        return resolved

    def _backup(self, path: Path) -> str | None:
        if not path.exists():
            return None
        with path.open("rb") as handle:
            content = handle.read(MAX_EDIT_BYTES + 1)
        if len(content) > MAX_EDIT_BYTES:
            raise ValueError("检查点文件超过 16 MiB 上限")
        name = hashlib.sha256(content).hexdigest() + ".bak"
        self.directory.mkdir(parents=True, exist_ok=True)
        backup = self.directory / name
        if not backup.resolve().is_relative_to(self.directory.resolve()):
            raise ValueError("备份路径越界")
        if backup.exists():
            with backup.open("rb") as source:
                if source.read(MAX_EDIT_BYTES + 1) == content:
                    return name
        fd, temporary = tempfile.mkstemp(prefix=".codepulse-backup-", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(content)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, backup)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return name

    def make_snapshot(self, messages: list[Message], user_text: str) -> None:
        with path_lock(self.root), self._lock:
            self._make_snapshot(messages, user_text)

    def _make_snapshot(self, messages, user_text):
        # A new user turn starts from the current disk contents. ``tracked``
        # still contains pre-edit bytes from the preceding turn.
        # 单个文件读不动（>16 MiB 或被占用）只跳过它自己：整轮一起失败会让
        # 这一个文件把之后所有检查点都拖死，而撤销网就此静默消失。
        backups: dict[str, str | None] = {}
        skipped: list[str] = []
        for name in self.tracked:
            if self._is_secret_name(name):
                # 凭据文件从此不进检查点：明文备份等于把密钥复制到会话目录。
                # 从 tracked 摘除（见下方 tracked 赋值），撤销动作不会碰它。
                skipped.append(name)
                continue
            try:
                backups[name] = self._backup(self._path(name))
            except (OSError, ValueError):
                logging.getLogger(__name__).warning("检查点跳过文件 %s", name, exc_info=True)
                skipped.append(name)
        label = " ".join(user_text.split())
        reference = self.store.save(_message_to_dict(m) for m in messages)
        self.snapshots.append(Snapshot(label[:60] + ("…" if len(label) > 60 else ""), backups=backups,
                                       message_ref=reference, store=self.store))
        dropped = len(self.snapshots) > MAX_SNAPSHOTS
        self.snapshots = self.snapshots[-MAX_SNAPSHOTS:]
        # 跳过的文件同时摘出 tracked：下一轮不再在同一处反复失败；之后一旦
        # 被编辑，_track_edit 会带着新的备份把它重新纳入跟踪。
        self.tracked = dict(backups)
        self.save()
        if skipped:
            logging.getLogger(__name__).warning(
                "检查点本轮未覆盖 %d 个文件：%s", len(skipped), ", ".join(skipped))
        if dropped:
            self.store.collect(s.message_ref for s in self.snapshots)

    def track_edit(self, value: str) -> None:
        with path_lock(self.root), self._lock:
            self._track_edit(value)

    def _track_edit(self, value):
        path = self._path(value)
        name = str(path.relative_to(self.root))
        if secret_file_name(str(path)) is not None:
            # 凭据文件不做检查点（2026-11-17 审计 H-4）：备份是原文件全量
            # 明文副本，落在项目内、无 ACL；撤销时不恢复它也比复制一份安全。
            self.tracked.pop(name, None)
            self.save()
            return
        backup = self._backup(path)
        # Checkpoints are created before a user turn. Files first touched later
        # were unchanged at all earlier checkpoints, so fill their baselines.
        for snapshot in self.snapshots:
            snapshot.backups.setdefault(name, backup)
        self.tracked[name] = backup
        self.save()

    def rewind(self, index: int, *, restore_files: bool = True) -> tuple[list[str], list[Message]]:
        with path_lock(self.root), self._lock, ExitStack() as locks:
            if restore_files:
                for name in sorted(self.snapshots[index].backups):
                    locks.enter_context(file_lock(self._path(name)))
            return self._rewind(index, restore_files=restore_files)

    def _rewind(self, index, *, restore_files):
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
                    with backup.open("rb") as source:
                        content = source.read(MAX_EDIT_BYTES + 1)
                    if hashlib.sha256(content).hexdigest() + ".bak" != backup_name:
                        raise ValueError("检查点文件备份校验失败，未恢复任何文件")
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
        referenced_refs = {s.message_ref for s in self.snapshots if s.message_ref}
        msg_dir = getattr(self.store, "directory", self.directory / "messages")
        if msg_dir.is_dir():
            for entry in msg_dir.glob("*.json"):
                if entry.name not in referenced_refs and entry.stem not in referenced_refs:
                    try:
                        entry.unlink(missing_ok=True)
                    except OSError:
                        pass
        return changes, messages

    def save(self) -> None:
        with self._lock:
            records = []
            for snapshot in self.snapshots:
                # Migrate legacy inline histories on the next successful save.
                if snapshot._messages is not None:
                    snapshot.message_ref = self.store.save(snapshot._messages)
                    snapshot._messages = None
                records.append({"label": snapshot.label, "message_ref": snapshot.message_ref,
                                "backups": snapshot.backups})
            atomic_write(self.directory / "checkpoints.json", json.dumps(
                {"version": 2, "tracked": self.tracked, "snapshots": records}, ensure_ascii=False))
