"""Single-owner APScheduler + Playwright service with authenticated loopback RPC."""
from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets
import subprocess  # noqa: F401 (re-exported for tests monkeypatching automation.server.subprocess)
import sys
import threading
import time
import uuid

from apscheduler.events import EVENT_JOB_MISSED
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from filelock import FileLock, Timeout
from sqlalchemy import URL

from . import MAX_RESPONSE_BYTES
from .browser import BrowserWorker
from .errors import AutomationError
from .paths import ensure_home, restrict_to_current_user
from .runner import ServiceWorkers, run_task
from .specs import validate
from .outcomes import RESUMABLE
from .store import Store, task_preview
from .triggers import build_trigger, normalize_spec

_restrict_to_current_user = restrict_to_current_user


def _encode_response(payload, request) -> bytes:
    """Fit whole rows in a list page, preserving the next unread offset."""
    encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    if len(encoded) <= MAX_RESPONSE_BYTES or not payload.get('ok') or request['method'] != 'schedule_list':
        return encoded
    result = dict(payload['result'])
    for records, cursor in (('runs', 'run_offset'), ('tasks', 'task_offset')):
        while len(result[records]) > 1:
            count = len(result[records]) // 2
            result[records] = result[records][:count]
            result['next_' + cursor] = request['arguments'].get(cursor, 0) + count
            encoded = json.dumps({**payload, 'result': result}, ensure_ascii=False).encode('utf-8')
            if len(encoded) <= MAX_RESPONSE_BYTES:
                return encoded
    # A single oversized record cannot be paged safely. Leave its data on disk.
    return json.dumps({'ok': False, 'code': 'response_too_large',
                       'error': '单条任务或执行记录超过响应上限，请按 ID 查询其他记录。'}).encode('utf-8')


class _StreamToLogger:
    def __init__(self, logger: logging.Logger, level: int):
        self._logger = logger
        self._level = level

    def write(self, message: str) -> int:
        if not message:
            return 0
        for line in message.splitlines():
            text = line.strip()
            if text:
                self._logger.log(self._level, text)
        return len(message)

    def flush(self) -> None:
        pass


