"""Importable APScheduler entrypoint; every Agent run uses a bounded subprocess."""
from __future__ import annotations

import codecs
from contextlib import contextmanager
import time
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import subprocess
import threading
from typing import Any

from filelock import FileLock, Timeout

from ..child_env import config_search_paths, task_environment
from .spawn import windowless_python
from ..process_runtime import kill_process_tree_sync
from ..secret_guard import redact
from .store import Store
from .notifications import notify


MAX_RESULT_LOGS = 100
MAX_RESULT_LOG_BYTES = 10 * 1024 * 1024
MAX_RESULT_LOGS_TOTAL_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_TASK_TOKENS = 500_000
_GLOBAL_AGENT_SEMAPHORE = threading.BoundedSemaphore(2)


def _prune_result_logs(folder: Path) -> None:
    try:
        items: list[tuple[float, int, Path]] = []
        for path in folder.glob('*.log'):
            try:
                st = path.stat()
            except OSError:
                continue
            items.append((st.st_mtime, st.st_size, path))
        items.sort(key=lambda row: row[0])
        while len(items) > MAX_RESULT_LOGS:
            _, _, stale = items.pop(0)
            stale.unlink(missing_ok=True)
        total = sum(size for _, size, _ in items)
        while items and total > MAX_RESULT_LOGS_TOTAL_BYTES:
            _, size, stale = items.pop(0)
            stale.unlink(missing_ok=True)
            total -= size
    except OSError:
        pass


_LOG_FLUSH_THRESHOLD = 64 * 1024
_LOG_OVERLAP_CHARS = 1024


def _pump_bounded_output(stream, logfile: Path, limit: int = MAX_RESULT_LOG_BYTES) -> None:
    written = 0
    truncated = False
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    pending = ''

    def _write_text(output, text: str) -> None:
        nonlocal written, truncated
        if not text or written >= limit:
            return
        masked, _ = redact(text)
        data = masked.encode('utf-8')
        remaining = limit - written
        if len(data) <= remaining:
            keep = data
        else:
            keep = data[:remaining].decode('utf-8', errors='ignore').encode('utf-8')
        if keep:
            output.write(keep)
            written += len(keep)
        if not truncated and (len(data) > len(keep) or written >= limit):
            output.write(b'\n[log truncated at 10 MiB]\n')
            truncated = True

    try:
        with logfile.open('wb') as output:
            if os.name != 'nt':
                try:
                    os.chmod(logfile, 0o600)
                except OSError:
                    pass
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    pending += decoder.decode(b'', final=True)
                    if pending:
                        _write_text(output, pending)
                        pending = ''
                    break
                if written >= limit:
                    continue
                pending += decoder.decode(chunk, final=False)
                while True:
                    nl = pending.find('\n')
                    if nl >= 0:
                        _write_text(output, pending[:nl + 1])
                        pending = pending[nl + 1:]
                        continue
                    if len(pending) > _LOG_FLUSH_THRESHOLD:
                        upper = max(1, len(pending) - _LOG_OVERLAP_CHARS)
                        cut = max(pending.rfind(' ', 0, upper), pending.rfind('\t', 0, upper))
                        cut = (cut + 1) if cut >= 0 else upper
                        _write_text(output, pending[:cut])
                        pending = pending[cut:]
                        continue
                    break
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


