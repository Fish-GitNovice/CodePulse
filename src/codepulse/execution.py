"""Durable tool boundaries and evidence, shared by interactive and scheduled runs.

An intent is committed before invoking a tool. An interrupted mutation is never
replayed just because its response is missing. This is deliberately at-most-once
recovery, not a claim that arbitrary external services support exactly-once.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from uuid import uuid4
import weakref


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def stamp():
    return datetime.now(timezone.utc).isoformat()


class RecoveryBlocked(ValueError):
    pass


def mutation_uncertain(result, read_only=False):
    # Only errors known to precede execution are safely retryable. A shell
    # nonzero exit, MCP error, or media error may follow a successful commit.
    safe = {'invalid_arguments', 'invalid_tool_schema', 'unknown_tool', 'permission_denied', 'rule',
            'tool_filtered', 'path_outside_project', 'plan_mode_blocked', 'file_not_found', 'not_a_file',
            'file_exists', 'shell_unavailable', 'shell_start_error', 'process_protected', 'video_generation_not_configured',
            'video_generation_config_error', 'image_generation_not_configured', 'project_instructions_required',
            'automation_precondition', 'local_state_changed', 'user_steering_pending',
            'git_unavailable', 'not_a_repository', 'git_nothing_staged', 'git_conflict',
            'git_dirty_worktree', 'git_remote_missing'}
    return result.is_error and not read_only and result.code not in safe


def result_status(result, read_only=False):
    """The same factual execution state for the journal and UI metadata."""
    if result.code == 'user_steering_pending':
        return 'not_applied'
    return ('uncertain' if mutation_uncertain(result, read_only) else
            'failed' if result.is_error else 'completed')


class ExecutionJournal:
    def __init__(self, project, directory=None):
        self.project = str(Path(project).resolve())
        self.path = Path(directory or Path(project) / '.codepulse') / 'executions.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from .checkpoint_store import MessageStore
        self.messages = MessageStore(self.path.parent / 'execution-history')
        self._messages_lock = threading.Lock()
        self._prefixes = {}
        self._last_prefix = ([], [])
        self._processed_steering: set[str] = set()
        self._local = threading.local()
        self._connections: list[tuple[weakref.ref[threading.Thread], sqlite3.Connection]] = []
        self._live_dbs: set[sqlite3.Connection] = set()
        self._active: dict[sqlite3.Connection, int] = {}
        self._closing: set[sqlite3.Connection] = set()
        self._conn_lock = threading.Lock()
        self._finalizer = weakref.finalize(
            self,
            self._close_connections,
            self._connections,
            self._conn_lock,
            self._live_dbs,
            self._active,
            self._closing,
        )
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS executions (
                    id TEXT PRIMARY KEY, project TEXT NOT NULL, status TEXT NOT NULL,
                    messages TEXT NOT NULL, policy TEXT NOT NULL, report TEXT NOT NULL,
                    updated TEXT NOT NULL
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
            ''')
            db.execute('BEGIN IMMEDIATE')
            if 'arguments' not in {column['name'] for column in db.execute('PRAGMA table_info(steps)')}:
                db.execute("ALTER TABLE steps ADD COLUMN arguments TEXT NOT NULL DEFAULT '{}'")
            if 'payload' not in {column['name'] for column in db.execute('PRAGMA table_info(steering_inputs)')}:
                db.execute("ALTER TABLE steering_inputs ADD COLUMN payload TEXT NOT NULL DEFAULT '{}'")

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
        self._local = threading.local()
        self._close_connections(
            self._connections,
            self._conn_lock,
            self._live_dbs,
            self._active,
            self._closing,
        )

    def _acquire_and_activate(self, timeout: float, local: threading.local) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=timeout, check_same_thread=False)
        db.row_factory = sqlite3.Row
        local.db = db
        dead_conns: list[sqlite3.Connection] = []
        current_ref = weakref.ref(threading.current_thread())
        with self._conn_lock:
            alive = []
            for tref, old_db in self._connections:
                thread = tref()
                if thread is None or not thread.is_alive():
                    self._live_dbs.discard(old_db)
                    if self._active.get(old_db, 0) > 0:
                        self._closing.add(old_db)
                    else:
                        dead_conns.append(old_db)
                else:
                    alive.append((tref, old_db))
            alive.append((current_ref, db))
            self._connections[:] = alive
            self._live_dbs.add(db)
            self._active[db] = self._active.get(db, 0) + 1
        for old_db in dead_conns:
            try:
                old_db.close()
            except sqlite3.Error:
                pass
        return db

    def _release_db(self, db: sqlite3.Connection, local: threading.local) -> None:
        should_close = False
        with self._conn_lock:
            rem = self._active.get(db, 1) - 1
            if rem <= 0:
                self._active.pop(db, None)
                if db in self._closing:
                    self._closing.discard(db)
                    self._live_dbs.discard(db)
                    should_close = True
            else:
                self._active[db] = rem
        if should_close:
            if getattr(local, 'db', None) is db:
                local.db = None
            try:
                db.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def connect(self, *, timeout=10):
        local = self._local
        depth = getattr(local, 'depth', 0)
        db = getattr(local, 'db', None)
        if db is not None:
            with self._conn_lock:
                if db in self._live_dbs:
                    self._active[db] = self._active.get(db, 0) + 1
                else:
                    db = None
                    local.db = None
        if db is None:
            try:
                db = self._acquire_and_activate(timeout, local)
            except sqlite3.ProgrammingError:
                local.db = None
                db = self._acquire_and_activate(timeout, local)
        else:
            try:
                db.execute(f"PRAGMA busy_timeout = {max(0, int(float(timeout) * 1000))}")
            except sqlite3.ProgrammingError:
                self._release_db(db, local)
                local.db = None
                db = self._acquire_and_activate(timeout, local)
        local.depth = depth + 1
        try:
            if depth == 0:
                with db:
                    yield db
            else:
                yield db
        except sqlite3.ProgrammingError:
            local.db = None
            raise
        finally:
            local.depth = depth
            self._release_db(db, local)

    def _gc_lock(self):
        from filelock import FileLock

        self.path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.path.parent / 'journal.gc.lock'), thread_local=False)

    def begin(self, messages, policy, run_id=None):
        run_id = run_id or uuid4().hex
        with self._gc_lock():
            with self.connect() as db:
                db.execute('INSERT INTO executions VALUES (?,?,?,?,?,?,?)',
                           (run_id, self.project, 'running', self._messages(run_id, messages), encoded(policy), '{}', stamp()))
                if policy.get('resumed_from'):
                    db.execute("UPDATE executions SET status='continued',report=?,updated=? WHERE id=? AND project=?",
                               (encoded({'resumed_by': run_id}), stamp(), policy['resumed_from'], self.project))
        return run_id

    def _messages(self, run_id, messages):
        from .sessions import _message_to_dict
        with self._messages_lock:
            previous, tails = self._prefixes.get(run_id, self._last_prefix)
            common = 0
            # Conversation messages are immutable after append; recheck the final
            # shared entry in case a caller amended the most recent message.
            while common < min(len(previous), len(messages)) - 1 and previous[common] is messages[common]:
                common += 1
            while common > 0 and tails[common - 1] not in self.messages.known:
                common -= 1
            tails = tails[:common]
            parent = tails[-1] if tails else None
            for message in messages[common:]:
                parent = self.messages._put({'parent': parent, 'message': self.messages._put(_message_to_dict(message))})
                tails.append(parent)
            snapshot = (list(messages), tails)
            self._prefixes[run_id] = snapshot
            self._last_prefix = snapshot
            return encoded({'tail': parent})

    def prune_completed(self, *, keep: int = 100) -> int:
        """Retain active/resumable runs plus recent finished executions, then GC orphan message blobs."""
        from filelock import FileLock, Timeout

        keep = max(1, int(keep))
        lock = FileLock(str(self.path.parent / 'journal.gc.lock'), thread_local=False)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            return 0
        try:
            with self._messages_lock:
                with self.connect() as db:
                    candidates = [
                        row['id'] for row in db.execute(
                            "SELECT id FROM executions WHERE project=? AND status NOT IN ('running','interrupted') "
                            "ORDER BY updated DESC, rowid DESC LIMIT -1 OFFSET ?",
                            (self.project, keep),
                        ).fetchall()
                    ]
                    if not candidates:
                        return 0
                    cand_set = set(candidates)
                    survivors = db.execute(
                        'SELECT id,policy FROM executions WHERE project=?', (self.project,),
                    ).fetchall()
                    protected: set[str] = set()
                    for row in survivors:
                        if row['id'] not in cand_set:
                            try:
                                parent = json.loads(row['policy']).get('resumed_from')
                            except (TypeError, ValueError, AttributeError):
                                parent = None
                            if isinstance(parent, str) and parent:
                                protected.add(parent)
                    stale = [rid for rid in candidates if rid not in protected]
                    if not stale:
                        return 0
                    marks = ','.join('?' for _ in stale)
                    db.execute(f'DELETE FROM steps WHERE run_id IN ({marks})', stale)
                    db.execute(f'DELETE FROM steering_inputs WHERE run_id IN ({marks})', stale)
                    db.execute(f'DELETE FROM executions WHERE project=? AND id IN ({marks})', [self.project, *stale])
                    rows = db.execute('SELECT messages FROM executions').fetchall()
                tails: list[str] = []
                for row in rows:
                    try:
                        saved = json.loads(row['messages'])
                    except (TypeError, ValueError):
                        continue
                    if isinstance(saved, dict) and isinstance(saved.get('tail'), str) and saved['tail']:
                        tails.append(saved['tail'])
                self.messages.collect(tails)
                known = self.messages.known
                for rid in list(self._prefixes):
                    _, cached_tails = self._prefixes[rid]
                    if cached_tails and cached_tails[-1] not in known:
                        self._prefixes.pop(rid, None)
                if self._last_prefix[1] and self._last_prefix[1][-1] not in known:
                    self._last_prefix = ([], [])
            return len(stale)
        finally:
            lock.release()

    def checkpoint(self, run_id, messages, *, status='running', report=None):
        newly_processed: list[str] = []
        with self._gc_lock():
            with self.connect() as db:
                db.execute('UPDATE executions SET messages=?,status=?,report=?,updated=? WHERE id=? AND project=?',
                           (self._messages(run_id, messages), status, encoded(report or {}), stamp(), run_id, self.project))
                for message in messages:
                    sid = message.steering_id
                    if sid and message.turn_status != 'steering_pending' and sid not in self._processed_steering:
                        db.execute("UPDATE steering_inputs SET status='processed' WHERE id=? AND status='pending'",
                                   (sid,))
                        newly_processed.append(sid)
        if newly_processed:
            with self._messages_lock:
                self._processed_steering.update(newly_processed)
        if status != 'running':
            with self._messages_lock:
                self._prefixes.pop(run_id, None)
            self.prune_completed()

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

    @contextmanager
    def claim(self, run_id):
        from filelock import FileLock, Timeout
        # Hash IDs so user-supplied IDs can never become paths.
        key = hashlib.sha256(run_id.encode()).hexdigest()[:32]
        lock = FileLock(str(self.path.parent / (key + '.execution.lock')), thread_local=False)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            raise RecoveryBlocked('任务仍在运行或正在续做，请先停止或等待结束') from None
        try:
            yield
        finally:
            lock.release()

    def intent(self, run_id, call, read_only):
        fingerprint = hashlib.sha256(encoded([call.tool_name, call.arguments]).encode()).hexdigest()
        with self.connect() as db:
            db.execute('INSERT INTO steps (run_id,tool_id,name,fingerprint,read_only,status,result,updated,arguments) '
                       'VALUES (?,?,?,?,?,?,?,?,?)',
                       (run_id, call.tool_id, call.tool_name, fingerprint, bool(read_only), 'running', None, stamp(),
                        encoded(call.arguments)))

    def complete(self, run_id, call, result):
        # A timeout or arbitrary execution failure may follow a remote commit.
        value = {'content': result.content, 'is_error': result.is_error, 'code': result.code,
                 'verification': result.verification}
        with self.connect() as db:
            step = db.execute('SELECT read_only,name,arguments FROM steps WHERE run_id=? AND tool_id=?',
                              (run_id, call.tool_id)).fetchone()
            db.execute('UPDATE steps SET status=?,result=?,updated=? WHERE run_id=? AND tool_id=?',
                       (result_status(result, bool(step['read_only']) if step else False),
                        encoded(value), stamp(), run_id, call.tool_id))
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
