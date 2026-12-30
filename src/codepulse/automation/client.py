"""Authenticated loopback RPC; one detached service shared by desktop and TUI."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from urllib.error import URLError
from urllib.request import HTTPHandler, ProxyHandler, Request, build_opener

from . import MAX_RESPONSE_BYTES
from .paths import automation_home, ensure_home
from .spawn import detach, windowless_python, windows_hidden_process_kwargs
from .errors import AutomationError

_START_LOCK = threading.Lock()
_DEFAULT_BUILD_OPENER = build_opener
_OPENER_LOCK = threading.Lock()
_CACHED_LOOPBACK_OPENER = None


def _loopback_opener():
    """Return a reusable plain-HTTP opener unless a caller monkeypatched build_opener."""
    global _CACHED_LOOPBACK_OPENER
    if build_opener is not _DEFAULT_BUILD_OPENER:
        return build_opener(ProxyHandler({}))
    if _CACHED_LOOPBACK_OPENER is None:
        with _OPENER_LOCK:
            if _CACHED_LOOPBACK_OPENER is None:
                _CACHED_LOOPBACK_OPENER = _DEFAULT_BUILD_OPENER(ProxyHandler({}), HTTPHandler())
    return _CACHED_LOOPBACK_OPENER

# service.log 由守护进程内 RotatingFileHandler(2 MiB × 2 备份) 独立管理；
# service.boot.log 仅承载启动期崩溃 stderr，避免子进程继承 service.log 句柄导致 Windows 轮转锁冲突。
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_BOOT_LOG_BYTES = 256 * 1024


class AutomationUnavailable(RuntimeError):
    pass


def _endpoint(home):
    try:
        data = json.loads((Path(home) / 'endpoint.json').read_text(encoding='utf-8'))
        if (not isinstance(data['port'], int) or not 1 <= data['port'] <= 65535
                or not isinstance(data['token'], str) or len(data['token']) != 64):
            raise ValueError
        return data
    except (OSError, ValueError, KeyError, TypeError):
        raise AutomationUnavailable('自动化后台尚未启动') from None


def request(method, project, arguments=None, *, home=None, timeout=60):
    home = Path(home or automation_home())
    endpoint = _endpoint(home)
    payload = json.dumps({'method': method, 'project': str(Path(project).resolve()), 'arguments': arguments or {}}, ensure_ascii=False).encode('utf-8')
    message = Request(f'http://127.0.0.1:{endpoint["port"]}/rpc', data=payload,
                      headers={'Authorization': 'Bearer ' + endpoint['token'], 'Content-Type': 'application/json'})
    try:
        # Loopback requests must not be sent through system/company HTTP proxies.
        with _loopback_opener().open(message, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise AutomationError('自动化响应超过 32 MiB，请指定 task_id、run_id 或减小 run_limit 分页查询', 'response_too_large')
        result = json.loads(body)
    except AutomationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AutomationError('自动化响应不完整或格式错误', 'invalid_response') from exc
    except (OSError, URLError, ValueError) as exc:
        raise AutomationUnavailable('无法连接自动化后台；请检查后台服务状态') from exc
    if not result.get('ok'):
        raise AutomationError(result.get('error', '自动化操作失败'), result.get('code', 'automation_error'))
    return result['result']


def _resume_legacy_scheduler(home):
    """Retire the plugin-wide pause in an already-running older daemon."""
    marker = home / 'schedule.disabled'
    if not marker.exists():
        return
    try:
        request('schedule_plugin', home, {'enabled': True}, home=home)
    except AutomationError as exc:
        if str(exc) != '未知自动化操作':
            raise
        # Daemons predating that interface never used a plugin-wide pause.
    marker.unlink(missing_ok=True)


def _reuse_live_service(home):
    try:
        health = request('health', home, home=home, timeout=0.5)
    except AutomationUnavailable:
        return None
    if health.get('scheduler_running') and not health.get('windowless_spawn'):
        # Replace older pre-fix daemons so runner/notify spawns also stay windowless.
        try:
            request('shutdown', home, home=home, timeout=1)
        except (AutomationUnavailable, AutomationError):
            return None
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                request('health', home, home=home, timeout=.3)
                time.sleep(.05)
            except AutomationUnavailable:
                break
        return None
    _resume_legacy_scheduler(home)
    return health


def _endpoint_stamp(home: Path) -> tuple[int, int] | None:
    try:
        st = (home / 'endpoint.json').stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def ensure_service(*, home=None, cancel_event: threading.Event | None = None):
    if cancel_event is not None and cancel_event.is_set():
        raise AutomationUnavailable('自动化后台启动已取消')
    home = ensure_home(Path(home or automation_home()))
    stamp_before = _endpoint_stamp(home)
    if health := _reuse_live_service(home):
        return health
    with _START_LOCK:
        if cancel_event is not None and cancel_event.is_set():
            raise AutomationUnavailable('自动化后台启动已取消')
        if _endpoint_stamp(home) != stamp_before:
            if health := _reuse_live_service(home):
                return health
        executable = windowless_python()
        kwargs = windows_hidden_process_kwargs(detached=True)
        boot_log = home / 'service.boot.log'
        try:
            if boot_log.exists() and boot_log.stat().st_size > MAX_BOOT_LOG_BYTES:
                boot_log.write_bytes(b'')
        except OSError:
            pass
        with boot_log.open('ab') as output:
            # 守护进程只运行受信任的调度代码，须保留宿主环境变量，以便 runner.py
            # 启动具体定时任务时由 task_environment(config_paths) 按 ${VAR} 声明精准放行；
            # 若在此处用 filtered_environment() 提前清空，所有定时 Agent 任务的密钥都会丢失。
            detach([executable, '-m', 'codepulse.automation', 'serve', '--home', str(home)],
                   stdout=output, stderr=output, cwd=str(home), **kwargs)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise AutomationUnavailable('自动化后台启动已取消')
            try:
                health = request('health', home, home=home, timeout=.5)
            except AutomationUnavailable:
                if cancel_event is not None:
                    if cancel_event.wait(.1):
                        raise AutomationUnavailable('自动化后台启动已取消') from None
                else:
                    time.sleep(.1)
            else:
                _resume_legacy_scheduler(home)
                return health
        raise AutomationUnavailable(f'自动化后台启动失败；诊断日志：{home / "service.log"}')


def call(method, project, arguments=None, *, home=None):
    ensure_service(home=home)
    # A timed-out mutation must never be retried automatically.
    return request(method, project, arguments, home=home)
