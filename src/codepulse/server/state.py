"""Runtime state container for the CodePulse HTTP + SSE server."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import secrets
import threading
from typing import Any, Callable

from .. import config as cp_config, sessions, userdirs
from ..agent.headless_runtime import CoreSessionService, _build_daemon_service
from ..permission.rule import secret_file_name
from ..tool.static_preview import (
    previews,
    register_desktop_frame_ancestor,
    unregister_desktop_frame_ancestor,
)
from ..user_scope import UserScope, current_user_scope, resolve_user_key
from .helpers import VALID_PERMISSION_DECISIONS, _put_bounded_nowait, discover_projects
from .terminal import TerminalManager
from .turn_hub import PendingPermission, TurnEventHub, TurnKey, TurnRecord, make_turn_key

_LOG = logging.getLogger(__name__)


class ServerState:
    """Owns auth token, workspace registry, terminals, active turns, and pending permissions."""

    DEFAULT_MAX_ACTIVE_TURNS = 16

    def __init__(
        self,
        *,
        token: str | None = None,
        extra_projects: list[Path] | None = None,
        allowed_hosts: set[str] | None = None,
        web_dir: Path | None = None,
        user_config_file: Path | None = None,
        service_builder: Callable[..., tuple[CoreSessionService, Callable[[], Any]]] | None = None,
        shutdown_callback: Callable[[], None] | None = None,
        session_client: str = sessions.CLIENT_DESKTOP,
        allow_bypass_permissions: bool = False,
        max_active_turns: int | None = None,
        auth_verifier: Callable[[str], dict[str, Any] | None] | None = None,
        auth_db: Any | None = None,
        auth_server_url: str | None = None,
        user_projects_resolver: Callable[[UserScope], list[Path]] | None = None,
        workspaces_root: Path | None = None,
        idle_sweep_interval_seconds: float = 60.0,
    ) -> None:
        sessions.set_client(session_client)
        self.token = token or secrets.token_urlsafe(32)
        self.allow_bypass_permissions = bool(allow_bypass_permissions)
        self.auth_db = auth_db
        self.auth_server_url = (auth_server_url or "").strip().rstrip("/")
        if auth_verifier is not None:
            self._auth_verifier: Callable[[str], dict[str, Any] | None] | None = auth_verifier
        elif auth_db is not None:
            self._auth_verifier = auth_db.resolve_access_token
        elif self.auth_server_url:
            self._auth_verifier = self._make_http_verifier(self.auth_server_url)
        else:
            self._auth_verifier = None
        self.user_projects_resolver = user_projects_resolver
        self.workspaces_root = (
            Path(workspaces_root).expanduser().resolve()
            if workspaces_root is not None
            else userdirs.path("workspaces").resolve()
        )
        self._user_configs_root = self.workspaces_root.parent / "user_configs"
        if max_active_turns is None:
            raw_limit = os.environ.get("CODEPULSE_MAX_ACTIVE_TURNS", "").strip()
            try:
                resolved_limit = int(raw_limit) if raw_limit else self.DEFAULT_MAX_ACTIVE_TURNS
            except ValueError:
                resolved_limit = self.DEFAULT_MAX_ACTIVE_TURNS
        else:
            resolved_limit = int(max_active_turns)
        self.max_active_turns = max(0, resolved_limit)
        self.rejected_turns_total = 0
        self.extra_projects = [Path(p).resolve() for p in (extra_projects or ())]
        self.allowed_hosts = set(allowed_hosts) if allowed_hosts is not None else None
        self.web_dir = Path(web_dir).resolve() if web_dir is not None else None
        self.user_config_file = Path(user_config_file) if user_config_file is not None else cp_config.user_config_path()
        self.service_builder = service_builder or _build_daemon_service
        self._custom_service_builder = service_builder is not None
        from ..session.runtime_pool import ProjectRuntimePool
        self.runtime_pool = ProjectRuntimePool(max_projects=3, idle_ttl_seconds=300.0)
        self.idle_sweep_interval_seconds = max(0.0, float(idle_sweep_interval_seconds))
        self._sweep_task: asyncio.Task[None] | None = None
        self.shutdown_callback = shutdown_callback
        self.terminals = TerminalManager()
        self.hub = TurnEventHub()
        self._active_turns: dict[TurnKey, TurnRecord] = self.hub._turns
        self._pending_permissions: dict[str, tuple[str, asyncio.Future[str]]] = {}
        self._registered_frame_ancestors: set[str] = set()
        self._perm_seq = 0
        self._lock = threading.Lock()
        self._shutting_down = False
        self._shutdown_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @staticmethod
    def _make_http_verifier(base_url: str) -> Callable[[str], dict[str, Any] | None]:
        import httpx
        from ..account.session import normalize_server_url

        clean_url = normalize_server_url(base_url)

        def _verify(token: str) -> dict[str, Any] | None:
            if not token:
                return None
            try:
                with httpx.Client(base_url=clean_url, timeout=5.0, trust_env=False) as client:
                    resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
                if resp.status_code != 200:
                    return None
                acct = resp.json().get("account")
                return acct if isinstance(acct, dict) else None
            except Exception:
                return None

        return _verify

    @property
    def multi_user(self) -> bool:
        return self._auth_verifier is not None

    def verify_bearer_account(self, token: str) -> dict[str, Any] | None:
        if self._auth_verifier is None or not token:
            return None
        try:
            acct = self._auth_verifier(token)
            return acct if isinstance(acct, dict) and acct.get("uid") else None
        except Exception:
            _LOG.warning("账号令牌校验异常", exc_info=True)
            return None

    def can_bypass_permissions(self, scope: UserScope | None = None) -> bool:
        if not self.allow_bypass_permissions:
            return False
        if self.multi_user:
            eff = current_user_scope() if scope is None else scope
            return bool(eff is not None and eff.is_admin)
        return True

    def user_workspace(self, scope: UserScope) -> Path:
        root = self.workspaces_root / scope.digest
        root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                root.chmod(0o700)
            except OSError:
                pass
        return root.resolve()

    def config_file_for(self, scope: UserScope | None = None) -> Path:
        if not self.multi_user:
            return self.user_config_file
        eff = current_user_scope() if scope is None else scope
        if eff is None:
            raise PermissionError("未登录")
        if eff.is_admin:
            return self.user_config_file
        return (self._user_configs_root / eff.digest / "config.yaml").resolve()

    def register_frame_ancestor(self, origin: str) -> None:
        register_desktop_frame_ancestor(origin)
        with self._lock:
            self._registered_frame_ancestors.add(origin)

    def projects(self, scope: UserScope | None = None) -> list[Path]:
        if not self.multi_user:
            return discover_projects(self.extra_projects)
        eff = current_user_scope() if scope is None else scope
        if eff is None:
            return []
        if self.user_projects_resolver is not None:
            ordered: list[Path] = []
            seen: set[str] = set()
            for raw_p in self.user_projects_resolver(eff) or ():
                try:
                    resolved = Path(raw_p).expanduser().resolve()
                except (OSError, ValueError):
                    continue
                if not resolved.is_dir():
                    continue
                key = str(resolved).casefold()
                if key not in seen:
                    seen.add(key)
                    ordered.append(resolved)
            return ordered
        if eff.is_admin:
            items = discover_projects(self.extra_projects)
            ws = self.user_workspace(eff)
            if all(str(p).casefold() != str(ws).casefold() for p in items):
                items.append(ws)
            return items
        return [self.user_workspace(eff)]

    def resolve_project(self, raw: str | None) -> Path:
        available = self.projects()
        if not available:
            raise PermissionError("无可用工作区权限")
        if not raw:
            return available[0]
        try:
            target = Path(raw).expanduser().resolve()
        except (OSError, ValueError) as exc:
            raise ValueError("无效的项目路径") from exc
        if not target.is_dir():
            raise FileNotFoundError("项目目录不存在")
        if any(str(p).casefold() == str(target).casefold() for p in available):
            return target
        raise PermissionError("项目目录不在已注册工作区范围内")

    def resolve_sandbox_path(self, project: Path, rel: str) -> Path:
        clean = (rel or "").replace("\\", "/").lstrip("/")
        if "\x00" in clean:
            raise ValueError("路径包含非法字符")
        target = (project / clean).resolve() if clean else project.resolve()
        if not target.is_relative_to(project.resolve()):
            raise PermissionError("路径超出项目范围")
        rel_parts = target.relative_to(project.resolve()).parts if target != project.resolve() else ()
        if any(part.startswith(".") for part in rel_parts):
            raise PermissionError("不允许访问隐藏文件或目录")
        if rel_parts and secret_file_name(str(target)):
            raise PermissionError("不允许访问敏感文件")
        return target

    def register_permission(
        self,
        session_id: str,
        req: Any,
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None],
    ) -> asyncio.Future[str]:
        """Legacy queue-based helper retained for direct unit-test callers."""
        self._perm_seq += 1
        perm_id = f"perm-{self._perm_seq}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._pending_permissions[perm_id] = (session_id, fut)
        raw_args = getattr(req, "arguments", None)
        args_dict = raw_args if isinstance(raw_args, dict) else {}
        from ..permission.models import APPROVAL_DECISIONS
        _put_bounded_nowait(queue, (
            "permission_request",
            {
                "permission_id": perm_id,
                "session_id": session_id,
                "tool": str(getattr(req, "tool_name", getattr(req, "name", ""))),
                "reason": str(getattr(req, "reason", "")),
                "detail": str(getattr(req, "detail", "") or ""),
                "scope_hint": str(getattr(req, "scope_hint", "") or ""),
                "command": str(getattr(req, "command", "") or args_dict.get("command") or ""),
                "path": str(getattr(req, "path", "") or args_dict.get("path") or args_dict.get("file_path") or ""),
                "arguments": dict(args_dict),
                "options": list(getattr(req, "options", APPROVAL_DECISIONS)),
            },
        ))
        return fut

    def register_turn_permission(
        self,
        turn: TurnRecord,
        req: Any,
    ) -> tuple[str, asyncio.Future[str]]:
        """Register a permission request scoped to ``turn`` and publish via the hub."""
        perm_id = f"perm-{secrets.token_urlsafe(12)}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        raw_args = getattr(req, "arguments", None)
        args_dict = raw_args if isinstance(raw_args, dict) else {}
        from ..permission.models import APPROVAL_DECISIONS
        payload = {
            "permission_id": perm_id,
            "session_id": turn.session_id,
            "run_id": turn.run_id,
            "tool": str(getattr(req, "tool_name", getattr(req, "name", ""))),
            "reason": str(getattr(req, "reason", "")),
            "detail": str(getattr(req, "detail", "") or ""),
            "scope_hint": str(getattr(req, "scope_hint", "") or ""),
            "command": str(getattr(req, "command", "") or args_dict.get("command") or ""),
            "path": str(getattr(req, "path", "") or args_dict.get("path") or args_dict.get("file_path") or ""),
            "arguments": dict(args_dict),
            "options": list(getattr(req, "options", APPROVAL_DECISIONS)),
        }
        entry = PendingPermission(
            permission_id=perm_id,
            key=turn.key,
            run_id=turn.run_id,
            future=fut,
            payload=payload,
        )
        turn.pending_permissions[perm_id] = entry
        self.hub.publish(turn, "permission_request", payload)
        return perm_id, fut

    def expire_turn_permission(
        self,
        turn: TurnRecord,
        perm_id: str,
        *,
        reason: str = "expired",
    ) -> bool:
        """Pop one pending permission and emit ``permission_expired`` exactly once."""
        entry = turn.pending_permissions.pop(perm_id, None)
        if entry is None:
            return False
        if not entry.emitted_expired:
            entry.emitted_expired = True
            self.hub.publish(
                turn,
                "permission_expired",
                {
                    "session_id": turn.session_id,
                    "permission_id": perm_id,
                    "reason": reason,
                },
            )
        if not entry.future.done():
            entry.future.set_result("deny")
        return True

    def resolve_permission(
        self,
        perm_id: str,
        decision: str,
        *,
        session_id: str | None = None,
        project: Path | str | None = None,
        run_id: str | None = None,
        require_scope: bool = False,
    ) -> bool:
        if require_scope and (not session_id or project is None or not run_id):
            raise PermissionError("permission_scope_required")
        normalized = decision if decision in VALID_PERMISSION_DECISIONS else "deny"
        tid, uid = resolve_user_key()
        for turn in self.hub.all_active():
            entry = turn.pending_permissions.get(perm_id)
            if entry is None:
                continue
            if uid and (len(entry.key) != 4 or entry.key[2] != tid or entry.key[3] != uid):
                raise PermissionError("permission_scope_mismatch")
            if session_id and entry.key[1] != session_id:
                raise PermissionError("permission_scope_mismatch")
            if project is not None and entry.key[0] != make_turn_key(project, entry.key[1])[0]:
                raise PermissionError("permission_scope_mismatch")
            if run_id and entry.run_id != run_id:
                raise PermissionError("permission_scope_mismatch")
            turn.pending_permissions.pop(perm_id, None)
            if entry.future.done():
                return False
            entry.future.set_result(normalized)
            return True
        entry_legacy = self._pending_permissions.get(perm_id)
        if entry_legacy is None:
            return False
        if require_scope or uid:
            raise PermissionError("permission_scope_mismatch")
        sid, fut = entry_legacy
        if session_id and sid != session_id:
            raise PermissionError("permission_scope_mismatch")
        self._pending_permissions.pop(perm_id, None)
        if fut.done():
            return False
        fut.set_result(normalized)
        return True

    def pop_permission_for_future(self, fut: asyncio.Future[str]) -> str:
        for turn in self.hub.all_active():
            for perm_id, entry in list(turn.pending_permissions.items()):
                if entry.future is fut:
                    turn.pending_permissions.pop(perm_id, None)
                    return perm_id
        for perm_id, (_sid, pending_fut) in list(self._pending_permissions.items()):
            if pending_fut is fut:
                self._pending_permissions.pop(perm_id, None)
                return perm_id
        return ""

    def cancel_permissions_for(
        self,
        target: str | TurnKey | TurnRecord,
        *,
        reason: str = "cancelled",
    ) -> None:
        if isinstance(target, TurnRecord):
            for perm_id in list(target.pending_permissions.keys()):
                self.expire_turn_permission(target, perm_id, reason=reason)
            return
        if isinstance(target, tuple):
            turn = self.hub.get(target)
            if turn is not None:
                self.cancel_permissions_for(turn, reason=reason)
            sid_only = target[1]
        else:
            for turn in self.hub.all_active():
                if turn.session_id == target:
                    self.cancel_permissions_for(turn, reason=reason)
            sid_only = target
        for perm_id, (sid, fut) in list(self._pending_permissions.items()):
            if sid == sid_only:
                self._pending_permissions.pop(perm_id, None)
                if not fut.done():
                    fut.set_result("deny")

    async def _idle_sweep_loop(self) -> None:
        while not self._shutting_down:
            try:
                await asyncio.sleep(self.idle_sweep_interval_seconds)
                if self._shutting_down:
                    return
                await self.runtime_pool.sweep_idle()
            except asyncio.CancelledError:
                return
            except Exception:
                _LOG.debug("清扫空闲项目运行时失败", exc_info=True)

    async def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        sweep_task = self._sweep_task
        self._sweep_task = None
        if sweep_task is not None and not sweep_task.done():
            sweep_task.cancel()
            await asyncio.gather(sweep_task, return_exceptions=True)
        for turn in self.hub.all_active():
            turn.cancelled = True
            self.cancel_permissions_for(turn, reason="cancelled")
            if turn.service is not None:
                turn.service.cancel()
            if turn.task is not None and not turn.task.done():
                turn.task.cancel()
                await asyncio.gather(turn.task, return_exceptions=True)
            self.hub.close_turn(turn, status="cancelled")
        await self.hub.drain_orphan_cleanups()
        await self.runtime_pool.close_all()
        self.terminals.close_all()
        from ..background import background_hub
        await asyncio.to_thread(background_hub().kill_all, budget=2.0)
        with self._lock:
            ancestors = list(self._registered_frame_ancestors)
            self._registered_frame_ancestors.clear()
        for origin in ancestors:
            unregister_desktop_frame_ancestor(origin)
        previews.close()
        if callable(self.shutdown_callback):
            self.shutdown_callback()