def _configure_daemon_logging(home: Path) -> RotatingFileHandler:
    log_path = home / 'service.log'
    handler = RotatingFileHandler(str(log_path), maxBytes=2 * 1024 * 1024, backupCount=2, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    daemon_log = logging.getLogger('codepulse.automation.stdio')
    sys.stdout = _StreamToLogger(daemon_log, logging.INFO)  # type: ignore[assignment]
    sys.stderr = _StreamToLogger(daemon_log, logging.ERROR)  # type: ignore[assignment]
    return handler


def _annotate_risk(task: dict) -> dict:
    spec = task.get('spec') if isinstance(task.get('spec'), dict) else {}
    policy = spec.get('execution') if isinstance(spec.get('execution'), dict) else {}
    if policy.get('permission_mode') == 'bypassPermissions':
        task['risk_level'] = 'high'
        task['risk_warning'] = '高危：该无人值守定时任务以 bypassPermissions 模式运行，会跳过全部交互确认。'
    return task


class AutomationService:
    def __init__(self, home):
        self.home = ensure_home(Path(home))
        self.store = Store(self.home)
        self.browser = BrowserWorker(self.home)
        self.lock = threading.RLock()
        self.workers: ServiceWorkers | None = None
        jobs_db = self.home / 'jobs.sqlite3'
        jobstore = SQLAlchemyJobStore(
            url=URL.create('sqlite', database=str(jobs_db)),
            engine_options={'connect_args': {'timeout': 15.0}},
        )
        self._jobstore_engine = jobstore.engine
        try:
            with jobstore.engine.connect() as conn:
                conn.exec_driver_sql('PRAGMA journal_mode=WAL')
                conn.exec_driver_sql('PRAGMA busy_timeout=15000')
        except Exception:
            logging.getLogger(__name__).debug('配置 jobs.sqlite3 WAL 失败', exc_info=True)
        try:
            self.scheduler = BackgroundScheduler(
                executors={'default': ThreadPoolExecutor(10), 'reminders': ThreadPoolExecutor(2)},
                jobstores={'default': jobstore},
                job_defaults={'coalesce': True, 'max_instances': 1, 'misfire_grace_time': 300},
                timezone=timezone.utc,
            )
            self.scheduler.add_listener(self._missed, EVENT_JOB_MISSED)
            for db_name in ('tasks.sqlite3', 'jobs.sqlite3'):
                db_path = self.home / db_name
                if not db_path.exists():
                    db_path.touch()
                _restrict_to_current_user(db_path)
        except Exception:
            self._dispose_jobstore_engine()
            raise

    def start(self):
        self.store.recover_interrupted()
        self.scheduler.start(paused=True)
        self.workers = ServiceWorkers(self.home)
        # Reconcile a crash between definition commit and job-store commit.
        tasks = {task['id']: task for task in self.store.all_tasks()}
        for task in tasks.values():
            try:
                self._expire(task)
            except (ValueError, KeyError, TypeError, LookupError) as exc:
                logging.getLogger(__name__).warning('跳过过期检查失败的任务 %s: %s', task.get('id'), exc)
        for job in self.scheduler.get_jobs():
            task = tasks.get(job.id.split(':')[0])
            if task is None or (':' not in job.id and task['state'] not in {'active', 'paused'}):
                self.scheduler.remove_job(job.id)
            else:
                executor = 'default' if job.kwargs.get('resume_from') else self._executor(task['spec'])
                if job.executor != executor:
                    job.modify(executor=executor)
        for task_id, task in tasks.items():
            if task['state'] not in {'active', 'paused'}:
                continue
            try:
                job = self.scheduler.get_job(task_id)
                if job is None or job.kwargs.get('revision') != task['spec'].get('revision'):
                    self._add(task_id, task['spec'], paused=task['state'] == 'paused')
                elif task['state'] == 'paused' and job.next_run_time is not None:
                    self.scheduler.pause_job(task_id)
                elif task['state'] == 'active' and job.next_run_time is None:
                    self.scheduler.resume_job(task_id)
            except (ValueError, KeyError, TypeError, LookupError) as exc:
                logging.getLogger(__name__).warning('跳过异常定时任务 %s: %s', task_id, exc)
        # Scheduling is a core feature. Retire the previous plugin-wide gate,
        # while preserving each task's own active/paused state.
        (self.home / 'schedule.disabled').unlink(missing_ok=True)
        self.scheduler.resume()

    def _missed(self, event):
        task_id = event.job_id.split(':')[0]
        try:
            task = self.store.get(task_id)
        except ValueError:
            return
        scheduled = ':' not in event.job_id
        once = scheduled and task['spec']['trigger'] == 'date'
        if once and self._parse_utc(task['spec'].get('run_at')) != event.scheduled_run_time:
            # A queued callback for the old date must not end a rescheduled task.
            return
        run_id = self.store.begin(task, scheduled=scheduled)
        if run_id is None:
            return
        self.store.finish(run_id, 'missed', f'错过执行时间 {event.scheduled_run_time.isoformat()}，超过五分钟宽限期，未重放操作。')
        if once:
            self.store.complete_once(task, missed=True)

    @staticmethod
    def _executor(spec):
        return 'reminders' if spec.get('kind') == 'reminder' else 'default'

    def _add(self, task_id, spec, *, paused=False):
        kwargs = {'next_run_time': None} if paused else {}
        return self.scheduler.add_job(run_task, build_trigger(spec), args=[str(self.home), task_id], kwargs={'revision': spec.get('revision')},
                                      id=task_id, name=spec['name'], executor=self._executor(spec), replace_existing=True, **kwargs)

    @staticmethod
    def _parse_utc(value: object) -> datetime | None:
        if not isinstance(value, str) or not value.strip():
            return None
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    def _check_capacity(self, project):
        if self.store.count_tasks(project, live_only=True) < 200:
            return
        # Expiry normally runs when the list is opened. Unattended creation
        # must reclaim expired slots even when no client opened that list.
        for task in self.store.tasks(project):
            self._expire(task)
        if self.store.count_tasks(project, live_only=True) >= 200:
            raise ValueError('当前工作区已有 200 个生效或暂停的任务，请先清理不再需要的任务')

    def _expire(self, task):
        end = self._parse_utc(task['spec'].get('end_at'))
        if task['state'] in {'active', 'paused'} and end is not None and end < datetime.now(timezone.utc):
            self.store.state(task['id'], 'expired')
            task['state'] = 'expired'
            if self.scheduler.get_job(task['id']):
                self.scheduler.remove_job(task['id'])

    def dispatch(self, method, project, arguments):
        from contextlib import nullcontext
        from ..user_scope import UserScope, bind_user_scope

        raw_args = dict(arguments) if isinstance(arguments, dict) else {}
        raw_uid = str(raw_args.pop('_user_id', '') or '').strip()
        raw_tid = str(raw_args.pop('_tenant_id', '') or '').strip()
        user_ctx = (
            bind_user_scope(UserScope(user_id=raw_uid, tenant_id=raw_tid or 'default', role='user'))
            if raw_uid
            else nullcontext()
        )
        with user_ctx:
            return self._dispatch_scoped(method, project, raw_args)

    def _dispatch_scoped(self, method, project, arguments):
        project = str(Path(project).resolve())
        if method == 'health':
            return {'status': 'ok', 'pid': os.getpid(), 'scheduler_running': self.scheduler.running, 'windowless_spawn': True}
        if method == 'shutdown':
            return {'status': 'ok'}
        if method == 'browser_close_all':
            return {'status': 'ok', **self.browser.close_all(interactive_only=bool(arguments.get('interactive_only', True)))}
        if method in {'browser', 'browser_snapshot'}:
            arguments = dict(arguments)
            raw_owner = arguments.pop('_owner', 'interactive')
            owner = 'scheduled' if raw_owner == 'scheduled' else 'interactive'
            session_id = str(arguments.pop('_session_id', 'default') or 'default')
            validate(method, arguments)
            return self.browser.call(project, method, arguments, owner=owner, session_id=session_id)
        if method not in {'schedule', 'schedule_list'}:
            raise ValueError('未知自动化操作')
        arguments = dict(arguments)
        execution = arguments.pop('_execution', None)
        expected_revision = arguments.pop('_expected_revision', None)
        validate(method, arguments)
        stop_after_lock_task_id: str | None = None
        delete_response: dict | None = None
        with self.lock:
            if method == 'schedule_list':
                task_id = arguments.get('task_id')
                task_offset = arguments.get('task_offset', 0)
                tasks = [self.store.get(task_id, project)] if task_id else self.store.tasks(project, offset=task_offset)
                for task in tasks:
                    self._expire(task)
                    _annotate_risk(task)
                    job = self.scheduler.get_job(task['id'])
                    task['next_run_time'] = job.next_run_time.isoformat() if getattr(job, 'next_run_time', None) else None
                if not task_id:
                    tasks = [task_preview(task) for task in tasks]
                limit = arguments.get('run_limit', 30)
                offset = arguments.get('run_offset', 0)
                runs = self.store.runs(project, task_id, run_id=arguments.get('run_id'), offset=offset, limit=limit + 1)
                return {'status': 'ok', 'tasks': tasks, 'runs': runs[:limit],
                        'next_run_offset': offset + limit if len(runs) > limit else None,
                        'next_task_offset': (task_offset + len(tasks) if not task_id
                                             and self.store.count_tasks(project) > task_offset + len(tasks) else None),
                        'service_pid': os.getpid(), 'runs_after_app_exit': True}
            action = arguments['action']
            if action == 'create':
                self._check_capacity(project)
                task_id = uuid.uuid4().hex
                spec = {key: value for key, value in arguments.items() if key != 'action'}
                spec = normalize_spec(spec)
                spec['revision'] = uuid.uuid4().hex
                spec['execution'] = self._execution_policy(execution)
                self.store.put(task_id, project, spec)
                try:
                    self._add(task_id, spec)
                except Exception:
                    self.store.delete(task_id)
                    raise
            else:
                task_id = arguments['task_id']
                task = _annotate_risk(self.store.get(task_id, project))
                spec = task['spec']
                if action == 'update':
                    if task['state'] not in {'active', 'paused'}:
                        self._check_capacity(project)
                    if expected_revision is not None and expected_revision != spec.get('revision'):
                        raise ValueError('任务已被其他操作修改，请重新打开最新详情后再保存')
                    merged = {**spec, **{key: value for key, value in arguments.items() if key not in {'action', 'task_id'}}}
                    if any(key in arguments for key in ('trigger', 'seconds')):
                        merged.pop('anchor', None)
                    merged = normalize_spec(merged)
                    merged['revision'] = uuid.uuid4().hex
                    if execution is not None:
                        merged['execution'] = self._execution_policy(execution)
                    paused = task['state'] == 'paused'
                    # Store the definition before exposing the new runnable job.
                    self.store.put(task_id, project, merged, 'paused' if paused else 'active')
                    try:
                        self._add(task_id, merged, paused=paused)
                    except Exception:
                        self.store.put(task_id, project, spec, task['state'])
                        raise
                elif action == 'delete':
                    # Persist first. Even a trigger already dequeued must re-read
                    # the task before it can run.
                    self.store.delete(task_id)
                    for job in list(self.scheduler.get_jobs()):
                        if job.id == task_id or job.id.startswith(task_id + ':'):
                            try:
                                self.scheduler.remove_job(job.id)
                            except Exception:
                                logging.getLogger(__name__).warning("清理已删除任务的触发器失败 %s", job.id, exc_info=True)
                    if bool(arguments.get('terminate_running', True)):
                        stop_after_lock_task_id = task_id
                    delete_response = {
                        'status': 'ok',
                        'task_id': task_id,
                        'deleted': True,
                        'terminated_runs': 0,
                        'running_may_continue': False,
                    }
                elif action == 'run_now':
                    # Empty string pins legacy specs that predate revision ids.
                    job_kwargs = {'revision': spec.get('revision') or ''}
                    if task['state'] == 'paused':
                        job_kwargs['paused_at'] = task['updated']
                    self.scheduler.add_job(run_task, 'date', args=[str(self.home), task_id, False],
                                           kwargs=job_kwargs,
                                           executor=self._executor(task['spec']),
                                           id=f'{task_id}:manual:run:{uuid.uuid4().hex[:8]}',
                                           run_date=datetime.now(timezone.utc))
                elif action == 'continue_run':
                    runs = self.store.runs(project, task_id, run_id=arguments.get('run_id'), limit=1)
                    previous = runs[0] if runs else None
                    if not previous or previous['status'] not in RESUMABLE:
                        raise ValueError('没有可以续做的中断执行记录')
                    from ..execution import ExecutionJournal
                    journal = ExecutionJournal(project)
                    try:
                        journal.restore(previous['id'])
                    finally:
                        journal.close()
                    job_kwargs = {'resume_from': previous['id'], 'revision': spec.get('revision') or ''}
                    if task['state'] == 'paused':
                        job_kwargs['paused_at'] = task['updated']
                    self.scheduler.add_job(run_task, 'date', args=[str(self.home), task_id, False],
                                           kwargs=job_kwargs,
                                           id=f'{task_id}:manual:continue:{uuid.uuid4().hex[:8]}',
                                           run_date=datetime.now(timezone.utc))
                elif action == 'pause':
                    self.store.state(task_id, 'paused')
                    try:
                        if self.scheduler.get_job(task_id):
                            self.scheduler.pause_job(task_id)
                    except Exception:
                        self.store.state(task_id, task['state'])
                        raise
                    if bool(arguments.get('terminate_running', True)):
                        stop_after_lock_task_id = task_id
                elif action == 'resume':
                    if task['state'] not in {'active', 'paused'}:
                        self._check_capacity(project)
                    end_at = self._parse_utc(spec.get('end_at'))
                    if end_at is not None and end_at <= datetime.now(timezone.utc):
                        raise ValueError('任务有效期已结束，请先更新结束时间')
                    if spec['trigger'] == 'date':
                        run_at = self._parse_utc(spec.get('run_at'))
                        if run_at is not None and run_at <= datetime.now(timezone.utc):
                            raise ValueError('一次性时间已过去，请更新 run_at 或显式 run_now')
                    self.store.state(task_id, 'active')
                    try:
                        if self.scheduler.get_job(task_id):
                            self.scheduler.resume_job(task_id)
                        else:
                            self._add(task_id, spec)
                    except Exception:
                        self.store.state(task_id, task['state'])
                        raise
            if delete_response is None:
                task = _annotate_risk(self.store.get(task_id, project))
                job = self.scheduler.get_job(task_id)
                result_payload = {
                    'status': 'ok',
                    'task': task,
                    'next_run_time': job.next_run_time.isoformat() if getattr(job, 'next_run_time', None) else None,
                    'service_pid': os.getpid(),
                    'runs_after_app_exit': True,
                }
        terminated = 0
        if stop_after_lock_task_id is not None and self.workers is not None and hasattr(self.workers, 'stop_task'):
            terminated = int(self.workers.stop_task(stop_after_lock_task_id) or 0)
        if delete_response is not None:
            delete_response['terminated_runs'] = terminated
            delete_response['running_may_continue'] = bool(
                self.workers is not None
                and getattr(self.workers, 'active_by_task', {}).get(stop_after_lock_task_id or delete_response['task_id'])
            )
            return delete_response
        return result_payload

    @staticmethod
    def _execution_policy(value):
        value = value if isinstance(value, dict) else {}
        mode = value.get('permission_mode', 'default')
        if mode not in {'default', 'acceptEdits', 'bypassPermissions'}:
            raise ValueError('定时执行权限档位无效')
        names = value.get('allowed_tools', ['read', 'find', 'search', 'web_search', 'web_fetch', 'get_weather', 'deliver'])
        if (not isinstance(names, list) or len(names) > 512
                or any(not isinstance(name, str) or len(name) > 200 for name in names)):
            raise ValueError('定时执行工具清单无效')
        from ..model_scope import validate_execution_source
        policy = {'permission_mode': mode, 'allowed_tools': names,
                  'provider_name': str(value.get('provider_name', '')), 'provider_model': str(value.get('provider_model', '')),
                  **validate_execution_source(value)}
        servers = value.get('mcp_servers', {})
        import re
        if (not isinstance(servers, dict) or len(servers) > 100 or any(
                not isinstance(name, str) or len(name) > 200 or not isinstance(fingerprint, str)
                or not re.fullmatch('[a-f0-9]{64}', fingerprint) for name, fingerprint in servers.items())):
            raise ValueError('MCP 服务授权快照无效')
        policy['mcp_servers'] = dict(servers)
        scope = value.get('mcp_tool_scope', 'tools')
        if scope not in {'servers', 'tools'}:
            raise ValueError('MCP 工具授权范围无效')
        policy['mcp_tool_scope'] = scope
        if value.get('reasoning_level'):
            if value['reasoning_level'] not in {'low', 'high', 'max'}:
                raise ValueError('定时执行推理强度无效')
            policy['reasoning_level'] = value['reasoning_level']
        return policy

    def _dispose_jobstore_engine(self) -> None:
        engine = getattr(self, '_jobstore_engine', None)
        if engine is not None:
            self._jobstore_engine = None
            try:
                engine.dispose()
            except Exception:
                logging.getLogger(__name__).debug('释放 jobs.sqlite3 引擎失败', exc_info=True)

    def close(self):
        try:
            if self.workers is not None:
                self.workers.close()
            if self.scheduler.running:
                self.scheduler.shutdown(wait=True)
        finally:
            self._dispose_jobstore_engine()
            if self.workers is not None:
                self.workers.unregister()
            self.browser.close()


def serve(home):
    home = ensure_home(Path(home))
    try:
        with FileLock(str(home / 'service.lock'), timeout=0):
            _serve_locked(home)
    except Timeout:
        return


def _serve_locked(home):
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    log_handler = _configure_daemon_logging(home)
    service = AutomationService(home)
    token = secrets.token_hex(32)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(30.0)

        def log_message(self, *_args):
            pass  # Never log tokens, browser form values or task text.

        def do_POST(self):
            auth = self.headers.get('Authorization', '')
            if (self.path != '/rpc' or self.headers.get('Origin')
                    or not auth.isascii()
                    or not hmac.compare_digest(auth, 'Bearer ' + token)):
                self.send_error(403)
                return
            data = {}
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 128000:
                    raise ValueError('请求超过大小限制')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) or set(data) != {'method', 'project', 'arguments'}:
                    raise ValueError('请求格式无效')
                if not isinstance(data['project'], str) or not isinstance(data['arguments'], dict):
                    raise ValueError('请求参数无效')
                result = service.dispatch(data['method'], data['project'], data['arguments'])
                payload = {'ok': True, 'result': result}
            except Exception as exc:
                # Browser failures contain useful network/locator diagnostics but may
                # also echo form values; expose only safe, structured error codes/hints.
                if isinstance(exc, ValueError):
                    message = str(exc)
                else:
                    import re
                    raw = str(exc) or ''
                    hints: list[str] = []
                    net_m = re.search(r'\bnet::ERR_[A-Z0-9_]+\b', raw)
                    if net_m:
                        hints.append(net_m.group(0))
                    timeout_m = re.search(r'\bTimeout\s+\d+(?:\.\d+)?\s*ms\s+exceeded\b', raw, re.I)
                    if timeout_m:
                        hints.append(timeout_m.group(0))
                    if 'strict mode violation' in raw.lower():
                        hints.append('strict mode violation（定位命中多个元素）')
                    hint_suffix = f"（{'；'.join(hints)}）" if hints else ''
                    message = f'{type(exc).__name__}{hint_suffix}：操作未确认成功。请读取最新页面/任务状态后处理；不要自动重放写操作。'
                payload = {'ok': False, 'error': message[:2000]}
                if isinstance(exc, AutomationError):
                    payload['code'] = exc.code
            encoded = _encode_response(payload, data)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            if isinstance(data, dict) and data.get('method') == 'shutdown' and payload.get('ok'):
                threading.Thread(target=self.server.shutdown, daemon=True).start()

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    endpoint = home / 'endpoint.json'
    temporary = home / 'endpoint.tmp'
    try:
        service.start()
        # 先建空文件并立刻收紧 ACL，再写内容：反过来（先写后收紧）会在继承 ACL
        # 下暴露 token 一个毫秒级窗口（2026-11-18 审计 L-4）。清掉残留再重建，
        # 上次崩溃留下的旧文件可能带着旧内容或旧 ACL。
        temporary.unlink(missing_ok=True)
        temporary.touch(exist_ok=False)
        _restrict_to_current_user(temporary)
        temporary.write_text(json.dumps({'port': server.server_port, 'token': token, 'pid': os.getpid()}), encoding='utf-8')
        # os.replace 在同卷上是 rename，ACL 跟着文件走；Windows 上允许短暂重试以避开杀毒或读取句柄竞争。
        for attempt in range(5):
            try:
                temporary.replace(endpoint)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
        server.serve_forever(poll_interval=.3)
    finally:
        try:
            temporary.unlink(missing_ok=True)
            endpoint.unlink(missing_ok=True)
        finally:
            server.server_close()
            service.close()
            sys.stdout, sys.stderr = orig_stdout, orig_stderr
            logging.getLogger().removeHandler(log_handler)
            log_handler.close()