class ServiceWorkers:
    """Keep scheduler jobs serializable while tracking local subprocesses by service home."""

    _services: dict[Path, ServiceWorkers] = {}
    _lock = threading.Lock()

    def __init__(self, home: Path, *, register: bool = True):
        self.home = home.resolve()
        self.stopping = False
        self.active: dict[str, subprocess.Popen] = {}
        self.active_by_task: dict[str, set[str]] = {}
        self._run_task: dict[str, str] = {}
        if register:
            with self._lock:
                self._services[self.home] = self

    @classmethod
    def lookup(cls, home: Path):
        with cls._lock:
            return cls._services.get(home)

    def start(self, run_id, args, *, env, task_id: str | None = None, **kwargs):
        with self._lock:
            if self.stopping:
                return None
            process = subprocess.Popen(args, env=env, **kwargs)
            self.active[run_id] = process
            if task_id:
                self._run_task[run_id] = task_id
                self.active_by_task.setdefault(task_id, set()).add(run_id)
            return process

    def release(self, run_id):
        with self._lock:
            self.active.pop(run_id, None)
            task_id = self._run_task.pop(run_id, None)
            if task_id and task_id in self.active_by_task:
                self.active_by_task[task_id].discard(run_id)
                if not self.active_by_task[task_id]:
                    del self.active_by_task[task_id]

    def stop_task(self, task_id: str, timeout: float = 6.0) -> int:
        with self._lock:
            run_ids = list(self.active_by_task.get(task_id, ()))
            processes = [self.active[rid] for rid in run_ids if rid in self.active]
        stopped = 0
        for process in processes:
            if kill_process_tree_sync(process, timeout=timeout):
                stopped += 1
            else:
                logging.getLogger(__name__).warning("未能确认定时任务进程 %s 已退出", process.pid)
        return stopped

    def close(self):
        with self._lock:
            self.stopping = True
            processes = list(self.active.values())
        for process in processes:
            if not kill_process_tree_sync(process, timeout=3.0):
                logging.getLogger(__name__).warning("未能确认定时任务进程 %s 已退出", process.pid)

    def unregister(self):
        with self._lock:
            if self._services.get(self.home) is self:
                del self._services[self.home]


MAX_QUEUE_SECONDS = 300


class _SkippedRun(Exception):
    pass


@contextmanager
def _execution_slot(workers, end_at):
    """Do not let a busy process pool turn stale jobs into late side effects."""
    until = time.monotonic() + MAX_QUEUE_SECONDS
    while True:
        if workers.stopping:
            raise _SkippedRun('服务正在停止，未启动排队任务。')
        remaining = until - time.monotonic()
        if end_at is not None:
            remaining = min(remaining, (end_at - datetime.now(timezone.utc)).total_seconds())
        if remaining <= 0:
            raise _SkippedRun('排队超过等待时限或任务有效期，已跳过。')
        if _GLOBAL_AGENT_SEMAPHORE.acquire(timeout=min(1.0, remaining)):
            break
    try:
        if time.monotonic() >= until:
            raise _SkippedRun('排队超过等待时限，已跳过。')
        yield
    finally:
        _GLOBAL_AGENT_SEMAPHORE.release()


