"""从账号菜单直接打开系统浏览器，后台接收 SSO 登录结果。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import threading
import time
import webbrowser
import uuid

from PySide6.QtCore import QObject, Signal
from shiboken6 import isValid

from codepulse.account import AccountStore, BrowserOpenError, LocalServiceUnavailableError, SignCanceled, describe_error
from codepulse.account.protocol import STEP_BROWSER_OPEN, STEP_STATE_RECEIVED, STEP_TOKEN_RECEIVED, STEP_POLL_RETRY


class AccountSessionEvents(QObject):
    """把刷新线程的账号变更和过期事件交给窗口，关窗时解除订阅。"""

    changed = Signal(object)
    expired = Signal()
    external_login = Signal(object)
    _disk_changed = Signal()

    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self._manager = manager
        self._closed = False
        manager.session()
        self._disk_changed.connect(self._reload_external_session)
        self._unsubscribe = [manager.add_listener(self.changed.emit), manager.on_expired(self.expired.emit)]
        self._watcher = manager.storage.watcher(self._disk_changed.emit).start()

    def _reload_external_session(self):
        if self._closed:
            return
        manager = self._manager
        if (not manager.storage.logged_out() and
                manager.storage.revision() == manager.revision("storage_session")):
            return
        previous = manager.session()
        session = manager.restore()
        self.changed.emit(session)
        if session and (previous is None or session.account.identity != previous.account.identity):
            self.external_login.emit(session.account)
        elif previous and session is None:
            self.expired.emit()

    def close(self):
        self._closed = True
        self._watcher.stop()
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()


class BrowserLogin(QObject):
    """不创建窗口、不进入模态事件循环；所有结果通过 Qt 信号回到主线程。"""

    status = Signal(str)
    succeeded = Signal(object)
    failed = Signal(str)
    changed = Signal()
    _step = Signal(int, str, object)
    _done = Signal(int, object)
    _error = Signal(int, str)
    _browser_result = Signal(int, bool)

    def __init__(self, store: AccountStore, parent=None, *, manager=None, opener=None):
        super().__init__(parent)
        self.manager = manager if manager is not None else store.auth
        self.store = store
        self._login_session_id = str(uuid.uuid4())
        self.running = False
        self.auth_url = ""
        self.state = "idle"
        self.last_error = ""
        self._link_deadline = 0.0
        self._opening_browser = False
        self._last_open = 0.0
        provider = getattr(self.manager, "provider", None)
        self._opener = opener or getattr(provider, "open_auth_url", webbrowser.open)
        self._attempt = 0
        self._cancel = threading.Event()
        self._step.connect(self._on_step)
        self._done.connect(self._on_done)
        self._error.connect(self._on_error)
        self._browser_result.connect(self._on_browser_result)

    @property
    def can_resume(self):
        return (self.running and bool(self.auth_url) and self.state in {"waiting", "reconnecting"}
                and time.monotonic() < self._link_deadline)

    @property
    def status_text(self):
        return {"starting_service": "正在启动本地登录服务…", "connecting": "正在打开浏览器…",
                "waiting": "等待浏览器授权", "reconnecting": "连接中断，正在重试…",
                "syncing": "正在同步账号…"}.get(self.state, "无需登录也能使用")

    def _set_state(self, state):
        self.state = state
        self.changed.emit()

    def start(self):
        if self.running:
            if self.can_resume and not self._opening_browser and time.monotonic() - self._last_open >= 1:
                self._opening_browser = True
                self._last_open = time.monotonic()
                threading.Thread(target=self._reopen, args=(self._attempt, self.auth_url, self._cancel),
                                 name="codepulse-login-browser", daemon=True).start()
            else:
                self.status.emit("登录正在进行，请在浏览器中完成授权。")
            return
        self._attempt += 1
        if self.state == "canceled":
            self._login_session_id = str(uuid.uuid4())
        self._cancel = threading.Event()
        self.running = True
        self.auth_url = ""
        self.last_error = ""
        self._opening_browser = True
        self._last_open = time.monotonic()
        self._set_state("connecting")
        self.status.emit("正在打开浏览器登录…")
        threading.Thread(target=self._run, args=(self._attempt, self._cancel),
                         name="codepulse-login", daemon=True).start()

    def cancel(self):
        if not self.running:
            return
        self.running = False
        self._cancel.set()
        self.manager.cancel_login()
        self.auth_url = ""
        self.last_error = ""
        self._set_state("canceled")

    def _emit_safe(self, signal, *args):
        if not isValid(self):
            return
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def _reopen(self, attempt, url, cancel):
        try:
            opened = bool(self._opener(url)) if not cancel.is_set() else False
        except Exception:
            opened = False
        if not cancel.is_set():
            self._emit_safe(self._browser_result, attempt, opened)

    def _on_browser_result(self, attempt, opened):
        if attempt != self._attempt or not self.running:
            return
        self._opening_browser = False
        if opened:
            self.status.emit("已打开浏览器，请在浏览器中完成登录。")
        else:
            self.failed.emit("没能打开浏览器，请检查默认浏览器后再次点击登录。")

    def _ensure_local_service(self, attempt: int, cancel: threading.Event) -> bool:
        """若本机已安装对应端点的 CodePulse 本地认证服务，则自动拉起并等待就绪。"""
        config_dir = getattr(self.store, "config_dir", None)
        origin = getattr(getattr(self.manager, "config", None), "origin", "")
        if not config_dir or not origin:
            return False
        service_dir = Path(config_dir) / "service"
        config_file = service_dir / "service.json"
        controller = service_dir / "app" / "local_service.py"
        if not (config_file.is_file() and controller.is_file()):
            return False
        try:
            service_config = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if (service_config.get("service") != "codepulse-local-auth-v1"
                or service_config.get("origin") != origin):
            return False
        executable = Path(str(service_config.get("python") or ""))
        if os.name == "nt" and executable.name.casefold() == "python.exe":
            windowless = executable.with_name("pythonw.exe")
            if windowless.is_file():
                executable = windowless
        if not executable.is_file():
            return False

        self._emit_safe(self._step, attempt, "starting_service", {})
        flags = 0
        if os.name == "nt":
            flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                     | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                     | getattr(subprocess, "DETACHED_PROCESS", 0))
        try:
            process = subprocess.Popen(
                [str(executable), "-X", "utf8", str(controller), "start", "--root", str(service_dir)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, creationflags=flags,
            )
        except OSError:
            return False
        deadline = time.monotonic() + 65.0
        while process.poll() is None:
            if cancel.is_set():
                return False
            if time.monotonic() >= deadline:
                return False
            cancel.wait(0.2)
        return process.returncode == 0

    def _run(self, attempt, cancel):
        def call_login():
            return self.manager.login(
                open_browser=True, cancel=cancel, login_session_id=self._login_session_id,
                device_nonce=self.store.device_nonce(),
                on_step=lambda name, detail=None: (
                    self._emit_safe(self._step, attempt, name, detail or {}) if not cancel.is_set() else None))

        try:
            try:
                session = call_login()
            except LocalServiceUnavailableError:
                if cancel.is_set() or not self._ensure_local_service(attempt, cancel):
                    raise
                if cancel.is_set():
                    raise SignCanceled("登录已取消")
                self._emit_safe(self._step, attempt, "connecting", {})
                session = call_login()
        except SignCanceled:
            if not cancel.is_set():
                self._emit_safe(self._error, attempt, "登录已取消，可以再次点击登录。")
        except BrowserOpenError:
            if not cancel.is_set():
                self._emit_safe(self._error, attempt, "没能打开浏览器，请检查默认浏览器后再次点击登录。")
        except Exception as exc:
            if not cancel.is_set():
                self._emit_safe(self._error, attempt, describe_error(exc))
        else:
            if not cancel.is_set():
                self._emit_safe(self._done, attempt, session)

    def _on_step(self, attempt, name, detail):
        if attempt != self._attempt or not self.running:
            return
        if name == "starting_service":
            self._set_state("starting_service")
            self.status.emit("正在启动本地登录服务…")
        elif name == "connecting":
            self._set_state("connecting")
            self.status.emit("正在打开浏览器登录…")
        elif name == STEP_STATE_RECEIVED:
            self.auth_url = str(detail.get("auth_url") or "")
            self._link_deadline = time.monotonic() + getattr(getattr(self.manager, "config", None), "timeout", 300)
            self._set_state("waiting")
        elif name == STEP_BROWSER_OPEN:
            self._on_browser_result(attempt, bool(detail.get("opened")))
        elif name == STEP_TOKEN_RECEIVED:
            self.auth_url = ""
            self._set_state("syncing")
        elif name == STEP_POLL_RETRY:
            previous = self.state
            self._set_state("reconnecting" if self.auth_url else "syncing")
            if previous != self.state:
                self.status.emit("登录连接暂时中断，正在自动重试…")

    def _on_done(self, attempt, session):
        if attempt != self._attempt or not self.running:
            return
        self.running = False
        self.auth_url = ""
        self._set_state("succeeded")
        self.succeeded.emit(session.account)

    def _on_error(self, attempt, message):
        if attempt != self._attempt or not self.running:
            return
        self.running = False
        self.auth_url = ""
        self.last_error = message
        self._set_state("failed")
        self.failed.emit(message)
