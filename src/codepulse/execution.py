"""Durable tool boundaries and evidence, shared by interactive and scheduled runs.

An intent is committed before invoking a tool. An interrupted mutation is never
replayed just because its response is missing. This is deliberately at-most-once
recovery, not a claim that arbitrary external services support exactly-once.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4
import weakref


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def stamp():
    return datetime.now(timezone.utc).isoformat()


class RecoveryBlocked(ValueError):
    pass


# One marker lock per live process, so a crash leaves evidence that the process
# that owned a run is gone instead of guessing from timestamps.
_OWNER_LOCK_DIR = '.journal-owners'
_owner_tokens: dict[str, tuple[str, object]] = {}
_owner_refs: dict[str, int] = {}
_owner_tokens_lock = threading.Lock()
_reconciled_paths: set[str] = set()
_reconcile_lock = threading.Lock()


def _owner_dir(db_path: Path) -> Path:
    return db_path.parent / _OWNER_LOCK_DIR


def owner_token(db_path: Path) -> str:
    """The token this process uses to advertise that it is alive."""
    key = str(Path(db_path).resolve()).lower()
    with _owner_tokens_lock:
        held = _owner_tokens.get(key)
        if held is not None:
            return held[0]
        from filelock import FileLock
        token = f'{os.getpid()}-{uuid4().hex[:12]}'
        marker = _owner_dir(Path(db_path))
        marker.mkdir(parents=True, exist_ok=True)
        lock = FileLock(str(marker / f'{token}.lock'), thread_local=False)
        lock.acquire(timeout=5)
        _owner_tokens[key] = (token, lock)
        return token


def _retain_owner(db_path: Path) -> str:
    key = str(Path(db_path).resolve()).lower()
    with _owner_tokens_lock:
        _owner_refs[key] = _owner_refs.get(key, 0) + 1
    return key


def _release_owner(db_path: Path, key: str) -> None:
    with _owner_tokens_lock:
        remaining = _owner_refs.get(key, 0) - 1
        if remaining > 0:
            _owner_refs[key] = remaining
            return
        _owner_refs.pop(key, None)
        held = _owner_tokens.pop(key, None)
    if held is not None:
        token, lock = held
        try:
            lock.release()
        except Exception:
            pass
        _discard_owner_marker(db_path, token)


def _discard_owner_marker(db_path: Path, token: str) -> None:
    try:
        (_owner_dir(Path(db_path)) / f'{token}.lock').unlink()
    except OSError:
        pass


def reconcile_on_startup(journal: 'ExecutionJournal') -> int:
    """Reconcile abandoned runs once per process, never on every journal build."""
    key = str(Path(journal.path).resolve()).lower()
    with _reconcile_lock:
        if key in _reconciled_paths:
            return 0
        _reconciled_paths.add(key)
    try:
        return journal.reconcile_stale_runs()
    except (sqlite3.Error, OSError):
        with _reconcile_lock:
            _reconciled_paths.discard(key)
        return 0


def owner_alive(db_path: Path, token: str) -> bool:
    """Whether the process that wrote ``token`` still holds its marker lock."""
    from filelock import FileLock, Timeout
    path = _owner_dir(Path(db_path)) / f'{token}.lock'
    if not token or not path.exists():
        return False
    probe = FileLock(str(path), thread_local=False)
    try:
        probe.acquire(timeout=0)
    except Timeout:
        return True
    except OSError:
        return False
    else:
        probe.release()
        return False


def mutation_uncertain(result, read_only=False):
    # Only errors known to precede execution are safely retryable. A shell
    # nonzero exit, MCP error, or media error may follow a successful commit.
    safe = {'invalid_arguments', 'invalid_tool_schema', 'unknown_tool', 'permission_denied', 'rule',
            'approval_expired', 'approval_budget_exhausted',
            'tool_filtered', 'path_outside_project', 'plan_mode_blocked', 'file_not_found', 'not_a_file',
            'file_exists', 'shell_unavailable', 'shell_start_error', 'process_protected', 'video_generation_not_configured',
            'video_generation_config_error', 'image_generation_not_configured', 'project_instructions_required',
            'automation_precondition', 'local_state_changed', 'user_steering_pending', 'already_executed',
            'git_unavailable', 'not_a_repository', 'git_nothing_staged', 'git_conflict',
            'git_dirty_worktree', 'git_remote_missing'}
    return result.is_error and not read_only and result.code not in safe


def result_status(result, read_only=False):
    """The same factual execution state for the journal and UI metadata."""
    if result.code == 'user_steering_pending':
        return 'not_applied'
    return ('uncertain' if mutation_uncertain(result, read_only) else
            'failed' if result.is_error else 'completed')


@dataclass(eq=False)
class _StepWrite:
    write: Callable[[sqlite3.Connection], None]
    small: bool = False
    started: bool = False
    done: bool = False
    error: BaseException | None = None


class ExecutionJournal:
    # MessageStore already gives unreachable blobs a 24-hour grace period.
    # Share the sweep clock across all sessions using this database.
    _SWEEP_INTERVAL = 3600
    _KEEP_COMPLETED = 100

    def __init__(self, project, directory=None):
        self.project = str(Path(project).resolve())
        self.path = Path(directory or Path(project) / '.codepulse') / 'executions.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from filelock import FileLock
        from .checkpoint_store import MessageStore
        from .mutations import path_lock
        lock_path = self.path.parent / 'journal.gc.lock'
        self._local_gc_lock = path_lock(lock_path)
        # Concurrent tools compete for SQLite's single writer. Wake the next
        # local statement at commit instead of relying on busy-handler polling.
        self._step_lock = path_lock(self.path)
        self._step_ready = threading.Condition()
        self._pending_steps: list[_StepWrite] = []
        self._process_gc_lock = FileLock(str(lock_path))
        self.messages = MessageStore(self.path.parent / 'execution-history')
        self._messages_lock = threading.Lock()
        self._prefixes = {}
        self._last_prefix = ([], [])
        self._message_generation = 0
        self._collection = None
        self._processed_steering: set[str] = set()
        self._local = threading.local()
        self._connections: list[tuple[weakref.ref[threading.Thread], sqlite3.Connection]] = []
        self._live_dbs: set[sqlite3.Connection] = set()
        self._active: dict[sqlite3.Connection, int] = {}
        self._closing: set[sqlite3.Connection] = set()
        self._conn_lock = threading.Lock()
        self._owner_key = _retain_owner(self.path)
        self._owner_state = [False]
        self._owner_lock = threading.Lock()
        self._finalizer = weakref.finalize(
            self,
            self._finalize_resources,
            self._connections,
            self._conn_lock,
            self._live_dbs,
            self._active,
            self._closing,
            self._owner_state,
            self._owner_lock,
            self.path,
            self._owner_key,
        )
        new_store = not self.path.exists() and not self.messages.directory.exists()
        try:
            with self.connect() as db:
                db.executescript('''
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE IF NOT EXISTS executions (
                        id TEXT PRIMARY KEY, project TEXT NOT NULL, status TEXT NOT NULL,
                        messages TEXT NOT NULL, policy TEXT NOT NULL, report TEXT NOT NULL,
                        updated TEXT NOT NULL, owner TEXT
                    );
                    CREATE TABLE IF NOT EXISTS steps (
                        run_id TEXT NOT NULL, tool_id TEXT NOT NULL, name TEXT NOT NULL,
                        fingerprint TEXT NOT NULL, read_only INTEGER NOT NULL,
                        status TEXT NOT NULL, result TEXT, updated TEXT NOT NULL,
                        PRIMARY KEY(run_id, tool_id)
                    );
                    CREATE INDEX IF NOT EXISTS execution_step_run ON steps(run_id);
                    CREATE TABLE IF NOT EXISTS steering_inputs (
                        id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                        content TEXT NOT NULL, status TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS steering_input_run ON steering_inputs(run_id);
                    CREATE TABLE IF NOT EXISTS journal_maintenance (
                        name TEXT PRIMARY KEY, completed_at REAL NOT NULL, generation INTEGER NOT NULL
                    );
                ''')
                db.execute('BEGIN IMMEDIATE')
                if 'generation' not in {column['name'] for column in db.execute('PRAGMA table_info(journal_maintenance)')}:
                    db.execute('ALTER TABLE journal_maintenance ADD COLUMN generation INTEGER NOT NULL DEFAULT 0')
                # A newly created store cannot yet have any day-old orphans.
                db.execute(
                    "INSERT OR IGNORE INTO journal_maintenance (name, completed_at, generation) "
                    "VALUES ('messages', ?, 0)",
                    (time.time() if new_store else 0.,),
                )
                if 'owner' not in {column['name'] for column in db.execute('PRAGMA table_info(executions)')}:
                    db.execute('ALTER TABLE executions ADD COLUMN owner TEXT')
                step_columns = {column['name'] for column in db.execute('PRAGMA table_info(steps)')}
                if 'arguments' not in step_columns:
                    db.execute("ALTER TABLE steps ADD COLUMN arguments TEXT NOT NULL DEFAULT '{}'")
                if 'approval' not in step_columns:
                    db.execute("ALTER TABLE steps ADD COLUMN approval TEXT")
                if 'approval_code' not in step_columns:
                    db.execute("ALTER TABLE steps ADD COLUMN approval_code TEXT")
                if 'approved_at' not in step_columns:
                    db.execute("ALTER TABLE steps ADD COLUMN approved_at REAL")
                if 'payload' not in {column['name'] for column in db.execute('PRAGMA table_info(steering_inputs)')}:
                    db.execute("ALTER TABLE steering_inputs ADD COLUMN payload TEXT NOT NULL DEFAULT '{}'")
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _finalize_resources(
        connections: list[tuple[weakref.ref[threading.Thread], sqlite3.Connection]],
        lock: threading.Lock,
        live_dbs: set[sqlite3.Connection],
        active: dict[sqlite3.Connection, int],
        closing: set[sqlite3.Connection],
        owner_state: list[bool],
        owner_lock: threading.Lock,
        path: Path,
        owner_key: object,
    ) -> None:
        ExecutionJournal._close_connections(connections, lock, live_dbs, active, closing)
        with owner_lock:
            if owner_state[0]:
                return
            owner_state[0] = True
        _release_owner(path, owner_key)

    @staticmethod
    def _close_connections(
        connections: list[tuple[weakref.ref[threading.Thread], sqlite3.Connection]],
        lock: threading.Lock,
        live_dbs: set[sqlite3.Connection],
        active: dict[sqlite3.Connection, int],
        closing: set[sqlite3.Connection],
    ) -> None:
        to_close: list[sqlite3.Connection] = []
        with lock:
            items = list(connections)
            connections.clear()
            for _tref, db in items:
                live_dbs.discard(db)
                if active.get(db, 0) > 0:
                    closing.add(db)
                else:
                    to_close.append(db)
        for db in to_close:
            try:
                db.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        self._finalize_resources(
            self._connections,
            self._conn_lock,
            self._live_dbs,
            self._active,
            self._closing,
            self._owner_state,
            self._owner_lock,
            self.path,
            self._owner_key,
        )

    def _borrow_db(self, timeout: float) -> sqlite3.Connection:
        # asyncio.to_thread may switch workers on every tool boundary. Keep
        # using the most recently committed WAL connection when it is idle.
        # A simultaneous borrower never waits for or shares an active handle.
        with self._conn_lock:
            db = next((conn for _, conn in reversed(self._connections)
                       if conn not in self._active), None)
            if db is not None:
                self._active[db] = 1
        if db is not None:
            try:
                db.execute(f"PRAGMA busy_timeout = {max(0, int(float(timeout) * 1000))}")
                return db
            except sqlite3.ProgrammingError:
                # A caller may have explicitly closed the borrowed connection.
                self._release_db(db, discard=True)
            except BaseException:
                self._release_db(db, discard=True)
                raise

        db = sqlite3.connect(self.path, timeout=timeout, check_same_thread=False)
        db.row_factory = sqlite3.Row
        with self._conn_lock:
            self._connections.append((weakref.ref(threading.current_thread()), db))
            self._live_dbs.add(db)
            self._active[db] = 1
        return db

    def _release_db(self, db: sqlite3.Connection, *, discard: bool = False) -> None:
        to_close = []
        with self._conn_lock:
            self._active.pop(db, None)
            # Retire idle handles left by workers that have since exited.
            retained = []
            for ref, other in self._connections:
                if other is db:
                    continue
                owner = ref()
                if other not in self._active and (owner is None or not owner.is_alive()):
                    self._live_dbs.discard(other)
                    to_close.append(other)
                else:
                    retained.append((ref, other))
            if discard or db in self._closing:
                self._closing.discard(db)
                self._live_dbs.discard(db)
                to_close.append(db)
            else:
                retained.append((weakref.ref(threading.current_thread()), db))
            self._connections[:] = retained
        for conn in to_close:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def connect(self, *, timeout=10):
        local = self._local
        db = getattr(local, 'db', None)
        if db is not None:
            # Nested operations participate in the caller's transaction.
            yield db
            return
        db = self._borrow_db(timeout)
        local.db = db
        discard = False
        try:
            with db:
                yield db
        except sqlite3.Error:
            discard = True
            raise
        finally:
            local.db = None
            self._release_db(db, discard=discard)

    @contextmanager
    def _gc_lock(self):
        directory = self.path.parent
        if not directory.is_dir():
            directory.mkdir(parents=True, exist_ok=True)
        # Local sessions can wake on release instead of polling the OS lock.
        # Reuse the lock object, acquiring and releasing the OS lock each time.
        with self._local_gc_lock, self._process_gc_lock:
            yield

    def begin(self, messages, policy, run_id=None):
        run_id = run_id or uuid4().hex
        with self._gc_lock():
            with self.connect() as db:
                db.execute('INSERT INTO executions (id,project,status,messages,policy,report,updated,owner) '
                           'VALUES (?,?,?,?,?,?,?,?)',
                           (run_id, self.project, 'running', self._messages(db, run_id, messages), encoded(policy), '{}',
                            stamp(), owner_token(self.path)))
                if policy.get('resumed_from'):
                    db.execute("UPDATE executions SET status='continued',report=?,updated=? WHERE id=? AND project=?",
                               (encoded({'resumed_by': run_id}), stamp(), policy['resumed_from'], self.project))
        return run_id

    def _sync_generation(self, db):
        # Another journal may have swept a completed conversation. Its hashes
        # must not be treated as evidence of files on disk.
        generation = db.execute("SELECT generation FROM journal_maintenance WHERE name='messages'").fetchone()[0]
        if generation != self._message_generation:
            self.messages.known.clear()
            self._prefixes.clear()
            self._last_prefix = ([], [])
            self._collection = None
            self._message_generation = generation

    def _messages(self, db, run_id, messages):
        from .sessions import _message_to_dict
        with self._messages_lock:
            self._sync_generation(db)
            previous, tails = self._prefixes.get(run_id, self._last_prefix)
            common = 0
            # Conversation messages are immutable after append; recheck the final
            # shared entry in case a caller amended the most recent message.
            shared_limit = min(len(previous), len(messages)) - 1
            while common < shared_limit and previous[common] is messages[common]:
                common += 1
            while common > 0 and tails[common - 1] not in self.messages.known:
                common -= 1
            tails = tails[:common]
            parent = tails[-1] if tails else None
            with self.messages.checked_dir():
                for message in messages[common:]:
                    parent = self.messages.put_journal_node(parent, _message_to_dict(message))
                    tails.append(parent)
            snapshot = (list(messages), tails)
            self._prefixes[run_id] = snapshot
            self._last_prefix = snapshot
            return encoded({'tail': parent})

    def prune_completed(self, *, keep: int = _KEEP_COMPLETED, automatic: bool = False) -> int:
        """Retain active/resumable runs plus recent finished executions, then GC orphan message blobs."""
        from filelock import FileLock, Timeout

        keep = max(1, int(keep))
        lock = FileLock(str(self.path.parent / 'journal.gc.lock'), thread_local=False)
        if not self._local_gc_lock.acquire(blocking=False):
            return 0
        try:
            try:
                lock.acquire(timeout=0)
            except Timeout:
                return 0
            with self._messages_lock:
                with self.connect() as db:
                    count, rows = self._prune_rows(db, keep, automatic=automatic)
                if rows is not None:
                    self._sweep_messages(rows, automatic=automatic)
                return count
        finally:
            try:
                lock.release()
            finally:
                self._local_gc_lock.release()

    def _prune_rows(self, db, keep, *, automatic):
        """Select retained roots under the writer locks. Never unlink before commit."""
        candidates = [
            row['id'] for row in db.execute(
                "SELECT id FROM executions WHERE project=? AND status NOT IN ('running','interrupted') "
                "ORDER BY updated DESC, rowid DESC LIMIT -1 OFFSET ?",
                (self.project, keep),
            ).fetchall()
        ]
        if not candidates:
            return 0, None
        cand_set = set(candidates)
        survivors = db.execute(
            'SELECT id,policy FROM executions WHERE project=?', (self.project,),
        ).fetchall()
        parent_by_id: dict[str, str] = {}
        for row in survivors:
            try:
                parent = json.loads(row['policy']).get('resumed_from')
            except (TypeError, ValueError, AttributeError):
                parent = None
            if isinstance(parent, str) and parent:
                parent_by_id[row['id']] = parent
        protected: set[str] = set()
        queue = [row['id'] for row in survivors if row['id'] not in cand_set]
        seen_closure: set[str] = set(queue)
        while queue:
            cur_id = queue.pop()
            parent = parent_by_id.get(cur_id)
            if parent:
                protected.add(parent)
                if parent not in seen_closure:
                    seen_closure.add(parent)
                    queue.append(parent)
        stale = [rid for rid in candidates if rid not in protected]
        if not stale:
            return 0, None
        marks = ','.join('?' for _ in stale)
        db.execute(f'DELETE FROM steps WHERE run_id IN ({marks})', stale)
        db.execute(f'DELETE FROM steering_inputs WHERE run_id IN ({marks})', stale)
        db.execute(f'DELETE FROM executions WHERE project=? AND id IN ({marks})', [self.project, *stale])
        if automatic:
            last = db.execute(
                "SELECT completed_at FROM journal_maintenance WHERE name='messages'"
            ).fetchone()
            if last and 0 <= time.time() - last[0] < self._SWEEP_INTERVAL:
                return len(stale), None
        self._sync_generation(db)
        rows = db.execute('SELECT DISTINCT messages FROM executions').fetchall()
        return len(stale), rows

    def _sweep_messages(self, rows, *, automatic):
        from .checkpoint_store import CollectionProgress

        # Always re-read the full set of roots while holding BOTH writer locks.
        # Manual maintenance ignores pending work and checks everything afresh.
        progress = self._collection if automatic else None
        self._collection = None
        if automatic and progress is None:
            progress = CollectionProgress()
        tails = []
        for row in rows:
            try:
                saved = json.loads(row['messages'])
            except (TypeError, ValueError):
                return
            if isinstance(saved, list):  # Legacy inline messages have no blobs.
                continue
            if not isinstance(saved, dict) or 'tail' not in saved:
                return
            tail = saved['tail']
            if tail is not None:
                if not isinstance(tail, str) or not tail:
                    return
                tails.append(tail)

        def publish():
            with self.connect() as db:
                db.execute("UPDATE journal_maintenance SET generation=generation+1, completed_at=0 "
                           "WHERE name='messages'")
            # Even a young cached tail may refer to an expired parent. Keep
            # prefixes only when their whole chain was marked in this pass.
            live = set(tails)
            for rid, (_, cached) in list(self._prefixes.items()):
                if cached and cached[-1] not in live:
                    self._prefixes.pop(rid)
            if self._last_prefix[1] and self._last_prefix[1][-1] not in live:
                self._last_prefix = ([], [])
            self._message_generation += 1

        done = self.messages.collect(tails, progress=progress, before_delete=publish)
        if done is None:
            self._collection = progress
        elif done:
            with self.connect() as db:
                db.execute("UPDATE journal_maintenance SET completed_at=? WHERE name='messages'", (time.time(),))

    def checkpoint(self, run_id, messages, *, status='running', report=None):
        newly_processed: list[str] = []
        sweep_rows = None
        prune_error = None
        nested = getattr(self._local, 'db', None) is not None
        with self._gc_lock():
            with self.connect() as db:
                db.execute('UPDATE executions SET messages=?,status=?,report=?,updated=?,owner=? '
                           'WHERE id=? AND project=?',
                           (self._messages(db, run_id, messages), status, encoded(report or {}), stamp(),
                            owner_token(self.path), run_id, self.project))
                for message in messages:
                    sid = message.steering_id
                    if sid and message.turn_status != 'steering_pending' and sid not in self._processed_steering:
                        db.execute("UPDATE steering_inputs SET status='processed' WHERE id=? AND status='pending'",
                                   (sid,))
                        newly_processed.append(sid)
                if status != 'running' and not nested and db.execute(
                        "SELECT 1 FROM executions WHERE project=? AND status NOT IN ('running','interrupted') "
                        "LIMIT 1 OFFSET ?", (self.project, self._KEEP_COMPLETED),
                ).fetchone() is not None:
                    # Keep the frequent retention DELETEs in the final checkpoint
                    # commit. An optional collection failure must not undo that
                    # checkpoint or publish an uncommitted set of roots.
                    db.execute('SAVEPOINT journal_retention')
                    try:
                        with self._messages_lock:
                            _, sweep_rows = self._prune_rows(db, self._KEEP_COMPLETED, automatic=True)
                    except Exception as exc:
                        if not db.in_transaction:
                            raise
                        db.execute('ROLLBACK TO journal_retention')
                        prune_error = exc
                    db.execute('RELEASE journal_retention')
            if newly_processed:
                with self._messages_lock:
                    # SQLite records the durable state. Only remember a bounded
                    # working set here to avoid redundant conditional updates.
                    if len(self._processed_steering) + len(newly_processed) > 4096:
                        self._processed_steering.clear()
                    self._processed_steering.update(newly_processed[-4096:])
            if status != 'running':
                with self._messages_lock:
                    self._prefixes.pop(run_id, None)
                    if prune_error is not None:
                        raise prune_error
                    if sweep_rows is not None:
                        self._sweep_messages(sweep_rows, automatic=True)

    def accept_steering(self, run_id: str, text: str, *, images=(), attachment_context='') -> str:
        from .llm import Message
        from .sessions import _message_to_dict
        payload = _message_to_dict(Message('user', text, images=list(images), attachment_context=attachment_context))
        identity = uuid4().hex
        # A busy journal must leave the draft intact, not freeze the GUI.
        with self.connect(timeout=0.25) as db:
            run = db.execute('SELECT status FROM executions WHERE id=? AND project=?',
                             (run_id, self.project)).fetchone()
            if run is None or run['status'] != 'running':
                return ''
            db.execute("INSERT INTO steering_inputs (id,run_id,content,status,payload) VALUES (?,?,?,'pending',?)",
                       (identity, run_id, text, encoded(payload) if images or attachment_context else '{}'))
        return identity

    def reject_steering(self, identity: str) -> None:
        with self.connect(timeout=0.25) as db:
            db.execute("UPDATE steering_inputs SET status='blocked' WHERE id=?", (identity,))

    def interrupt(self, run_id: str) -> int:
        """Record a stopped run: a mutation that was in flight stays unverified.

        Called from the cancellation path, so it is deliberately a synchronous,
        small transaction: it must not be torn by the cancellation it records.
        Read-only steps had no external effect and only need to stop looking busy.
        """
        with self.connect(timeout=5) as db:
            changed = db.execute(
                "UPDATE steps SET status='uncertain',updated=? WHERE run_id=? AND status='running' AND read_only=0",
                (stamp(), run_id),
            ).rowcount
            db.execute("UPDATE steps SET status='not_applied',updated=? "
                       "WHERE run_id=? AND status='running' AND read_only=1", (stamp(), run_id))
            db.execute("UPDATE executions SET status='interrupted',updated=? "
                       "WHERE id=? AND project=? AND status='running'", (stamp(), run_id, self.project))
        with self._messages_lock:
            self._prefixes.pop(run_id, None)
        return changed

    def reconcile_stale_runs(self) -> int:
        """Close runs whose owning process is gone; leave live ones untouched.

        A process advertises itself with a marker lock it holds until exit, so a
        run is only judged abandoned when that lock is actually free. Timestamps
        are never evidence here: a long task in another window is not stale.
        """
        token = owner_token(self.path)
        with self.connect(timeout=1) as db:
            rows = db.execute("SELECT id,owner FROM executions WHERE project=? AND status='running'",
                              (self.project,)).fetchall()
        stale = [row['owner'] for row in rows
                 if row['owner'] and row['owner'] != token and not owner_alive(self.path, row['owner'])]
        abandoned = [row['id'] for row in rows if row['owner'] in set(stale)]
        if not abandoned:
            return 0
        with self.connect(timeout=5) as db:
            for run_id in abandoned:
                # The mutation may have landed before the process died, so it
                # stays pending human verification instead of being replayed.
                db.execute("UPDATE steps SET status='uncertain',updated=? "
                           "WHERE run_id=? AND status='running' AND read_only=0", (stamp(), run_id))
                db.execute("UPDATE steps SET status='not_applied',updated=? "
                           "WHERE run_id=? AND status='running' AND read_only=1", (stamp(), run_id))
                db.execute("UPDATE executions SET status='interrupted',updated=? "
                           "WHERE id=? AND project=? AND status='running'", (stamp(), run_id, self.project))
        for owner in set(stale):
            _discard_owner_marker(self.path, owner)
        return len(abandoned)

    def _blocked_notice(self, run_id: str) -> str:
        try:
            with self.connect(timeout=0.5) as db:
                row = db.execute('SELECT owner,status FROM executions WHERE id=? AND project=?',
                                 (run_id, self.project)).fetchone()
        except sqlite3.Error:
            row = None
        if row is None or row['status'] != 'running':
            return '任务仍在运行或正在续做，请先停止或等待结束'
        if not row['owner']:
            return '任务仍在运行或正在续做，请先停止或等待结束（若确认没有其他窗口在运行，请重启应用完成对账）'
        if owner_alive(self.path, row['owner']):
            return '任务仍在运行或正在续做，请先停止或等待结束'
        return '上次运行的进程已退出，该执行已标记为中断；稍后重试即可续做，未核对的步骤不会被重放。'

    @contextmanager
    def claim(self, run_id):
        from filelock import FileLock, Timeout
        # Hash IDs so user-supplied IDs can never become paths.
        key = hashlib.sha256(run_id.encode()).hexdigest()[:32]
        lock = FileLock(str(self.path.parent / (key + '.execution.lock')), thread_local=False)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            raise RecoveryBlocked(self._blocked_notice(run_id)) from None
        try:
            yield
        finally:
            lock.release()

    @staticmethod
    def _commit_steps(db, batch):
        if len(batch) == 1:
            batch[0].write(db)
            return
        # RELEASE must never commit an individual savepoint. A validation or
        # constraint failure rolls back just that step (including browser edits).
        db.execute('BEGIN IMMEDIATE')
        for request in batch:
            db.execute('SAVEPOINT journal_step')
            try:
                request.write(db)
            except Exception as exc:
                if not db.in_transaction:
                    raise  # e.g. a disk error rolled back the entire transaction
                db.execute('ROLLBACK TO journal_step')
                request.error = exc
            db.execute('RELEASE journal_step')

    def _write_step(self, write, *, small=False):
        db = getattr(self._local, 'db', None)
        if db is not None:
            # The caller owns the surrounding transaction and its rollback.
            write(db)
            return

        request = _StepWrite(write, small=small)
        deadline = time.perf_counter() + 10
        queue = self._pending_steps
        with self._step_ready:
            queue.append(request)
            try:
                while not request.done and queue[0] is not request:
                    # Once selected, the transaction owns the outcome. Never
                    # report a timeout on a write that could still commit.
                    remaining = deadline - time.perf_counter()
                    if not request.started and remaining <= 0:
                        raise sqlite3.OperationalError('database is locked')
                    self._step_ready.wait(None if request.started else remaining)
            except BaseException:
                if not request.started and not request.done:
                    queue.remove(request)
                    self._step_ready.notify_all()
                raise
            if request.done:
                if request.error is not None:
                    raise request.error
                return

        # Only the head borrows a connection. Drain already waiting callers
        # of this journal in FIFO order, without a timer or a worker thread.
        batch = [request]
        try:
            if not self._step_lock.acquire(timeout=max(0, deadline - time.perf_counter())):
                raise sqlite3.OperationalError('database is locked')
            try:
                with self.connect(timeout=max(0, deadline - time.perf_counter())) as db:
                    with self._step_ready:
                        batch = queue[:8]
                        # Drain a burst of small, already queued statements
                        # without making large receipts hold the writer longer.
                        if len(queue) > 8 and all(item.small for item in batch):
                            for item in queue[8:24]:
                                if not item.small:
                                    break
                                batch.append(item)
                        for item in batch:
                            item.started = True
                    self._commit_steps(db, batch)
            finally:
                self._step_lock.release()
        except BaseException as exc:
            for item in batch:
                item.error = exc
            raise
        finally:
            # Neither intent nor completion is acknowledged until the outer
            # FULL commit has returned. A commit failure fails the whole group.
            with self._step_ready:
                del queue[:len(batch)]
                for item in batch:
                    item.done = True
                self._step_ready.notify_all()
        if request.error is not None:
            raise request.error

    def record_approval(self, run_id, call, decision, code, *, read_only=False):
        now = time.time()
        status = 'denied' if decision in {'deny', 'expired', 'unavailable'} else 'awaiting'

        def write(db):
            db.execute(
                'INSERT OR IGNORE INTO steps (run_id,tool_id,name,fingerprint,read_only,status,result,updated,arguments,approval,approval_code,approved_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (run_id, call.tool_id, call.tool_name, '', bool(read_only), status,
                 None, stamp(), encoded(call.arguments), decision, code, now),
            )
            db.execute(
                'UPDATE steps SET approval=?, approval_code=?, approved_at=? WHERE run_id=? AND tool_id=?',
                (decision, code, now, run_id, call.tool_id),
            )

        self._write_step(write, small=True)

    def intent(self, run_id, call, read_only):
        fingerprint = hashlib.sha256(encoded([call.tool_name, call.arguments]).encode()).hexdigest()
        arguments = encoded(call.arguments)

        claimed: list[bool] = []

        def write(db):
            # A duplicate tool_id inside one response must not kill the turn with a
            # raw unique-key error, and a step that already reached a final state
            # must keep it: resume reads those statuses to refuse replays.
            db.execute(
                'INSERT INTO steps (run_id,tool_id,name,fingerprint,read_only,status,result,updated,arguments) '
                'VALUES (?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(run_id,tool_id) DO UPDATE SET '
                'fingerprint=excluded.fingerprint, read_only=excluded.read_only, '
                "arguments=excluded.arguments, status='running', updated=excluded.updated "
                "WHERE steps.status NOT IN ('completed','uncertain','running')",
                (run_id, call.tool_id, call.tool_name, fingerprint, bool(read_only), 'running', None, stamp(),
                 arguments),
            )
            row = db.execute('SELECT status FROM steps WHERE run_id=? AND tool_id=?',
                             (run_id, call.tool_id)).fetchone()
            claimed.append(row is not None and row[0] == 'running')

        self._write_step(write, small=read_only and len(arguments) <= 8192)
        return claimed[0] if claimed else False

    def complete(self, run_id, call, result):
        # A timeout or arbitrary execution failure may follow a remote commit.
        value = {'content': result.content, 'is_error': result.is_error, 'code': result.code,
                 'verification': result.verification}
        model_content = getattr(result, 'model_content', None)
        if model_content is not None:
            value['model_content'] = model_content
        payload = encoded(value)

        simple = not result.is_error and not result.verification

        def write(db):
            # Successful receipts without verification have the same status
            # for reads and writes and cannot reconcile a browser close.
            step = None
            if not simple:
                step = db.execute('SELECT read_only,name,arguments FROM steps WHERE run_id=? AND tool_id=?',
                                  (run_id, call.tool_id)).fetchone()
            db.execute('UPDATE steps SET status=?,result=?,updated=? WHERE run_id=? AND tool_id=?',
                       (result_status(result, bool(step['read_only']) if step else False),
                        payload, stamp(), run_id, call.tool_id))
            if (step and step['name'] == 'browser' and not result.is_error
                    and (result.verification or {}).get('scope') == 'browser_closed'):
                arguments = json.loads(step['arguments'])
                if arguments.get('action') == 'close' and not arguments.get('page_id'):
                    previous = db.execute("SELECT tool_id,arguments FROM steps WHERE run_id=? AND name='browser' "
                                          "AND status IN ('running','uncertain') AND tool_id!=?",
                                          (run_id, call.tool_id)).fetchall()
                    for prior in previous:
                        args = json.loads(prior['arguments'])
                        if args.get('action') == 'open' or (args.get('action') == 'close' and not args.get('page_id')):
                            db.execute("UPDATE steps SET status='superseded',updated=? WHERE run_id=? AND tool_id=?",
                                       (stamp(), run_id, prior['tool_id']))

        self._write_step(write, small=simple and len(payload) <= 8192)

    def get(self, run_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM executions WHERE id=? AND project=?', (run_id, self.project)).fetchone()
            if row is None:
                raise ValueError('当前工作区没有这个执行记录')
            steps = db.execute('SELECT * FROM steps WHERE run_id=? ORDER BY rowid', (run_id,)).fetchall()
            steering = db.execute('SELECT * FROM steering_inputs WHERE run_id=? ORDER BY rowid', (run_id,)).fetchall()
        saved = json.loads(row['messages'])
        messages = self.messages.load(saved['tail']) if isinstance(saved, dict) else saved
        return {**dict(row), 'messages': messages, 'policy': json.loads(row['policy']),
                'report': json.loads(row['report']), 'steps': [dict(step) for step in steps],
                'steering': [dict(item) for item in steering]}

    def list(self):
        with self.connect() as db:
            rows = db.execute('SELECT id,status,updated,report FROM executions WHERE project=? '
                              'ORDER BY updated DESC LIMIT 50', (self.project,)).fetchall()
        return [{**dict(row), 'report': json.loads(row['report'])} for row in rows]

    def resolve(self, run_id, tool_id, disposition):
        """Explicit human command, never exposed as a model tool."""
        if disposition not in {'completed', 'not_applied'}:
            raise ValueError('核对结果只能是 completed 或 not_applied')
        with self.claim(run_id):
            self.get(run_id)
            with self.connect() as db:
                value = encoded({'content': '用户已核对此外部操作完成，续做时不得重复执行。',
                                 'is_error': False, 'code': 'ok',
                                 'verification': {'status': 'passed', 'scope': 'human_confirmation'}}) if disposition == 'completed' else None
                changed = db.execute("UPDATE steps SET status=?,result=?,updated=? WHERE run_id=? AND tool_id=? "
                                     "AND status IN ('running','uncertain') AND read_only=0",
                                     (disposition, value, stamp(), run_id, tool_id)).rowcount
                db.execute("UPDATE executions SET status='interrupted',updated=? WHERE id=? AND status='running'",
                           (stamp(), run_id))
        if not changed:
            raise ValueError('此步骤无需人工核对，或步骤 ID 不存在')

    def restore(self, run_id, *, claimed=False):
        if not claimed:
            with self.claim(run_id):
                return self.restore(run_id, claimed=True)
        from .conversation import Conversation
        from .llm import ToolResultBlock
        from .sessions import _message_from_dict
        run = self.get(run_id)
        if run['status'] == 'continued':
            raise RecoveryBlocked('此记录已续做，请查看新执行：' + run['report'].get('resumed_by', ''))
        # Local static previews are idempotent and live only in this process.
        # A restart must probe/start them again, rather than asking the user
        # to reconcile an obsolete port like an external mutation.
        uncertain = [step for step in run['steps'] if not step['read_only'] and step['name'] != 'start_preview'
                     and step['status'] in {'running', 'uncertain'}]
        if uncertain:
            ids = ', '.join(f"{step['tool_id']} ({step['name']})" for step in uncertain)
            raise RecoveryBlocked('外部操作结果待核对，未重放：' + ids
                                  + '。核实实际状态后使用 /continue resolve <执行ID> <步骤ID> completed|not_applied。')
        if run['status'] in {'completed', 'answered'}:
            raise ValueError('此任务已完成；重复执行请创建新任务')
        messages = [_message_from_dict(message) for message in run['messages']]
        # A rejection can commit before the next conversation checkpoint. Its
        # durable decision wins over an old pending message, including messages
        # originally accepted by an ancestor execution before continuation.
        with self.connect() as db:
            blocked = {message.steering_id for message in messages
                       if message.steering_id and message.turn_status == 'steering_pending'
                       and db.execute("SELECT 1 FROM steering_inputs s JOIN executions e ON e.id=s.run_id "
                                      "WHERE s.id=? AND e.project=? AND s.status='blocked'",
                                      (message.steering_id, self.project)).fetchone()}
        if blocked:
            messages = [message for message in messages if message.steering_id not in blocked]
        # Recover the exact returned results, even if a process died between
        # the tool commit and the normal conversation checkpoint.
        steps = {step['tool_id']: step for step in run['steps']}
        from dataclasses import replace
        from .tool.base import Result
        for index, message in enumerate(messages):
            results = []
            for result in message.tool_results:
                step = steps.get(result.tool_use_id)
                if step and step['result']:
                    durable = Result(**json.loads(step['result']))
                    result = ToolResultBlock(result.tool_use_id, durable.to_content(), durable.is_error,
                                             result.image, step['status'])
                elif step and step['status'] == 'not_applied':
                    result = ToolResultBlock(result.tool_use_id, '用户已核对该操作没有生效，可以按当前授权重试。', True)
                results.append(result)
            if results:
                messages[index] = replace(message, tool_results=results)
        known = {result.tool_use_id for message in messages for result in message.tool_results}
        rebuilt = []
        from .llm import Message
        idx = 0
        while idx < len(messages):
            message = messages[idx]
            rebuilt.append(message)
            missing = []
            for call in message.tool_uses:
                if call.tool_use_id in known:
                    continue
                step = steps.get(call.tool_use_id)
                value = json.loads(step['result']) if step and step['result'] else None
                if step and step['status'] == 'not_applied':
                    value = None
                if value:
                    result = Result(**value)
                    missing.append(ToolResultBlock(call.tool_use_id, result.to_content(), result.is_error,
                                                   execution_status=step['status']))
                else:
                    text = ('此操作已由用户核对为完成，不得重复执行。' if step and step['status'] == 'completed'
                            else '上次执行在此中断；没有确认成功结果，可根据当前状态继续。')
                    missing.append(ToolResultBlock(call.tool_use_id, text, not (step and step['status'] == 'completed')))
            if missing:
                # Merge synthesized missing tool_results into an immediately following
                # user(tool_results) message so Anthropic does not see split user tool_result turns.
                nxt = messages[idx + 1] if idx + 1 < len(messages) else None
                if nxt is not None and nxt.role == 'user' and nxt.tool_results:
                    rebuilt.append(replace(nxt, tool_results=[*nxt.tool_results, *missing]))
                    idx += 2
                    continue
                rebuilt.append(Message('user', '', tool_results=missing))
            idx += 1
        present = {message.steering_id for message in rebuilt if message.steering_id}
        for item in run['steering']:
            if item['status'] == 'pending' and item['id'] not in present:
                payload = json.loads(item.get('payload') or '{}')
                message = _message_from_dict(payload) if payload else Message('user', item['content'])
                rebuilt.append(replace(message, turn_status='steering_pending', steering_id=item['id']))
        return Conversation.from_messages(rebuilt), run

    def completed_mutations(self, run_id):
        cached, visited = {}, set()
        browser_closed = False
        while run_id and run_id not in visited:
            visited.add(run_id)
            run = self.get(run_id)
            for step in reversed(run['steps']):
                if not step['read_only'] and step['status'] == 'completed':
                    if step['name'] == 'browser':
                        args = json.loads(step['arguments'])
                        if args.get('action') == 'close' and not args.get('page_id'):
                            browser_closed = True
                            continue
                        if args.get('action') == 'open' and browser_closed:
                            continue
                    value = json.loads(step['result']) if step['result'] else {
                        'content': '用户已核对完成，续做时未重复执行。', 'is_error': False, 'code': 'ok'}
                    if not value['is_error']:
                        cached.setdefault(step['fingerprint'], value)
            run_id = run['policy'].get('resumed_from')
        return cached

    def restore_completion(self, run_id):
        """Keep unchecked effects pending across process and continuation boundaries."""
        from .llm import ToolCallComplete
        from .tool.base import Result
        from .verification import CompletionTracker
        tracker = CompletionTracker(self.project)
        chain, visited = [], set()
        while run_id and run_id not in visited:
            visited.add(run_id)
            run = self.get(run_id)
            chain.append(run)
            run_id = run['policy'].get('resumed_from')
        for run in reversed(chain):
            ui = run['report'].get('ui_quality', {})
            tracker.ui.active |= bool(ui.get('active'))
            tracker.ui.game |= bool(ui.get('game'))
            tracker.ui.graphics |= bool(ui.get('graphics'))
            calls = {call['tool_use_id']: call for message in run['messages'] for call in message.get('tool_uses', [])}
            recorded = {step['tool_id'] for step in run['steps']}
            for step in run['steps']:
                if not step['result'] or step['status'] == 'not_applied':
                    continue
                arguments = json.loads(step['arguments']) or calls.get(step['tool_id'], {}).get('input', {})
                tracker.observe(ToolCallComplete(step['tool_id'], step['name'], arguments),
                                Result(**json.loads(step['result'])), read_only=bool(step['read_only']))
            # Denied calls never start a tool intent, but remain unresolved
            # until a later successful attempt replaces the same operation.
            for operation in run['report'].get('failed_operations', []):
                if operation['tool_id'] not in recorded:
                    tracker.position += 1
                    tracker.operations[(operation['tool'], operation['target'])] = {
                        **operation, 'position': tracker.position}
        tracker.invalidate_restored_evidence()
        return tracker


def policy_for(agent, *, include_runtime=False):
    from .runtime_services import snapshot_mcp
    names = [d['name'] for d in agent.registry.definitions() if agent._tool_allowed(d['name'])
             and (agent.tool_filter is None or agent.tool_filter(d['name']))]
    policy = {'permission_mode': agent.permission_engine.mode, 'allowed_tools': names,
              'provider_name': getattr(agent.provider, 'name', ''), 'provider_model': agent.provider.model,
              'mcp_servers': snapshot_mcp(agent.cwd, registry=agent.registry)}
    from .model_scope import validate_execution_source
    policy.update(validate_execution_source(getattr(agent, 'model_source', {})))
    if include_runtime:
        policy.update(system_prompt=agent.system, origin=agent.origin, max_iterations=agent.max_iterations)
    return policy