def run_task(home: str, task_id: str, scheduled: bool = True, revision: str | None = None,
             resume_from: str | None = None, paused_at: str | None = None):
    store = Store(Path(home))
    workers = ServiceWorkers.lookup(store.home) or ServiceWorkers(store.home, register=False)
    if workers.stopping:
        return
    try:
        task = store.get(task_id)
    except ValueError:
        return
    if scheduled and task['spec'].get('revision') != revision:
        return  # A stale trigger cannot execute a newly edited task early.
    lock_path = store.home / 'running' / f'{task_id}.lock'
    lock_path.parent.mkdir(exist_ok=True)
    try:
        with FileLock(str(lock_path), timeout=0):
            try:
                task = store.get(task_id)
            except ValueError:
                return
            # A manual request may explicitly target a paused task. A later pause cancels it.
            def can_start(current):
                if revision is not None and (current['spec'].get('revision') or '') != revision:
                    return False
                if scheduled:
                    return current['state'] == 'active' and current['spec'].get('revision') == revision
                return current['state'] != 'paused' or current['updated'] == paused_at

            if not can_start(task):
                return
            spec = task['spec']
            if resume_from:
                with store.connect() as db:
                    previous = db.execute('SELECT task_id,project FROM runs WHERE id=?', (resume_from,)).fetchone()
                if not previous or previous['task_id'] != task_id or previous['project'] != task['project']:
                    raise ValueError('续做记录与任务不匹配')
                spec = store.run_spec(resume_from)
                task = {**task, 'spec': spec}
            end_at = None
            end_raw = spec.get('end_at')
            if scheduled and isinstance(end_raw, str) and end_raw.strip():
                try:
                    end_at = datetime.fromisoformat(end_raw)
                except (ValueError, TypeError):
                    return  # A malformed expiry cannot authorize a scheduled launch.
                if end_at is not None:
                    if end_at.tzinfo is None:
                        end_at = end_at.replace(tzinfo=timezone.utc)
                    if end_at < datetime.now(timezone.utc):
                        return
            run_id = store.begin(task, scheduled=scheduled, queued=spec['kind'] == 'agent')
            if run_id is None:
                return
            if spec['kind'] == 'reminder':
                store.finish(run_id, 'completed', spec['prompt'])
            else:
                folder = store.home / 'results'
                folder.mkdir(exist_ok=True)
                _prune_result_logs(folder)
                logfile = folder / f'{run_id}.log'
                try:
                    # 无人值守入口没有确认框可问，但配置里写 ${VAR} 就是显式授权：
                    # 只放行这些名字，其余凭据照旧剔除。项目级与用户级两份配置都扫，
                    # 否则"key 只写在 ~/.codepulse/config.yaml"的用法会静默失败。
                    execution_policy = spec.get('execution') if isinstance(spec.get('execution'), dict) else {}
                    model_cfg = execution_policy.get('model_config_path')
                    model_scope = str(execution_policy.get('model_scope') or '').strip().lower()
                    if model_scope == 'global':
                        from ..config import user_config_path
                        config_paths = [user_config_path()]
                    else:
                        config_paths = [p for p in config_search_paths(task['project']) if p]
                    if isinstance(model_cfg, str) and model_cfg.strip():
                        config_paths.append(Path(model_cfg))
                    # execute 子进程会被当前线程同步 wait() 与 kill_process_tree_sync() 回收，
                    # 仅需独立进程组/隐藏窗口即可，不加 CREATE_BREAKAWAY_FROM_JOB（受限 Windows Job
                    # 对象中会触发 WinError 5 导致全部定时任务启动失败）。
                    exec_spawn_kwargs: dict[str, Any] = {}
                    if os.name == 'nt':
                        exec_spawn_kwargs['creationflags'] = (
                            getattr(subprocess, 'CREATE_NO_WINDOW', 0)
                            | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
                        )
                    else:
                        exec_spawn_kwargs['start_new_session'] = True
                    child_env = task_environment(config_paths)
                    child_env['CODEPULSE_AUTOMATION_OWNER'] = 'scheduled'
                    pump_thread = None
                    with _execution_slot(workers, end_at):
                        try:
                            latest_task = store.get(task_id)
                        except ValueError:
                            store.finish(run_id, 'interrupted', '任务在排队等待期间已被删除，未启动。')
                            return
                        if not can_start(latest_task):
                            store.finish(run_id, 'interrupted', '任务在排队等待期间已被暂停或停用，未启动。')
                            return
                        if end_at is not None and datetime.now(timezone.utc) >= end_at:
                            raise _SkippedRun('任务排队期间有效期已结束，已跳过。')
                        if not store.mark_started(run_id):
                            return
                        process = workers.start(
                            run_id,
                            [windowless_python(), '-m', 'codepulse.automation', 'execute', '--home', str(store.home),
                             '--task-id', task_id, '--run-id', run_id] + (['--resume-from', resume_from] if resume_from else []),
                            cwd=task['project'], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env=child_env,
                            task_id=task_id,
                            **exec_spawn_kwargs,
                        )
                        if process is None:
                            store.finish(run_id, 'interrupted', '后台服务正在停止，本次任务未启动。')
                            return
                        if getattr(process, 'stdout', None) is not None:
                            pump_thread = threading.Thread(
                                target=_pump_bounded_output,
                                args=(process.stdout, logfile),
                                name=f'auto-log-{run_id[:8]}',
                                daemon=True,
                            )
                            pump_thread.start()
                        try:
                            process.wait(timeout=spec.get('timeout_seconds', 900))
                        except subprocess.TimeoutExpired:
                            # 整树终止并回收；超时预算与兜底统一走共享实现。
                            kill_process_tree_sync(process)
                            raise
                        finally:
                            workers.release(run_id)
                            if pump_thread is not None:
                                pump_thread.join(timeout=2.0)
                    if workers.stopping:
                        with store.connect() as db:
                            db.execute("UPDATE runs SET status='interrupted',finished=?,result=? "
                                       "WHERE id=? AND status='running'",
                                       (datetime.now(timezone.utc).isoformat(), '后台服务已停止，请核对已执行的操作。', run_id))
                    elif process.returncode:
                        store.finish(run_id, 'failed', f'后台任务进程退出码 {process.returncode}；诊断：{logfile}')
                    else:
                        with store.connect() as db:
                            own_run = db.execute('SELECT status FROM runs WHERE id=?', (run_id,)).fetchone()
                        if own_run is not None and own_run['status'] == 'running':
                            store.finish(run_id, 'failed', '后台进程未保存执行报告，请检查日志：' + str(logfile))
                except _SkippedRun as exc:
                    store.finish(run_id, 'skipped', str(exc))
                except subprocess.TimeoutExpired:
                    store.finish(run_id, 'timeout', f'任务超过 {spec.get("timeout_seconds", 900)} 秒，已停止 Agent 进程。已提交的外部操作可能仍在执行，请核对后再重试。')
                except Exception as exc:
                    logging.getLogger(__name__).exception("后台任务调度执行失败 (%s)", run_id)
                    store.finish(run_id, 'failed', f'{type(exc).__name__}：后台任务运行异常；请检查工作目录和运行日志 {logfile}。')
            if scheduled and spec['trigger'] == 'date':
                store.complete_once(task)
            notification = spec.get('notifications', 'all')
            with store.connect() as db:
                row = db.execute('SELECT status FROM runs WHERE id=?', (run_id,)).fetchone()
            status = row['status'] if row is not None else 'failed'
            if notification == 'all' or (notification == 'important' and status != 'completed'):
                notify(store.home, run_id)
    except Timeout:
        run_id = store.begin(task, scheduled=scheduled)
        if run_id is None:
            return
        store.finish(run_id, 'skipped', '此任务仍在执行，本次触发已跳过，避免重复副作用。')
        if scheduled and task['spec']['trigger'] == 'date':
            store.complete_once(task)


