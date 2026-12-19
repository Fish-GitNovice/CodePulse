"""Checkpoint files changed by built-in write/edit tools, including created files."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
from contextlib import ExitStack
import threading
from pathlib import Path

from .llm import Message
from .mutations import atomic_write, atomic_write_bytes, file_lock, path_lock, win_long_path
from .permission.rule import secret_file_name
from .sessions import _message_from_dict, _message_to_dict, get_session_file_path
from .checkpoint_store import MessageStore
from .tool.base import MAX_EDIT_BYTES

MAX_SNAPSHOTS = 100


class Snapshot:
    def __init__(self, label, messages=None, backups=None, *, message_ref=None, message_count=None, store=None, compacted=False):
        self.label = label
        self.backups = dict(backups or {})
        self._messages = messages
        self.message_ref = message_ref
        # 快照创建时的消息条数：桌面端“编辑消息 → 弹文件改动确认框”靠它定位
        # 锚点检查点，不必沿消息链读盘数一遍。旧索引里没有这个字段（2026-11
        # 加入），保持 None，由 FileHistory._message_count 延迟补算。
        self.message_count = len(messages) if messages is not None else message_count
        self.store = store
        self.compacted = bool(compacted)

    @property
    def messages(self):
        return self._messages if self._messages is not None else self.store.load(self.message_ref)


class FileHistory:
    def __init__(self, work_dir: str | Path, session_id: str) -> None:
        self.root = Path(work_dir).resolve()
        self.session_id = str(session_id or "")
        self.directory = get_session_file_path(self.root, session_id).parent / "file-history"
        self._lock = threading.RLock()
        self.store = MessageStore(self.directory)
        self._resolved_dir = self.directory.resolve()
        self._backup_stat_cache: dict[str, tuple[int, int, str]] = {}
        self.snapshots: list[Snapshot] = []
        self.tracked: dict[str, str | None] = {}
        # 旧快照延迟补数的缓存：{message_ref: 该引用起的消息条数}。同一会话的
        # 快照共享消息链前缀，走一遍最新链即可顺带回答更早的快照。
        self._ref_counts: dict[str, int] = {}
        checkpoints_path = self.directory / "checkpoints.json"
        try:
            data = json.loads(win_long_path(checkpoints_path).read_text(encoding="utf-8"))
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
        secret_cache: dict[str, bool] = {}

        def _secret(name: str) -> bool:
            cached = secret_cache.get(name)
            if cached is None:
                cached = self._is_secret_name(name)
                secret_cache[name] = cached
            return cached

        for snapshot in self.snapshots:
            kept = {name: bak for name, bak in snapshot.backups.items()
                    if not _secret(name)}
            if len(kept) != len(snapshot.backups):
                snapshot.backups = kept
                changed = True
            referenced.update(value for value in kept.values() if value)
        kept_tracked = {name: bak for name, bak in self.tracked.items()
                        if not _secret(name)}
        if len(kept_tracked) != len(self.tracked):
            self.tracked = kept_tracked
            changed = True
        referenced.update(value for value in self.tracked.values() if value)
        io_dir = win_long_path(self.directory)
        if io_dir.exists():
            try:
                with os.scandir(io_dir) as entries:
                    names = [entry.name for entry in entries if entry.name.endswith(".bak")]
                for name in names:
                    if name not in referenced:
                        win_long_path(self.directory / name).unlink(missing_ok=True)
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
        io_path = win_long_path(path)
        try:
            st = io_path.stat()
        except OSError:
            return None
        key = str(path)
        cached = self._backup_stat_cache.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            cached_backup = win_long_path(self.directory / cached[2])
            try:
                if cached_backup.is_file() and cached_backup.stat().st_size == st.st_size:
                    return cached[2]
            except OSError:
                pass
        if st.st_size > MAX_EDIT_BYTES:
            raise ValueError("检查点文件超过 16 MiB 上限")
        with io_path.open("rb") as handle:
            content = handle.read(MAX_EDIT_BYTES + 1)
        if len(content) > MAX_EDIT_BYTES:
            raise ValueError("检查点文件超过 16 MiB 上限")
        name = hashlib.sha256(content).hexdigest() + ".bak"
        win_long_path(self.directory).mkdir(parents=True, exist_ok=True)
        backup = self.directory / name
        if not backup.resolve().is_relative_to(self._resolved_dir):
            raise ValueError("备份路径越界")
        io_backup = win_long_path(backup)
        try:
            if io_backup.stat().st_size == len(content) and io_backup.read_bytes() == content:
                if len(self._backup_stat_cache) >= 512:
                    self._backup_stat_cache.pop(next(iter(self._backup_stat_cache)))
                self._backup_stat_cache[key] = (st.st_mtime_ns, st.st_size, name)
                return name
        except OSError:
            pass
        atomic_write_bytes(backup, content)
        if len(self._backup_stat_cache) >= 512:
            self._backup_stat_cache.pop(next(iter(self._backup_stat_cache)))
        self._backup_stat_cache[key] = (st.st_mtime_ns, st.st_size, name)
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
        messages_list = list(messages)
        reference = self._save_message_chain(messages_list)
        self.snapshots.append(Snapshot(label[:60] + ("…" if len(label) > 60 else ""), backups=backups,
                                       message_ref=reference, message_count=len(messages), store=self.store))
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
            self._collect_orphan_backups()

    def _collect_orphan_backups(self) -> None:
        with self._lock:
            referenced = {
                value
                for snapshot in self.snapshots
                for value in snapshot.backups.values()
                if value
            }
            referenced.update(value for value in self.tracked.values() if value)
            io_dir = win_long_path(self.directory)
            if io_dir.exists():
                try:
                    with os.scandir(io_dir) as entries:
                        names = [entry.name for entry in entries if entry.name.endswith(".bak")]
                    for name in names:
                        if name not in referenced:
                            win_long_path(self.directory / name).unlink(missing_ok=True)
                except OSError:
                    logging.getLogger(__name__).debug("清理检查点孤儿备份失败", exc_info=True)

    def _save_message_chain(self, messages: list) -> str | None:
        """增量构建检查点消息哈希链：共享前缀跳过 `_message_to_dict` 与 SHA-256。"""
        prev_msgs, prev_chain = getattr(self, "_chain_prefix", ([], []))
        common = 0
        while common < min(len(prev_msgs), len(messages)) - 1 and prev_msgs[common] is messages[common]:
            common += 1
        while common > 0 and prev_chain[common - 1][1] not in self.store.known:
            common -= 1
        chain = list(prev_chain[:common])
        parent = chain[-1][1] if chain else None
        for message in messages[common:]:
            msg_key = self.store._put(_message_to_dict(message))
            parent = self.store._put({"parent": parent, "message": msg_key})
            chain.append((msg_key, parent))
        self._chain_prefix = (list(messages), chain)
        self.store._last_chain = chain
        return parent

    def prepare_edit(self, value: str) -> tuple[str, str | None, bool]:
        """Stage file backup without mutating snapshots/tracked until publish succeeds."""
        with path_lock(self.root), self._lock:
            path = self._path(value)
            name = str(path.relative_to(self.root))
            if secret_file_name(str(path)) is not None:
                return (name, None, True)
            return (name, self._backup(path), False)

    def commit_edit(self, prepared: tuple[str, str | None, bool]) -> None:
        """Record a staged edit in snapshots/tracked after file modification commits."""
        name, backup_name, is_secret = prepared
        with path_lock(self.root), self._lock:
            if is_secret:
                # 凭据文件不做检查点（2026-11-17 审计 H-4）：备份是原文件全量
                # 明文副本，落在项目内、无 ACL；撤销时不恢复它也比复制一份安全。
                self.tracked.pop(name, None)
                self.save()
                return
            # Checkpoints are created before a user turn. Files first touched later
            # were unchanged at all earlier checkpoints, so fill their baselines.
            for snapshot in self.snapshots:
                snapshot.backups.setdefault(name, backup_name)
            self.tracked[name] = backup_name
            self.save()
            if self.session_id:
                from .artifacts import record_workspace_file_owner
                try:
                    record_workspace_file_owner(self.root, self._path(name), self.session_id)
                except (OSError, ValueError):
                    pass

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
        if self.session_id:
            from .artifacts import record_workspace_file_owner
            record_workspace_file_owner(self.root, path, self.session_id)

    def mark_compacted(self) -> None:
        """Mark existing snapshots as pre-compaction so post-compaction edit/recall indices don't collide."""
        with self._lock:
            changed = False
            for snapshot in self.snapshots:
                if not snapshot.compacted:
                    snapshot.compacted = True
                    changed = True
            if changed:
                self.save()

    def snapshot_for_history_index(self, index: int) -> int | None:
        """定位“第 index 条历史消息发出前”的那个检查点，找不到返回 None。

        检查点在每轮用户消息入列前创建，因此消息数恰为 index 的快照就是
        目标；恰为 index + 1 的是消息已入列才补建的兜底。桌面端“编辑消息
        → 弹文件改动确认框”用它找锚点。老会话的索引里没有 message_count，
        这里沿消息链补数（结果按引用缓存，同一条链只走一遍磁盘）。
        """
        with self._lock:
            fallback = None
            for idx, snapshot in enumerate(self.snapshots):
                if getattr(snapshot, "compacted", False):
                    continue
                count = self._message_count(snapshot)
                if count is None:
                    continue
                if count == index:
                    return idx
                if count == index + 1 and fallback is None:
                    fallback = idx
            return fallback

    def _message_count(self, snapshot: Snapshot) -> int | None:
        if snapshot.message_count is not None:
            return snapshot.message_count
        ref = snapshot.message_ref
        if not ref:
            return None
        if ref not in self._ref_counts:
            try:
                self._ref_counts.update(self.store.chain_counts(ref))
            except (OSError, ValueError):
                # 索引或链损坏：宁可不弹确认框，也不能拿错检查点去还原文件。
                return None
        counts = self._ref_counts.get(ref)
        if counts is not None:
            # 回写补数结果：下一次 save() 落盘后，旧快照也带上 message_count。
            snapshot.message_count = counts
        return counts

    def summarize_changes(self, index: int) -> list[tuple[str, int, int]]:
        """比对某检查点的备份与当前磁盘，返回 `(相对路径, 新增行, 删除行)`。

        只读不写、不上锁：供编辑确认框在工作线程里调用，真正的还原走
        rewind()（带锁、先校验后落盘）。读不动的文件按空内容参与比对，
        与 _backup_text 的兜底一致；内容相同（含“文件已被还原”）不列。
        """
        import difflib

        with self._lock:
            try:
                snapshot = self.snapshots[index]
            except IndexError:
                return []
            backups = dict(snapshot.backups)
        changed: list[tuple[str, int, int]] = []
        for name, backup_name in backups.items():
            before = ""
            if backup_name:
                try:
                    before = win_long_path(self.directory / backup_name).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    before = ""
            try:
                target = self._path(name)
            except (OSError, ValueError):
                continue
            after = ""
            io_target = win_long_path(target)
            if io_target.is_file():
                try:
                    after = io_target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    after = ""
            if before == after:
                continue
            added = removed = 0
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
                    None, before.splitlines(), after.splitlines()).get_opcodes():
                if tag == "insert":
                    added += j2 - j1
                elif tag == "delete":
                    removed += i2 - i1
                elif tag == "replace":
                    removed += i2 - i1
                    added += j2 - j1
            changed.append((name, added, removed))
        return changed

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
            from .artifacts import find_foreign_file_owner
            for name, backup_name in snapshot.backups.items():
                path = self._path(name)
                if self.session_id and win_long_path(path).exists():
                    foreign = find_foreign_file_owner(self.root, path, self.session_id)
                    if foreign is not None:
                        owner = str(foreign.get("session_id") or "")
                        raise ValueError(
                            f"文件 {name} 已被其他会话（{owner}）修改或交付，已取消还原以避免覆盖或删除其他会话的成果"
                        )
                content = None
                if backup_name is not None:
                    if not isinstance(backup_name, str) or not re.fullmatch(r"[0-9a-f]{64}\.bak", backup_name):
                        raise ValueError("检查点备份无效")
                    backup = self.directory / backup_name
                    if not backup.resolve().is_relative_to(self._resolved_dir):
                        raise ValueError("备份路径越界")
                    with win_long_path(backup).open("rb") as source:
                        content = source.read(MAX_EDIT_BYTES + 1)
                    if hashlib.sha256(content).hexdigest() + ".bak" != backup_name:
                        raise ValueError("检查点文件备份校验失败，未恢复任何文件")
                prepared.append((path, content))
            for path, content in prepared:
                io_path = win_long_path(path)
                if content is None:
                    if io_path.exists():
                        io_path.unlink()
                        changes.append(str(path.relative_to(self.root)))
                elif not io_path.exists() or io_path.read_bytes() != content:
                    io_path.parent.mkdir(parents=True, exist_ok=True)
                    temp = win_long_path(path.with_name(f".codepulse-rewind-{secrets.token_hex(4)}"))
                    try:
                        temp.write_bytes(content)
                        temp.replace(io_path)
                    finally:
                        temp.unlink(missing_ok=True)
                    changes.append(str(path.relative_to(self.root)))
        self.snapshots = self.snapshots[:index + 1]
        self.tracked = dict(snapshot.backups)
        self._chain_prefix = ([], [])
        self.save()
        self.store.collect(s.message_ref for s in self.snapshots)
        self._collect_orphan_backups()
        return changes, messages

    def save(self) -> None:
        with self._lock:
            records = []
            for snapshot in self.snapshots:
                # Migrate legacy inline histories on the next successful save.
                if snapshot._messages is not None:
                    snapshot.message_ref = self.store.save(snapshot._messages)
                    snapshot._messages = None
                record = {"label": snapshot.label, "message_ref": snapshot.message_ref,
                          "message_count": snapshot.message_count, "backups": snapshot.backups}
                if snapshot.compacted:
                    record["compacted"] = True
                records.append(record)
            atomic_write(self.directory / "checkpoints.json", json.dumps(
                {"version": 2, "tracked": self.tracked, "snapshots": records}, ensure_ascii=False))
