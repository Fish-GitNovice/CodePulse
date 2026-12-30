"""Bounded task definitions and run reports; no credentials or callable pickles."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid

from filelock import FileLock, Timeout

from ..user_scope import resolve_user_key
from .paths import ensure_home


def task_preview(task):
    """Build a bounded, read-only list representation without mutating the definition."""
    spec = dict(task['spec'])
    prompt = str(spec.get('prompt') or '')
    spec['prompt'] = prompt[:512]
    policy = spec.get('execution')
    tools = policy.get('allowed_tools') if isinstance(policy, dict) else None
    count = len(tools) if isinstance(tools, list) else 0
    if count:
        spec['execution'] = {**policy, 'allowed_tools': tools[:30]}
    return {**task, 'spec': spec, 'is_preview': True,
            'prompt_truncated': len(prompt) > 512, 'tools_truncated': count > 30, 'tool_count': count}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def run_artifacts(raw):
    """产物列表存在 TEXT 里：读坏了当没有，不让一条脏记录废掉整页执行记录。"""
    try:
        items = json.loads(raw or '[]')
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and isinstance(item.get('path'), str) and item['path']]


class Store:
    def __init__(self, home: Path):
        self.home = ensure_home(Path(home))
        self.path = self.home / 'tasks.sqlite3'
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, project TEXT NOT NULL, spec TEXT NOT NULL,
                    state TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT '', user_id TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, project TEXT NOT NULL,
                    name TEXT NOT NULL, started TEXT NOT NULL, finished TEXT,
                    status TEXT NOT NULL, result TEXT NOT NULL DEFAULT '', seen INTEGER NOT NULL DEFAULT 0,
                    artifacts TEXT NOT NULL DEFAULT '[]',
                    tenant_id TEXT NOT NULL DEFAULT '', user_id TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS once_claims (
                    task_id TEXT NOT NULL, revision TEXT NOT NULL, run_at TEXT NOT NULL,
                    run_id TEXT NOT NULL UNIQUE, PRIMARY KEY(task_id,revision,run_at)
                );
                CREATE TABLE IF NOT EXISTS run_specs (
                    run_id TEXT PRIMARY KEY, spec TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS runs_task_time ON runs(task_id, started);
                CREATE INDEX IF NOT EXISTS runs_project ON runs(project, seen);
                CREATE INDEX IF NOT EXISTS runs_started ON runs(started);
                CREATE INDEX IF NOT EXISTS tasks_project_created ON tasks(project, created);
            ''')
            # 老库没有 artifacts / tenant_id / user_id 列：CREATE TABLE IF NOT EXISTS 不会补列，得显式加。
            run_cols = {row['name'] for row in db.execute('PRAGMA table_info(runs)')}
            if 'artifacts' not in run_cols:
                db.execute("ALTER TABLE runs ADD COLUMN artifacts TEXT NOT NULL DEFAULT '[]'")
            if 'tenant_id' not in run_cols:
                db.execute("ALTER TABLE runs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT ''")
            if 'user_id' not in run_cols:
                db.execute("ALTER TABLE runs ADD COLUMN user_id TEXT NOT NULL DEFAULT ''")
            task_cols = {row['name'] for row in db.execute('PRAGMA table_info(tasks)')}
            if 'tenant_id' not in task_cols:
                db.execute("ALTER TABLE tasks ADD COLUMN tenant_id TEXT NOT NULL DEFAULT ''")
            if 'user_id' not in task_cols:
                db.execute("ALTER TABLE tasks ADD COLUMN user_id TEXT NOT NULL DEFAULT ''")
            db.execute("CREATE INDEX IF NOT EXISTS tasks_owner ON tasks(project, tenant_id, user_id)")
            db.execute("CREATE INDEX IF NOT EXISTS runs_owner ON runs(project, tenant_id, user_id)")
            db.execute("CREATE INDEX IF NOT EXISTS completed_history ON runs(project, tenant_id, user_id, started)"
                       " WHERE finished IS NOT NULL")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def put(self, task_id, project, spec, state='active', *, user_id=None, tenant_id=None):
        tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
        with self.connect() as db:
            existing = db.execute('SELECT tenant_id, user_id FROM tasks WHERE id=?', (task_id,)).fetchone()
            if existing is not None and uid and (existing['tenant_id'] != tid or existing['user_id'] != uid):
                raise ValueError('当前工作区没有这个定时任务')
            eff_tid = existing['tenant_id'] if existing is not None and not uid else tid
            eff_uid = existing['user_id'] if existing is not None and not uid else uid
            db.execute('''INSERT INTO tasks(id, project, spec, state, created, updated, tenant_id, user_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET spec=excluded.spec, state=excluded.state, updated=excluded.updated''',
                       (task_id, str(project), json.dumps(spec, ensure_ascii=False), state, utc_now(), utc_now(), eff_tid, eff_uid))

    def get(self, task_id, project=None, *, user_id=None, tenant_id=None):
        tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
        with self.connect() as db:
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        if (
            row is None
            or (project is not None and row['project'] != str(project))
            or (uid and (row['tenant_id'] != tid or row['user_id'] != uid))
        ):
            raise ValueError('当前工作区没有这个定时任务')
        try:
            spec = json.loads(row['spec'])
        except (TypeError, ValueError) as exc:
            raise ValueError('任务配置格式不正确') from exc
        if not isinstance(spec, dict):
            raise ValueError('任务配置格式不正确')
        return {**dict(row), 'spec': spec}

    @staticmethod
    def _decode_rows(rows):
        decoded = []
        for row in rows:
            try:
                spec = json.loads(row['spec'])
            except (TypeError, ValueError):
                continue
            if isinstance(spec, dict):
                decoded.append({**dict(row), 'spec': spec})
        return decoded

    def tasks(self, project, *, user_id=None, tenant_id=None, offset=0):
        tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
        scope = ' AND tenant_id=? AND user_id=?' if uid else ''
        params = (str(project), tid, uid) if uid else (str(project),)
        with self.connect() as db:
            rows = db.execute(
                'SELECT * FROM tasks WHERE project=?' + scope +
                " ORDER BY state IN ('active','paused') DESC, created DESC, id DESC LIMIT 200 OFFSET ?",
                (*params, offset),
            ).fetchall()
        return self._decode_rows(rows)

    def count_tasks(self, project, *, user_id=None, tenant_id=None, live_only=False) -> int:
        clause = " AND state IN ('active','paused')" if live_only else ""
        tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
        with self.connect() as db:
            if uid:
                row = db.execute(
                    'SELECT COUNT(*) AS cnt FROM tasks WHERE project=? AND tenant_id=? AND user_id=?' + clause,
                    (str(project), tid, uid),
                ).fetchone()
            else:
                row = db.execute('SELECT COUNT(*) AS cnt FROM tasks WHERE project=?' + clause, (str(project),)).fetchone()
        return int(row['cnt']) if row is not None else 0

    def all_tasks(self):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM tasks').fetchall()
        return self._decode_rows(rows)

    def state(self, task_id, state, *, user_id=None, tenant_id=None):
        tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
        with self.connect() as db:
            if uid:
                cur = db.execute(
                    'UPDATE tasks SET state=?, updated=? WHERE id=? AND tenant_id=? AND user_id=?',
                    (state, utc_now(), task_id, tid, uid),
                )
                if not cur.rowcount:
                    raise ValueError('当前工作区没有这个定时任务')
            else:
                db.execute('UPDATE tasks SET state=?, updated=? WHERE id=?', (state, utc_now(), task_id))

    def delete(self, task_id, *, user_id=None, tenant_id=None):
        tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
        with self.connect() as db:
            if uid:
                cur = db.execute(
                    'DELETE FROM tasks WHERE id=? AND tenant_id=? AND user_id=?',
                    (task_id, tid, uid),
                )
                if not cur.rowcount:
                    return
            else:
                db.execute('DELETE FROM tasks WHERE id=?', (task_id,))
            db.execute('DELETE FROM once_claims WHERE task_id=?', (task_id,))

    def begin(self, task, *, scheduled=False, queued=False):
        run_id = uuid.uuid4().hex
        name = str(task['spec'].get('name') or '定时任务')
        task_tenant = str(task.get('tenant_id') or '')
        task_user = str(task.get('user_id') or '')
        with self.connect() as db:
            if scheduled:
                # Serialize claiming the run with pause, delete and reschedule.
                db.execute('BEGIN IMMEDIATE')
                current = db.execute('SELECT state,spec FROM tasks WHERE id=?', (task['id'],)).fetchone()
                if (current is None or current['state'] != 'active'
                        or json.loads(current['spec']) != task['spec']):
                    return None
                if task['spec'].get('trigger') == 'date':
                    # Claim and run are committed together, before any side effect.
                    claimed = db.execute('INSERT OR IGNORE INTO once_claims VALUES (?,?,?,?)',
                                         (task['id'], task['spec'].get('revision') or '',
                                          task['spec'].get('run_at') or '', run_id))
                    if not claimed.rowcount:
                        return None
            db.execute(
                'INSERT INTO runs(id,task_id,project,name,started,status,tenant_id,user_id) VALUES (?,?,?,?,?,?,?,?)',
                (run_id, task['id'], task['project'], name, utc_now(), 'queued' if queued else 'running', task_tenant, task_user),
            )
            db.execute('INSERT INTO run_specs VALUES (?,?)', (run_id, json.dumps(task['spec'], ensure_ascii=False)))
        return run_id

    def mark_started(self, run_id):
        with self.connect() as db:
            return db.execute("UPDATE runs SET status='running',started=? WHERE id=? AND status='queued'",
                              (utc_now(), run_id)).rowcount == 1

    def complete_once(self, task, *, missed=False):
        spec = task['spec']
        with self.connect() as db:
            # A pause before the claim wins. After the claim it cannot undo
            # the occurrence or make it eligible for another automatic run.
            db.execute("""UPDATE tasks SET state=?, updated=?
                WHERE id=? AND state IN ('active','paused') AND spec=?
                AND EXISTS (SELECT 1 FROM once_claims
                            WHERE task_id=tasks.id AND revision=? AND run_at=?)""",
                       ('missed' if missed else 'completed', utc_now(), task['id'],
                        json.dumps(spec, ensure_ascii=False), spec.get('revision') or '', spec.get('run_at') or ''))

    def run_spec(self, run_id):
        with self.connect() as db:
            row = db.execute('SELECT spec FROM run_specs WHERE run_id=?', (run_id,)).fetchone()
        if row is None:
            raise ValueError('执行快照不存在')
        try:
            spec = json.loads(row['spec'])
        except (TypeError, ValueError) as exc:
            raise ValueError('执行快照格式不正确') from exc
        if not isinstance(spec, dict):
            raise ValueError('执行快照格式不正确')
        return spec

    def finish(self, run_id, status, result, artifacts=()):
        payload = json.dumps([
            {'path': str(item['path']), 'note': str(item.get('note') or ''),
             **{k: item[k] for k in ('snapshot', 'summary', 'digest') if item.get(k)}}
            for item in artifacts], ensure_ascii=False)
        with self.connect() as db:
            db.execute('UPDATE runs SET finished=?,status=?,result=?,artifacts=? WHERE id=?',
                       (utc_now(), status, str(result), payload, run_id))
            # Limit completed history per project and owner. A busy project must
            # not evict another project's history, or displace active runs.
            db.execute("""DELETE FROM runs WHERE id IN (
                SELECT r.id FROM runs r JOIN runs current
                  ON (r.project, r.tenant_id, r.user_id) =
                     (current.project, current.tenant_id, current.user_id)
                WHERE current.id=? AND r.finished IS NOT NULL
                ORDER BY r.started DESC, r.rowid DESC LIMIT -1 OFFSET 1000
            )""", (run_id,))
            db.execute('DELETE FROM run_specs WHERE run_id NOT IN (SELECT id FROM runs)')

    def runs(self, project, task_id=None, *, user_id=None, tenant_id=None, run_id=None, offset=0, limit=30):
        tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
        clause = ' WHERE project=?'
        params: list[object] = [str(project)]
        if task_id:
            clause += ' AND task_id=?'
            params.append(task_id)
        if run_id is not None:
            clause += ' AND id=?'
            params.append(run_id)
        if uid:
            clause += ' AND tenant_id=? AND user_id=?'
            params.extend((tid, uid))
        with self.connect() as db:
            rows = db.execute('SELECT * FROM runs' + clause + ' ORDER BY started DESC, rowid DESC LIMIT ? OFFSET ?',
                              (*params, limit, offset)).fetchall()
        return [{**dict(row), 'artifacts': run_artifacts(row['artifacts'])} for row in rows]

    def unseen(self, project, *, user_id=None, tenant_id=None):
        tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            if uid:
                rows = db.execute(
                    "SELECT * FROM runs WHERE project=? AND tenant_id=? AND user_id=? AND seen=0 AND status NOT IN ('running','queued') ORDER BY started LIMIT 20",
                    (str(project), tid, uid),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM runs WHERE project=? AND seen=0 AND status NOT IN ('running','queued') ORDER BY started LIMIT 20", (str(project),)).fetchall()
            if rows:
                db.executemany('UPDATE runs SET seen=1 WHERE id=?', [(row['id'],) for row in rows])
            db.execute('COMMIT')
        except Exception:
            try:
                db.execute('ROLLBACK')
            except Exception:
                pass
            raise
        finally:
            db.close()
        return [{**dict(row), 'artifacts': run_artifacts(row['artifacts'])} for row in rows]

    def recover_interrupted(self):
        lock_dir = self.home / 'running'
        lock_dir.mkdir(exist_ok=True)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            live = set()
            running = db.execute("SELECT DISTINCT task_id FROM runs WHERE status IN ('running','queued')").fetchall()
            for item in running:
                task_id = item['task_id']
                if not isinstance(task_id, str) or not task_id.replace("-", "").replace("_", "").isalnum():
                    continue
                try:
                    # The executor acquires its lock before beginning a run. Never
                    # wait for it here while holding the SQLite write transaction.
                    with FileLock(str(lock_dir / f'{task_id}.lock'), timeout=0):
                        db.execute("UPDATE runs SET status='interrupted', finished=?, "
                                   "result='后台服务已重启；上次执行结果无法确认，未自动重试。' "
                                   "WHERE status IN ('running','queued') AND task_id=?", (utc_now(), task_id))
                except (Timeout, OSError):
                    live.add(task_id)
            # A date job disappears from the scheduler as soon as it fires.
            # Never re-create a claimed occurrence, even if finish() won the
            # race against a crash but complete_once() did not.
            rows = db.execute("""SELECT t.id,t.spec,c.revision,c.run_at,r.status
                FROM tasks t JOIN once_claims c ON c.task_id=t.id
                LEFT JOIN runs r ON r.id=c.run_id WHERE t.state IN ('active','paused')""").fetchall()
            for row in rows:
                if row['id'] in live:
                    continue
                try:
                    spec = json.loads(row['spec'])
                except (ValueError, TypeError):
                    continue
                if (isinstance(spec, dict) and spec.get('trigger') == 'date'
                        and (spec.get('revision') or '') == row['revision']
                        and (spec.get('run_at') or '') == row['run_at']):
                    state = 'missed' if row['status'] == 'missed' else 'completed'
                    db.execute('UPDATE tasks SET state=?, updated=? WHERE id=?',
                               (state, utc_now(), row['id']))