async def execute_agent(home: Path, task_id: str, run_id: str, *, resume_from: str | None = None):
    from ..agent import Agent, AgentOptions, AgentRuntime
    from ..config import ConfigError
    from ..model_scope import load_execution_config, validate_execution_source
    from ..conversation import Conversation
    from ..llm import new_provider, summary_provider_for
    from ..permission import PermissionEngine
    from ..hook import load_with_pending as load_hooks_with_pending
    from ..memory.context_trust import prompt_instructions
    from ..prompt import build_system_prompt, render_skills_catalog
    from ..skills import ActiveSkills, load_catalog_with_pending
    from ..tool import new_default_registry
    from ..tool.load_skill import LoadSkillTool
    from ..execution import ExecutionJournal, RecoveryBlocked
    from ..memory.manager import MemoryManager
    from ..runtime_services import connect_background_mcp

    store = Store(home)
    # Snapshot at the start of this run; editing a task must not change an
    # already launched run's instructions or elevate its permission mode.
    spec = store.run_spec(run_id)
    with store.connect() as db:
        run = db.execute('SELECT task_id,project,tenant_id,user_id FROM runs WHERE id=?', (run_id,)).fetchone()
    if run is None or run['task_id'] != task_id:
        raise ValueError('执行记录与任务不匹配')
    project = run['project']
    run_tenant = str(run['tenant_id'] or '') if 'tenant_id' in run.keys() else ''
    run_user = str(run['user_id'] or '') if 'user_id' in run.keys() else ''
    from contextlib import nullcontext
    from ..user_scope import UserScope, bind_user_scope
    owner_ctx = (
        bind_user_scope(UserScope(user_id=run_user, tenant_id=run_tenant or 'default', role='user'))
        if run_user
        else nullcontext()
    )
    provider = None
    summary_provider = mcp = recovery_lease = hook_engine = None
    owner_ctx.__enter__()
    try:
        journal = ExecutionJournal(project)
        if resume_from:
            with store.connect() as db:
                previous = db.execute('SELECT task_id,project FROM runs WHERE id=?', (resume_from,)).fetchone()
            if not previous or previous['task_id'] != task_id or previous['project'] != project:
                raise RecoveryBlocked('续做记录与当前任务不匹配')
            recovery_lease = journal.claim(resume_from)
            recovery_lease.__enter__()
            conversation, previous_execution = journal.restore(resume_from, claimed=True)
            original = store.run_spec(resume_from)
            if spec.get('execution') != original.get('execution') or spec.get('prompt') != original.get('prompt'):
                raise RecoveryBlocked('续做必须沿用原执行定义和权限快照')
        policy = spec.get('execution', {})
        try:
            config = load_execution_config(project, policy)
        except (ConfigError, ValueError, OSError) as exc:
            raise RecoveryBlocked('模型配置来源不可用，请更新任务并重新选择模型；未回退到其他配置。') from exc
        if resume_from:
            current_policy = store.get(task_id, project)['spec'].get('execution', {})
            if validate_execution_source(policy) != validate_execution_source(current_policy):
                raise RecoveryBlocked('当前任务的模型来源已改变，请重新授权，不能沿用原执行自动续做')
            levels = ['default', 'acceptEdits', 'bypassPermissions']
            policy = dict(policy)
            policy['permission_mode'] = levels[min(levels.index(policy.get('permission_mode', 'default')),
                                                   levels.index(current_policy.get('permission_mode', 'default')))]
            original_servers = policy.get('mcp_servers', {})
            current_servers = current_policy.get('mcp_servers', {})
            if any(current_servers.get(name) != fingerprint for name, fingerprint in original_servers.items()):
                raise RecoveryBlocked('当前任务的 MCP 授权已改变，不能沿用原执行自动续做')
        selected = [item for item in config.providers if
                    item.name == policy.get('provider_name') and item.model == policy.get('provider_model')]
        if (policy.get('provider_name') or validate_execution_source(policy)) and not selected:
            raise RecoveryBlocked('创建任务时的模型连接已改变，请更新任务以重新授权当前模型')
        if not config.providers:
            raise RecoveryBlocked('当前模型配置没有可用连接，请先添加模型后再运行任务')
        from ..reasoning import with_reasoning_level
        provider_config = selected[0] if selected else config.providers[0]
        effective_provider_config = with_reasoning_level(provider_config, policy.get('reasoning_level', ''))
        provider = new_provider(effective_provider_config)
        # 摘要路由到同连接的廉价模型（可选）；无人值守长任务里压缩摘要的占比更高。
        # 必须传套完 reasoning_level 后的有效配置，避免任务开了推理档却漏建关闭思考的摘要连接。
        summary_provider = summary_provider_for(effective_provider_config)
        registry = new_default_registry(project)
        frozen_config_path = validate_execution_source(policy).get('model_config_path')
        if frozen_config_path:
            reviewer = registry.get('review_ui')
            if reviewer is not None:
                reviewer.config_path = frozen_config_path
            for media_tool_name in ('generate_image', 'generate_video'):
                media_tool = registry.get(media_tool_name)
                if media_tool is not None:
                    media_tool.fallback_config = frozen_config_path
                    if policy.get('model_scope') == 'global':
                        media_tool.user_config = frozen_config_path
        mcp, mcp_problems = await connect_background_mcp(project, policy, registry)
        active = ActiveSkills()
        # 无人值守跑不了确认流程：未通过信任门的项目级 Skill 直接排除，
        # 与交互两端「确认后才进目录」保持同一边界（见 skills/trust.py）。
        catalog, _untrusted_skills = load_catalog_with_pending(project)
        registry.register(LoadSkillTool(catalog, active, registry))
        engine = PermissionEngine(project, mode=policy.get('permission_mode', 'default'), sandbox=registry.sandbox)
        blocked = list(mcp_problems)

        async def no_interactive_approval(request):
            blocked.append(request.tool_name)
            return 'deny'

        allowed = policy.get('allowed_tools', ['read', 'find', 'search', 'web_search', 'web_fetch', 'get_weather', 'deliver'])
        if policy.get('mcp_tool_scope') == 'servers':
            allowed = list(set(allowed) | set(registry.external_permission_tools()))
        if resume_from:
            current_allowed = set(current_policy.get('allowed_tools', ['read', 'find', 'search', 'web_search', 'web_fetch', 'get_weather', 'deliver']))
            if current_policy.get('mcp_tool_scope') == 'servers':
                current_allowed.update(registry.external_permission_tools())
            allowed = [name for name in allowed if name in current_allowed]
        denied = ['schedule', 'schedule_list', 'ask_user', 'continue_task']
        allowed = [name for name in allowed if name not in denied]
        # 旧任务清单也要能登记和验收成果。verify_task 内部仍逐项检查
        # read/browser 等原工具权限，开放入口不会扩大任务的读取范围。
        for name in ('deliver', 'verify_task'):
            if name not in allowed:
                allowed.append(name)
        system = build_system_prompt(instructions=prompt_instructions(project),
                                     memory=MemoryManager(project, user_id=run_user or None, tenant_id=run_tenant or None).build_system_reminder(),
                                     skills_catalog=render_skills_catalog(catalog.to_prompt_records()))
        hook_engine, _ = load_hooks_with_pending(project)
        from ..agent.budget import TurnLimits
        defaults = TurnLimits.from_env()
        timeout = int(spec.get('timeout_seconds', 900))
        wall = min(timeout, defaults.task_wall_budget_s or timeout)
        limits = TurnLimits(task_wall_budget_s=wall, max_thinking_tokens_per_request=defaults.max_thinking_tokens_per_request)
        agent = Agent(
            provider,
            registry,
            system,
            options=AgentOptions(
                cwd=project,
                allowed_tools=allowed,
                denied_tools=denied,
                max_iterations=max(1, min(200, int(spec.get('max_iterations', 60)))),
                turn_limits=limits,
            ),
            runtime=AgentRuntime(
                active_skills=active,
                hook_engine=hook_engine,
                permission_engine=engine,
                permission_prompt=no_interactive_approval,
                summary_provider=summary_provider,
            ),
        )
        agent.execution_journal, agent.requested_execution_id = journal, run_id
        if resume_from:
            agent.resume_execution_id = resume_from
            conversation.add_user('用户要求续做原定时任务，保留已完成步骤，先核对实际状态，不得重复已完成或结果未知的外部操作。完成后验收原目标。')
        else:
            conversation = Conversation()
            conversation.add_user('这是用户授权的定时任务。只完成下述目标；无人值守，需要人工确认时说明阻碍，不能扩大授权或创建新的定时任务。\n\n' + spec['prompt'])
        prev_owner = os.environ.get('CODEPULSE_AUTOMATION_OWNER')
        os.environ['CODEPULSE_AUTOMATION_OWNER'] = 'scheduled'
        max_tokens = int(spec.get('max_tokens') or DEFAULT_MAX_TASK_TOKENS)
        max_tokens = max(10_000, min(5_000_000, max_tokens))
        from ..llm.usage_budget import track_usage

        error = None
        outcome = 'failed'
        from contextlib import aclosing
        try:
            with track_usage(max_tokens) as budget:
                async with aclosing(agent.run(conversation)) as stream:
                    async for event in stream:
                        if event.err:
                            error = event.err
                        if event.outcome:
                            outcome = event.outcome
                        if (event.tool and event.tool.result and event.tool.result.is_error
                                and event.tool.result.code in {'permission_denied', 'rule', 'tool_filtered', 'vision_unavailable', 'path_outside_project'}):
                            blocked.append(event.tool.name)
                        if budget.exhausted:
                            cancel = getattr(agent, 'cancel', None)
                            if callable(cancel):
                                cancel()
                            break
        finally:
            if prev_owner is None:
                os.environ.pop('CODEPULSE_AUTOMATION_OWNER', None)
            else:
                os.environ['CODEPULSE_AUTOMATION_OWNER'] = prev_owner
        budget_exceeded = budget.exhausted
        spent_tokens = budget.spent
        from ..agent.runner_helpers import extract_final_text

        answer = extract_final_text(conversation, execution_id=run_id)
        text = answer or '任务未产生可交付的文本结果。'
        report = agent.completion_report
        from ..verification import task_status
        status = task_status(report, blocked=bool(blocked), answer=answer)
        if budget_exceeded:
            status = 'needs_attention'
        elif error:
            status = 'failed'
        elif outcome != 'answered' or status == 'blocked' or mcp_problems:
            status = 'needs_attention'
        text += '\n\n执行记录：' + run_id + '\n验收状态：' + status
        if budget_exceeded:
            text += f'\n已达到单次任务 Token 预算（累计 {spent_tokens} / 上限 {max_tokens}），任务已中止。'
        if budget.unreported:
            text += f'\n另有 {budget.unreported} 次模型请求未报告 Token 用量，累计值不包含这些请求。'
        if report.get('unverified_operations'):
            text += '\n仍有步骤未经成果验收。'
        if blocked:
            text += '\n\n需要人工批准的工具：' + '、'.join(sorted(set(blocked)))
        if error:
            text += '\n\n模型或执行流程失败，请检查模型配置和后台日志。'
        # 无人值守没人看过程区：成品路径得连同这次执行一起存下来，
        # 任务详情页才能像聊天一样把卡片摆出来。
        from ..artifacts import history_artifact_records
        store.finish(run_id, status, text, [
            rec.to_dict() for rec in history_artifact_records(conversation.history, project)
        ])
    except RecoveryBlocked as exc:
        store.finish(run_id, 'needs_attention', str(exc))
    except Exception as exc:
        # Provider exceptions may include request URLs or credentials. Keep the
        # persisted report useful without copying arbitrary exception payloads.
        logging.getLogger(__name__).exception("后台任务 %s 执行失败", run_id)
        store.finish(run_id, 'failed', f'{type(exc).__name__}：任务无法完成，请检查模型连接、依赖、任务授权和工作目录。')
    finally:
        try:
            if hook_engine is not None:
                await hook_engine.drain_on_exit()
        finally:
            try:
                await _close_resources(recovery_lease, mcp, summary_provider, provider)
            finally:
                owner_ctx.__exit__(None, None, None)


async def _close_resources(recovery_lease, mcp, summary_provider, provider):
    from ..runtime_services import close_provider

    if recovery_lease is not None:
        recovery_lease.__exit__(None, None, None)
    for resource in (mcp, summary_provider, provider):
        try:
            if resource is mcp and resource is not None:
                await resource.close()
            else:
                await close_provider(resource)
        except Exception:
            logging.getLogger(__name__).debug("关闭后台任务资源失败", exc_info=True)
