"""Checkpoint files changed by built-in write/edit tools, including created files."""
from __future__ import annotations

import difflib
import hashlib
from dataclasses import dataclass
import json
import logging
import os
import re
import stat
from contextlib import ExitStack, contextmanager, nullcontext
import threading
import time
from pathlib import Path

from .llm import Message
from .mutations import atomic_write, atomic_write_bytes, file_lock, win_long_path
from .permission.rule import secret_file_name
from .sessions import _message_to_dict, get_session_file_path
from .checkpoint_snapshot import PLAN_NOT_RECORDED as _PLAN_NOT_RECORDED, Snapshot, load_anchors
from .checkpoint_store import MessageStore
from .tool.base import MAX_EDIT_BYTES

MAX_SNAPSHOTS = 100


@dataclass(frozen=True)
class RewindPreview:
    index: int
    snapshot: Snapshot
    stamp: tuple | None
    backups: dict[str, str | None]
    versions: dict[Path, str | None]
    changes: tuple[tuple[str, int, int], ...]
    message_index: int | None = None
    target: Message | None = None


class FileHistory:
    def __init__(self, work_dir: str | Path, session_id: str) -> None:
        self.root = Path(work_dir).resolve()
        self.session_id = str(session_id or "")
        self.directory = get_session_file_path(self.root, session_id).parent / "file-history"
        self._lock = threading.RLock()
        self.store = MessageStore(self.directory)
        self._resolved_dir = self.directory.resolve()
        self._handle_dir = win_long_path(self._resolved_dir, force=True)
        self._dir_checked = 0
        self._index_error = False
        self.snapshots: list[Snapshot] = []
        self.tracked: dict[str, str | None] = {}
        # 旧快照延迟补数的缓存：{message_ref: 该引用起的消息条数}。同一会话的
        # 快照共享消息链前缀，走一遍最新链即可顺带回答更早的快照。
        self._ref_counts: dict[str, int] = {}
        self._indexed = False
        # A built-in write holds this same lock from staging to commit. Do
        # not run startup cleanup in the middle of another view's write.
        with file_lock(self.root):
            self._stamp = self._index_stamp()
            self._load_index()

    def _index_stamp(self):
        try:
            stat = win_long_path(self.directory / "checkpoints.json").stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    @contextmanager
    def _transaction(self, *, rewind=False):
        # 与内置写入共用锁顺序，备份、发布、更新索引和清理期间不可交错。
        with file_lock(self.root), self._lock:
            stamp = self._index_stamp()
            if stamp != self._stamp or self._index_error:
                if self._indexed and stamp is None:
                    raise ValueError("检查点索引已丢失，已停止更新")
                self._stamp = stamp
                self._index_error = False
                self._chain_prefix = ([], [])
                self._ref_counts.clear()
                self.store = MessageStore(self.directory)
                self._load_index()
                self._require_index()
                # 旧序号在裁剪后可能指向完全不同的快照，不能直接重放。
                if rewind:
                    raise ValueError("检查点已被其他窗口更新，请重新选择后再还原")
            self._require_index()
            if self._dir_checked == 0:
                try:
                    self.directory.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if self.directory.resolve() != self._resolved_dir:
                        raise ValueError("备份目录越界")
            self._dir_checked += 1
            try:
                yield
            finally:
                self._dir_checked -= 1

    def _load_index(self) -> None:
        checkpoints_path = self.directory / "checkpoints.json"
        try:
            data = json.loads(win_long_path(checkpoints_path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            # A missing index gives no authority to discard existing backups.
            try:
                self._index_error = any(win_long_path(self.directory).glob("*.bak"))
            except OSError:
                self._index_error = True
            return
        except (OSError, ValueError):
            self._index_error = True
            logging.getLogger(__name__).warning("检查点索引不可读，已保留原件与备份", exc_info=True)
            return
        try:
            if not isinstance(data, dict) or data.get("version", 1) not in (1, 2):
                raise ValueError("未知检查点格式")
            raw = data["tracked"]
            if isinstance(raw, list):
                raw = dict.fromkeys(raw)
            self._validate_backups(raw)
            entries = data["snapshots"]
            if not isinstance(entries, list):
                raise ValueError("检查点列表无效")
            loaded = []
            for item in entries:
                self._validate_backups(item["backups"])
                if (not isinstance(item.get("label"), str)
                        or not isinstance(item.get("skipped", []), list)
                        or not all(isinstance(name, str) for name in item.get("skipped", []))
                        or (item.get("messages") is not None and not isinstance(item["messages"], list))):
                    raise ValueError("检查点内容无效")
                count = item.get("message_count")
                if (count is not None and (type(count) is not int or count < 0)
                        or (item.get("messages") is None and "message_ref" not in item)
                        or (item.get("messages") is None and item.get("message_ref") is None and count)
                        or set(item.get("skipped", ())).intersection(item["backups"])):
                    raise ValueError("检查点消息计数或文件状态无效")
                snapshot = Snapshot(**item, store=self.store)
                if snapshot.message_ref is not None and not re.fullmatch(r"[0-9a-f]{64}", snapshot.message_ref):
                    raise ValueError("消息引用无效")
                loaded.append(snapshot)
            load_anchors(data, loaded)
        except (KeyError, TypeError, ValueError):
            self._index_error = True
            logging.getLogger(__name__).warning("检查点索引不完整，已保留原件与备份", exc_info=True)
            return
        self._indexed = True
        self.snapshots = loaded[-MAX_SNAPSHOTS:]
        self.tracked = dict(raw)
        self._purge_credential_backups()

    @staticmethod
    def _validate_backups(entries):
        if not isinstance(entries, dict) or any(
            not isinstance(name, str) or not name or
            (value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}\.bak", value)))
            for name, value in entries.items()
        ):
            raise ValueError("检查点备份索引无效")

    def _require_index(self):
        if self._index_error:
            raise ValueError("检查点索引损坏或暂时不可读，已停止更新，请保留原文件并检查后重试")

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
        removed: set[str] = set()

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
                removed.update(bak for name, bak in snapshot.backups.items() if name not in kept and bak)
                snapshot.backups = kept
                changed = True
            referenced.update(value for value in kept.values() if value)
        kept_tracked = {name: bak for name, bak in self.tracked.items()
                        if not _secret(name)}
        if len(kept_tracked) != len(self.tracked):
            removed.update(bak for name, bak in self.tracked.items() if name not in kept_tracked and bak)
            self.tracked = kept_tracked
            changed = True
        referenced.update(value for value in self.tracked.values() if value)
        if changed:
            self.save()
        # Remove known retired entries immediately. An unreferenced blob may
        # belong to an edit staged by another process; give it a grace period.
        cutoff = time.time() - 86400
        try:
            with os.scandir(win_long_path(self.directory)) as entries:
                for entry in entries:
                    if entry.name in referenced or not re.fullmatch(r"[0-9a-f]{64}\.bak", entry.name):
                        continue
                    if entry.name in removed or entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        win_long_path(self.directory / entry.name).unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).warning("清理检查点孤儿备份失败", exc_info=True)

    def _path(self, path: str | Path) -> Path:
        path = Path(path)
        resolved = (path if path.is_absolute() else self.root / path).resolve()
        if not resolved.is_relative_to(self.root) or resolved.is_relative_to(self.root / ".codepulse" / "sessions"):
            raise ValueError("检查点只支持项目内普通文件")
        return resolved

    def _backup(self, path: Path) -> str | None:
        return self._stage_backup(path)

    @staticmethod
    def _read_target(path: Path) -> bytes | None:
        io_path = win_long_path(path)
        try:
            st = io_path.stat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("检查点只支持普通文件")
        # 同长度写入可以保留 mtime，备份必须以实际内容为准。
        if st.st_size > MAX_EDIT_BYTES:
            raise ValueError("检查点文件超过 16 MiB 上限")
        with io_path.open("rb") as handle:
            # Avoid allocating the entire 16 MiB limit for each small file.
            # A concurrent growth still gets the full bounded read.
            content = handle.read(st.st_size + 1)
            if st.st_size < len(content) <= MAX_EDIT_BYTES:
                content += handle.read(MAX_EDIT_BYTES + 1 - len(content))
        if len(content) > MAX_EDIT_BYTES:
            raise ValueError("检查点文件超过 16 MiB 上限")
        return content

    @staticmethod
    def _version(content: bytes | None) -> str | None:
        return None if content is None else hashlib.sha256(content).hexdigest() + ".bak"

    def _stage_backup(self, path: Path, *, created: set[str] | None = None) -> str | None:
        content = self._read_target(path)
        if content is None:
            return None
        name = self._version(content)
        if self._dir_checked > 0:
            io_backup = self._handle_dir / name
            backup = io_backup
            try:
                binfo = io_backup.lstat()
            except FileNotFoundError:
                win_long_path(self.directory).mkdir(parents=True, exist_ok=True)
                if created is not None:
                    created.add(name)
            else:
                reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                if not stat.S_ISREG(binfo.st_mode) or (reparse and (getattr(binfo, "st_file_attributes", 0) & reparse)):
                    raise ValueError("备份路径越界")
                with io_backup.open("rb") as handle:
                    existing = handle.read(len(content) + 1)
                if existing == content:
                    return name
        else:
            backup = self.directory / name
            if not backup.resolve().is_relative_to(self._resolved_dir):
                raise ValueError("备份路径越界")
            io_backup = win_long_path(backup)
            try:
                with io_backup.open("rb") as handle:
                    existing = handle.read(len(content) + 1)
                if existing == content:
                    return name
            except FileNotFoundError:
                win_long_path(self.directory).mkdir(parents=True, exist_ok=True)
                if created is not None:
                    created.add(name)
        # On the very first staged edit, cancellation after the backup must
        # not leave a .bak with no index and block every subsequent edit.
        if not self._indexed:
            self.save()
        atomic_write_bytes(backup, content)
        return name

    def make_snapshot(self, messages: list[Message], user_text: str, anchor_index: int | None = None) -> None:
        with self._transaction():
            self._make_snapshot(messages, user_text, anchor_index)

    def _make_snapshot(self, messages, user_text, anchor_index):
        self._require_index()
        # A new user turn starts from the current disk contents. ``tracked``
        # still contains pre-edit bytes from the preceding turn.
        # 单个文件读不动（>16 MiB 或被占用）只跳过它自己：整轮一起失败会让
        # 这一个文件把之后所有检查点都拖死，而撤销网就此静默消失。
        backups: dict[str, str | None] = {}
        skipped: list[str] = []
        # Retry transient failures on a later turn, without backfilling an
        # earlier snapshot with bytes from a different point in time.
        retry = self.snapshots[-1].skipped if self.snapshots else set()
        for name in dict.fromkeys((*self.tracked, *sorted(retry))):
            try:
                resolved = self._path(name)
                if secret_file_name(str(resolved)) is not None:
                    # 凭据文件从此不进检查点：明文备份等于把密钥复制到会话目录。
                    # 从 tracked 摘除（见下方 tracked 赋值），撤销动作不会碰它。
                    skipped.append(name)
                    continue
                backups[name] = self._backup(resolved)
            except (OSError, ValueError):
                logging.getLogger(__name__).warning("检查点跳过文件 %s", name, exc_info=True)
                skipped.append(name)
        label = " ".join(user_text.split())
        messages_list = list(messages)
        reference = self._save_message_chain(messages_list)
        from .agent.plan import PlanStore
        try:
            current_plan = PlanStore(self.root, self.session_id).load()
        except (ValueError, OSError):
            logging.getLogger(__name__).warning("检查点未能读取计划，回滚时将保留现有计划", exc_info=True)
            plan = _PLAN_NOT_RECORDED
        else:
            plan = current_plan.payload() if current_plan is not None else None
        snapshot = Snapshot(label[:60] + ("…" if len(label) > 60 else ""), backups=backups,
                            message_ref=reference, message_count=len(messages_list), store=self.store,
                            skipped=skipped, plan=plan)
        snapshot.bind_anchor(anchor_index)
        self.snapshots.append(snapshot)
        evicted = self.snapshots[0] if len(self.snapshots) > MAX_SNAPSHOTS else None
        self.snapshots = self.snapshots[-MAX_SNAPSHOTS:]
        self.tracked = dict(backups)
        self.save()
        if skipped:
            logging.getLogger(__name__).warning(
                "检查点本轮未覆盖 %d 个文件：%s", len(skipped), ", ".join(skipped))
        if evicted is not None:
            # After compaction the next oldest snapshot may still retain the old chain.
            chain = self._chain_prefix[1]
            depth = evicted.message_count
            if evicted.message_ref and not (
                (isinstance(depth, int) and 0 < depth <= len(chain) and chain[depth - 1][1] == evicted.message_ref)
                or self.store.is_recent_prefix(evicted.message_ref, self.snapshots[0].message_ref)
            ):
                self.store.collect(s.message_ref for s in self.snapshots)
            if any(evicted.backups.values()):
                self._collect_orphan_backups(evicted.backups.values())

    def _collect_orphan_backups(self, candidates) -> None:
        with self._lock:
            referenced = {
                value
                for snapshot in self.snapshots
                for value in snapshot.backups.values()
                if value
            }
            referenced.update(value for value in self.tracked.values() if value)
            for name in set(candidates) - referenced:
                if name:
                    try:
                        win_long_path(self.directory / name).unlink(missing_ok=True)
                    except OSError:
                        logging.getLogger(__name__).debug("清理检查点孤儿备份失败", exc_info=True)

    def _save_message_chain(self, messages: list) -> str | None:
        """增量构建检查点消息哈希链：共享前缀跳过 `_message_to_dict` 与 SHA-256。"""
        prev_msgs, prev_chain = getattr(self, "_chain_prefix", ([], []))
        common = 0
        shared_limit = min(len(prev_msgs), len(messages)) - 1
        while common < shared_limit and prev_msgs[common] is messages[common]:
            common += 1
        while common > 0 and prev_chain[common - 1][1] not in self.store.known:
            common -= 1
        chain = list(prev_chain[:common])
        parent = chain[-1][1] if chain else None
        with self.store.checked_dir():
            for message in messages[common:]:
                msg_key = self.store._put(_message_to_dict(message))
                parent = self.store._put({"parent": parent, "message": msg_key})
                chain.append((msg_key, parent))
        self._chain_prefix = (list(messages), chain)
        self.store._last_chain = chain
        return parent

    def prepare_edit(self, value: str) -> tuple[str, str | None, bool]:
        """Stage file backup without mutating snapshots/tracked until publish succeeds."""
        with self._transaction():
            self._require_index()
            path = self._path(value)
            name = str(path.relative_to(self.root))
            if secret_file_name(str(path)) is not None:
                return (name, None, True)
            return (name, self._backup(path), False)

    def prepare_edits(self, values: list[str] | tuple[str, ...]) -> list[tuple[str, str | None, bool]]:
        """Stage a multi-file batch of backups in one atomic transaction (for ``apply_patch``)."""
        with self._transaction():
            self._require_index()
            prepared: list[tuple[str, str | None, bool]] = []
            seen: set[str] = set()
            for value in values:
                path = self._path(value)
                name = str(path.relative_to(self.root))
                norm = os.path.normcase(name)
                if norm in seen:
                    continue
                seen.add(norm)
                if secret_file_name(str(path)) is not None:
                    prepared.append((name, None, True))
                else:
                    prepared.append((name, self._backup(path), False))
            return prepared

    def commit_edit(self, prepared: tuple[str, str | None, bool]) -> None:
        """Record a staged edit in snapshots/tracked after file modification commits."""
        self.commit_edits([prepared])

    def commit_edits(self, prepared_batch: list[tuple[str, str | None, bool]] | tuple[tuple[str, str | None, bool], ...]) -> None:
        """Atomically record a multi-file batch of edits in snapshots/tracked."""
        if not prepared_batch:
            return
        recorded_owners: list[str] = []
        with self._transaction():
            for name, backup_name, is_secret in prepared_batch:
                if is_secret:
                    # 凭据文件不做检查点（2026-11-17 审计 H-4）：备份是原文件全量
                    # 明文副本，落在项目内、无 ACL；撤销时不恢复它也比复制一份安全。
                    self.tracked.pop(name, None)
                    continue
                # Checkpoints are created before a user turn. Files first touched later
                # were unchanged at all earlier checkpoints, so fill their baselines.
                for snapshot in self.snapshots:
                    if name not in snapshot.skipped:
                        snapshot.backups.setdefault(name, backup_name)
                self.tracked[name] = backup_name
                recorded_owners.append(name)
            self.save()
            if self.session_id and recorded_owners:
                from .artifacts import record_workspace_file_owner
                for name in recorded_owners:
                    try:
                        record_workspace_file_owner(self.root, self._path(name), self.session_id)
                    except (OSError, ValueError):
                        pass

    def track_edit(self, value: str) -> None:
        with self._transaction():
            self._track_edit(value)

    def _track_edit(self, value):
        self._require_index()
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
            if name not in snapshot.skipped:
                snapshot.backups.setdefault(name, backup)
        self.tracked[name] = backup
        self.save()
        if self.session_id:
            from .artifacts import record_workspace_file_owner
            record_workspace_file_owner(self.root, path, self.session_id)

    def mark_compacted(self) -> None:
        """Mark existing snapshots as pre-compaction so post-compaction edit/recall indices don't collide."""
        with self._transaction():
            changed = [snapshot for snapshot in self.snapshots if not snapshot.compacted]
            if not changed:
                return
            try:
                for snapshot in changed:
                    snapshot.compacted = True
                self.save()
            except BaseException:
                for snapshot in changed:
                    snapshot.compacted = False
                raise

    def snapshot_for_history_index(self, index: int) -> int | None:
        """定位“第 index 条历史消息发出前”的那个检查点，找不到返回 None。

        优先使用入列前的快照，入列后补建的快照只作兜底。有明确锚点时，
        不能把下一轮的快照借给上一条消息。撤回再发会复用
        消息下标，同一类匹配只取最新的。老会话的索引里没有 message_count，
        这里沿消息链补数（结果按引用缓存，同一条链只走一遍磁盘）。
        """
        if index < 0:
            return None
        with self._lock:
            fallback = None
            for idx in range(len(self.snapshots) - 1, -1, -1):
                snapshot = self.snapshots[idx]
                if snapshot.compacted or snapshot.detached or snapshot.anchor_index not in (None, index):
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

    def preview_rewind(self, index: int, *, for_message=False, count_lines=True,
                       target: Message | None = None) -> RewindPreview | None:
        """Pin checkpoint and preimages together. Absent, empty and unreadable are distinct."""
        with self._lock:
            self._require_index()
            message_index = index if for_message else None
            if for_message:
                index = self.snapshot_for_history_index(index)
                if index is None:
                    return None
            if not -len(self.snapshots) <= index < len(self.snapshots):
                raise ValueError("检查点已失效，请重新选择")
            snapshot = self.snapshots[index]
            stamp = self._stamp
            backups = dict(snapshot.backups)
        versions = {}
        changes = []
        for name, backup in backups.items():
            path = self._path(name)
            after = self._read_target(path)
            versions[path] = self._version(after)
            before = self._read_backup(backup) if backup is not None else None
            if before == after:
                continue
            added = removed = 0
            if count_lines:
                # Bytes decide whether to offer restoration. Counts are just a display hint.
                a, b = (before or b"").splitlines(), (after or b"").splitlines()
                for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes():
                    if tag != "equal":
                        added += j2 - j1
                        removed += i2 - i1
            changes.append((name, added, removed))
        return RewindPreview(index, snapshot, stamp, backups, versions, tuple(changes), message_index, target)

    def summarize_changes(self, index: int) -> list[tuple[str, int, int]]:
        with self._lock:
            if not -len(self.snapshots) <= index < len(self.snapshots):
                return []
        return list(self.preview_rewind(index).changes)

    def rewind(self, index: int | RewindPreview, *, restore_files: bool = True,
               commit_messages=None) -> tuple[list[str], list[Message]]:
        with self._transaction(rewind=True), ExitStack() as locks:
            preview = index if isinstance(index, RewindPreview) else None
            if preview is not None:
                index = preview.index
                if (not -len(self.snapshots) <= index < len(self.snapshots)
                        or self.snapshots[index] is not preview.snapshot
                        or self._stamp != preview.stamp or preview.snapshot.backups != preview.backups):
                    raise ValueError("检查点已变化，请重新预览后再撤回")
            if restore_files:
                if self.snapshots[index].skipped:
                    logging.getLogger(__name__).warning("回滚保留未备份文件：%s", "、".join(sorted(self.snapshots[index].skipped)))
                for name in sorted(self.snapshots[index].backups):
                    locks.enter_context(file_lock(self._path(name)))
            return self._rewind(index, restore_files=restore_files, preview=preview, commit_messages=commit_messages)

    def _read_backup(self, name: str) -> bytes:
        if not isinstance(name, str) or not re.fullmatch(r"[0-9a-f]{64}\.bak", name):
            raise ValueError("检查点备份无效")
        backup = self.directory / name
        if not backup.resolve().is_relative_to(self._resolved_dir):
            raise ValueError("备份路径越界")
        with win_long_path(backup).open("rb") as source:
            content = source.read(MAX_EDIT_BYTES + 1)
        if len(content) > MAX_EDIT_BYTES or hashlib.sha256(content).hexdigest() + ".bak" != name:
            raise ValueError("检查点文件备份校验失败")
        return content

    def _restore_backup(self, path: Path, name: str | None) -> None:
        if name is None:
            win_long_path(path).unlink(missing_ok=True)
        else:
            atomic_write_bytes(path, self._read_backup(name))

    @contextmanager
    def _restore_files(self, targets, versions=None):
        """Stage all preimages before publication and retain them through index commit."""
        created: set[str] = set()
        applied = []
        failed = []
        try:
            prepared = []
            for path, target in targets:
                before = self._stage_backup(path, created=created)
                if versions is not None and (path not in versions or before != versions[path]):
                    raise ValueError(f"{path.name} 在确认期间已变化，请重新预览后再还原")
                if before != target:
                    prepared.append((path, before, target))
            for path, before, target in prepared:
                self._restore_backup(path, target)
                applied.append((path, before))
            yield [str(path.relative_to(self.root)) for path, _ in applied]
        except BaseException as exc:
            for path, before in reversed(applied):
                try:
                    self._restore_backup(path, before)
                except Exception:
                    failed.append(f"{path} ({before or '原文件不存在'})")
                    logging.getLogger(__name__).exception("无法撤回检查点恢复操作 %s", path)
            if failed:
                raise OSError(f"部分文件回滚失败，已保留备份目录 {self.directory}，请核对 " + "、".join(failed)) from exc
            raise
        finally:
            if created and not failed:
                self._collect_orphan_backups(created)

    def _rewind(self, index, *, restore_files, preview=None, commit_messages=None):
        snapshot = self.snapshots[index]
        messages = snapshot.rewind_messages(preview.message_index if preview else None, preview.target if preview else None)
        versions = preview.versions if preview and restore_files else None
        targets: dict[Path, str | None] = {}
        if restore_files:
            # Validate every path and backup before making changes.
            from .artifacts import find_foreign_file_owner
            for name, backup_name in snapshot.backups.items():
                path = self._path(name)
                if path in targets or secret_file_name(str(path)) is not None:
                    raise ValueError("检查点包含重复路径或凭据文件，已取消还原")
                if self.session_id and win_long_path(path).exists():
                    foreign = find_foreign_file_owner(self.root, path, self.session_id)
                    if foreign is not None:
                        owner = str(foreign.get("session_id") or "")
                        raise ValueError(
                            f"文件 {name} 已被其他会话（{owner}）修改或交付，已取消还原以避免覆盖或删除其他会话的成果"
                        )
                if backup_name is not None:
                    self._read_backup(backup_name)
                targets[path] = backup_name
        if index < 0:
            index += len(self.snapshots)
        retired = {bak for item in self.snapshots[index + 1:] for bak in item.backups.values() if bak}
        retired.update(bak for bak in self.tracked.values() if bak)
        count = len(messages) if commit_messages is not None else None
        with self._restore_files(targets.items(), versions) as changes, self._rewind_index(index, count):
            if commit_messages is not None:
                from .agent.plan import PlanStore
                plan_rewind = (nullcontext() if snapshot.plan is _PLAN_NOT_RECORDED
                               else PlanStore(self.root, self.session_id).rewinding(snapshot.plan))
                with plan_rewind:
                    commit_messages(messages)
        self._chain_prefix = ([], [])
        self.store.collect(s.message_ref for s in self.snapshots)
        self._collect_orphan_backups(retired)
        return changes, messages

    def truncate_conversation(self, messages, *, commit_messages):
        """No matching checkpoint: shorten the archive without touching files or plans."""
        with self._transaction(rewind=True), self._rewind_index(None, len(messages)):
            commit_messages(messages)

    @contextmanager
    def _rewind_index(self, index, message_count):
        # Retain manual recovery points, but never bind a removed turn to a new
        # message at the same position, even if the next checkpoint is disabled.
        kept = self.snapshots if index is None else self.snapshots[:index + 1]
        detached = []
        if message_count is not None:
            # The newest legacy chain also supplies counts for its prefixes.
            for snapshot in reversed(kept):
                if snapshot.compacted or snapshot.detached:
                    continue
                anchor = snapshot.anchor_index if snapshot.anchor_index is not None else self._message_count(snapshot)
                if anchor is not None and anchor >= message_count:
                    detached.append(snapshot)
        if index is None and not detached:
            yield
            return
        previous = self.snapshots, self.tracked
        published = False
        try:
            if index is not None:
                self.snapshots, self.tracked = kept, dict(kept[-1].backups)
            for snapshot in detached:
                snapshot.detached = True
            self.save()
            published = True
            yield
        except BaseException:
            self.snapshots, self.tracked = previous
            for snapshot in detached:
                snapshot.detached = False
            if published:
                try:
                    self.save()
                except Exception as exc:
                    self._index_error = True
                    raise OSError("会话未保存，检查点索引恢复失败，请核对备份目录 " + str(self.directory)) from exc
            raise

    def save(self) -> None:
        with file_lock(self.root), self._lock:
            self._require_index()
            if self._stamp != self._index_stamp():
                raise ValueError("检查点索引已更改，拒绝用旧快照覆盖")
            records = []
            for snapshot in self.snapshots:
                # Migrate legacy inline histories on the next successful save.
                if snapshot._messages is not None:
                    snapshot.message_ref = self.store.save(snapshot._messages)
                    snapshot._messages = None
                record = {"label": snapshot.label, "message_ref": snapshot.message_ref,
                          "message_count": snapshot.message_count, "backups": snapshot.backups}
                if snapshot.plan is not _PLAN_NOT_RECORDED:
                    record["plan"] = snapshot.plan
                if snapshot.skipped:
                    record["skipped"] = sorted(snapshot.skipped)
                if snapshot.compacted:
                    record["compacted"] = True
                records.append(record)
            data = {"version": 2, "tracked": self.tracked, "snapshots": records}
            anchors = [snapshot.anchor_index for snapshot in self.snapshots]
            if any(anchor is not None for anchor in anchors):
                data["message_anchors"] = anchors
            detached = [idx for idx, snapshot in enumerate(self.snapshots) if snapshot.detached]
            if detached:
                data["detached_anchors"] = detached
            atomic_write(self.directory / "checkpoints.json", json.dumps(data, ensure_ascii=False))
            self._indexed = True
            try:
                self._stamp = self._index_stamp()
            except OSError:
                # The atomic replacement is already committed. Force a reload
                # on the next transaction instead of undoing published files.
                self._index_error = True
                logging.getLogger(__name__).warning("检查点已保存，暂时无法读取索引状态", exc_info=True)
