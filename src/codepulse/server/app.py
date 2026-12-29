"""Loopback Starlette HTTP + SSE backend driving CodePulse's headless Core Agent."""
from __future__ import annotations

import asyncio
import base64
from contextlib import aclosing, asynccontextmanager
import hmac
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
from typing import Any, AsyncIterator, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .. import bounded_yaml, config as cp_config, sessions, userdirs
from ..child_env import runtime_environment
from ..git_safety import git_executable, inspection_environment
from ..http_redirects import same_http_origin
from ..provider_catalog import is_loopback_url, normalize_base_url, resolve_provider
from ..turn_presentation import WebTurn, action, command_exit, verification_hint
from ..verification import display_outcome
from ..agent.types import CANCELLED_NOTICE
from ..agent.runner_helpers import result_code_from_content
from ..agent.headless_runtime import CoreSessionService, _build_daemon_service, event_to_dict
from ..agent.types import PlanMode
from ..config import load_effective
from ..llm import ImageBlock, ThinkingBlock, ToolResultBlock, ToolUseBlock
from ..mutations import atomic_write, atomic_write_bytes, file_lock, win_long_path
from ..permission.rule import secret_file_name
from ..secret_guard import MASK, redact, redact_json_value
from ..session.lease import SessionLease, SessionLeaseBusy, inspect_session_lease
from ..user_scope import UserScope, bind_user_scope, current_user_scope, resolve_user_key
from ..tool.search import IGNORED_DIRS
from ..tool.static_preview import (
    DESKTOP_PREVIEW_TOKEN,
    previews,
    register_desktop_frame_ancestor,
    unregister_desktop_frame_ancestor,
)
from .terminal import TerminalManager
from .turn_hub import HEARTBEAT_SECONDS, PendingPermission, TurnEventHub, TurnKey, TurnRecord, make_turn_key

_LOG = logging.getLogger(__name__)

MAX_FILE_READ_BYTES = 512 * 1024
MAX_FILE_WRITE_BYTES = 2 * 1024 * 1024
MAX_IMAGES_PER_TURN = 6
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_DIR_ENTRIES = 500
VALID_PERMISSION_MODES = frozenset({"default", "acceptEdits", "plan", "bypassPermissions"})
VALID_PERMISSION_DECISIONS = frozenset({"allow_once", "allow_session", "allow_always", "deny"})

_SKIP_DIR_NAMES = frozenset(IGNORED_DIRS) | frozenset({
    ".codepulse", ".pytest_cache", ".mypy_cache", ".ruff_cache", "__pycache__",
})
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_API_KEY_CHARSET = re.compile(r"[\x21-\x7E]+")
_VALID_PROTOCOLS = frozenset({"anthropic", "openai", "openai-compat"})
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"(?:api[_-]?key|apikey|auth[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token"
    r"|client[_-]?secret|token|secret|password|passwd|pass|pwd|credential|x-amz-signature|sig|key)$",
    re.IGNORECASE,
)
_ABS_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\[^\s\"'<>|,;)\]]+|\\\\[^\s\"'<>|,;)\]]+|/(?:Users|home|tmp|var|etc|opt|mnt|root)/[^\s\"'<>|,;)\]]+)"
)


def _safe_error_text(text: str) -> str:
    masked, _ = redact(str(text or ""))
    return _ABS_PATH_RE.sub("<path>", masked)


def _safe_error_message(prefix: str, exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return f"{prefix}: 资源不存在"
    if isinstance(exc, PermissionError):
        return f"{prefix}: 权限不足"
    _LOG.warning("%s", prefix, exc_info=True)
    return f"{prefix}: {type(exc).__name__}"


def _sanitize_target_display(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        netloc = parsed.netloc
        if "@" in netloc:
            _userinfo, host_part = netloc.rsplit("@", 1)
            netloc = f"{MASK}@{host_part}"
        query = parsed.query
        if query:
            pairs = []
            for key, val in parse_qsl(query, keep_blank_values=True):
                if _SENSITIVE_QUERY_PARAM_RE.search(key):
                    pairs.append((key, MASK))
                else:
                    pairs.append((key, redact(val)[0]))
            query = urlencode(pairs, doseq=True)
        rebuilt = urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))
        return redact(rebuilt)[0]
    return redact(raw)[0]


def _display_config_path(config_path: Path) -> str:
    try:
        resolved = config_path.expanduser().resolve()
        home_dir = userdirs.home().expanduser().resolve()
        if resolved.is_relative_to(home_dir):
            return f"~/.codepulse/{resolved.relative_to(home_dir).as_posix()}"
    except (OSError, ValueError):
        pass
    return config_path.name


def _valid_session_id(session_id: str) -> bool:
    sid = (session_id or "").strip()
    return bool(sid and _SESSION_ID_RE.match(sid) and ".." not in sid)


def _mask_secret(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("${") and text.endswith("}"):
        return text
    if len(text) <= 8:
        return "••••"
    return f"{text[:3]}••••{text[-4:]}"


def _read_ini_project_paths() -> list[Path]:
    """Best-effort read of ``projects/paths`` from ``~/.codepulse/desktop.ini`` without importing Qt."""
    ini_path = userdirs.path("desktop.ini")
    if not ini_path.is_file():
        return []
    found: list[Path] = []
    try:
        text = ini_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    in_projects = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_projects = line[1:-1].strip().lower() == "projects"
            continue
        if not in_projects or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip().lower() != "paths":
            continue
        val = value.strip()
        if val.startswith("@Variant("):
            continue
        if val.startswith('"') and val.endswith('"'):
            val = val[1:-1]
        for item in val.split(","):
            cand = item.strip().strip('"').replace("\\\\", "\\")
            if not cand:
                continue
            try:
                p = Path(cand).expanduser().resolve()
                if p.is_dir():
                    found.append(p)
            except (OSError, ValueError):
                continue
    return found


def discover_projects(extra_roots: list[Path] | None = None) -> list[Path]:
    """Discover CodePulse workspaces from explicit roots, ``~/.codepulse/spaces``, and ``chats``."""
    ordered: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path | None) -> None:
        if path is None:
            return
        try:
            resolved = path.expanduser().resolve()
        except (OSError, ValueError):
            return
        if not resolved.is_dir():
            return
        key = str(resolved).casefold()
        if key not in seen:
            seen.add(key)
            ordered.append(resolved)

    for root in extra_roots or ():
        _add(root)
    for ini_p in _read_ini_project_paths():
        _add(ini_p)
    spaces_dir = userdirs.path("spaces")
    if spaces_dir.is_dir():
        try:
            for child in sorted(spaces_dir.iterdir(), key=lambda p: p.name.casefold()):
                if child.is_dir() and not child.name.startswith("."):
                    _add(child)
        except OSError:
            pass
    chats_dir = userdirs.path("chats")
    if chats_dir.is_dir():
        _add(chats_dir)
    if not ordered:
        _add(Path.cwd())
    return ordered


def _serialize_block(block: Any) -> dict[str, Any] | None:
    if isinstance(block, str):
        return {"type": "text", "text": block}
    if isinstance(block, ThinkingBlock):
        return None
    if isinstance(block, ToolUseBlock):
        return {
            "type": "tool_use",
            "id": str(getattr(block, "tool_use_id", "")),
            "name": str(getattr(block, "name", "")),
            "arguments": dict(block.input) if isinstance(getattr(block, "input", None), dict) else {},
        }
    if isinstance(block, ToolResultBlock):
        return {
            "type": "tool_result",
            "tool_use_id": block.tool_use_id,
            "content": block.content,
            "is_error": bool(block.is_error),
            "execution_status": block.execution_status,
        }
    if isinstance(block, ImageBlock):
        return {"type": "image", "media_type": block.media_type}
    return None


def _is_hidden_transcript_message(message: Any) -> bool:
    """Hide internal repair-retry placeholders and compacted summary blocks from web transcript view."""
    if getattr(message, "turn_status", "") == "repair_retry":
        return True
    role = str(getattr(message, "role", "") or "")
    content = str(getattr(message, "content", "") or "")
    if role == "user" and not getattr(message, "tool_results", None) and content.lstrip().startswith("<context-summary>"):
        return True
    return False


def serialize_message(message: Any) -> dict[str, Any]:
    """Serialize one ``codepulse.llm.Message`` into JSON-friendly transcript blocks."""
    blocks: list[dict[str, Any]] = []
    raw_content = getattr(message, "content", "")
    if isinstance(raw_content, str):
        if raw_content:
            blocks.append({"type": "text", "text": raw_content})
    elif isinstance(raw_content, (list, tuple)):
        for raw in raw_content:
            encoded = _serialize_block(raw)
            if encoded is not None:
                blocks.append(encoded)
    for img in getattr(message, "images", ()) or ():
        blocks.append({"type": "image", "media_type": str(getattr(img, "media_type", "image/png"))})
    for tu in getattr(message, "tool_uses", ()) or ():
        blocks.append({
            "type": "tool_use",
            "id": str(getattr(tu, "tool_use_id", "")),
            "name": str(getattr(tu, "name", "")),
            "arguments": dict(tu.input) if isinstance(getattr(tu, "input", None), dict) else {},
        })
    for tr in getattr(message, "tool_results", ()) or ():
        blocks.append({
            "type": "tool_result",
            "tool_use_id": str(getattr(tr, "tool_use_id", "")),
            "content": str(getattr(tr, "content", "")),
            "is_error": bool(getattr(tr, "is_error", False)),
            "execution_status": getattr(tr, "execution_status", ""),
        })
    for block in blocks:
        if block["type"] == "tool_use":
            block["label"] = action(block["name"], block["arguments"])[1]
        elif block["type"] == "tool_result":
            if block["is_error"]:
                code = result_code_from_content(block["content"])
                if code in {"timeout", "cancelled"}:
                    block["execution_status"] = code
            # Avoid parsing large non-command outputs.
            if '"exit_code"' in block["content"] or 'exit_code_accepted' in block["content"]:
                block["exit_code"] = command_exit(block["content"])
    outcome = display_outcome(message)
    return {
        "turn_status": outcome,
        "verification_hint": verification_hint(getattr(message, "completion_report", None)) if outcome == "partial" else "",
        "turn_error": getattr(message, "turn_error", ""),
        "role": str(getattr(message, "role", "user")),
        "content": blocks,
    }


def _find_chromium_executable() -> str | None:
    """Locate system Edge or Chrome executable for standalone ``--app`` preview windows."""
    candidates: list[str] = []
    if os.name == "nt":
        for env_key in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            base = os.environ.get(env_key, "")
            if not base:
                continue
            candidates.extend([
                str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
                str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            ])
    elif sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ])
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


def _sse_frame(event_name: str, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {data}\n\n".encode("utf-8")


def _run_git(project: Path, args: list[str], *, timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        git_exe = git_executable()
        env = inspection_environment(work_dir=project, git=git_exe)
    except (FileNotFoundError, OSError) as exc:
        return 127, "", str(exc)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [git_exe, "-C", str(project), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=creationflags,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "git 命令超时"
    except OSError as exc:
        return 1, "", str(exc)


def _read_raw_user_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {}
    try:
        data = bounded_yaml.load(config_path)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_raw_user_config(config_path: Path, data: dict[str, Any]) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(config_path):
        atomic_write(
            config_path,
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )


def _mutate_raw_user_config(config_path: Path, mutator: Any) -> Any:
    """Atomically read-modify-write ``config_path`` under a single file lock."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(config_path):
        raw = _read_raw_user_config(config_path)
        changed, result = mutator(raw)
        if changed:
            atomic_write(
                config_path,
                yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                mode=0o600,
            )
        return result


def _parse_image_attachments(raw_images: Any) -> list[ImageBlock]:
    if not isinstance(raw_images, list):
        return []
    blocks: list[ImageBlock] = []
    for item in raw_images[:MAX_IMAGES_PER_TURN]:
        if not isinstance(item, dict):
            continue
        media_type = str(item.get("media_type") or "image/png").strip().lower()
        if media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
            continue
        raw_b64 = str(item.get("data") or "").strip()
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        if not raw_b64 or len(raw_b64) > (MAX_IMAGE_BYTES * 4 // 3) + 16:
            continue
        try:
            decoded = base64.b64decode(raw_b64, validate=True)
        except Exception:
            continue
        if not decoded or len(decoded) > MAX_IMAGE_BYTES:
            continue
        name = str(item.get("name") or "").strip()
        canonical_b64 = base64.b64encode(decoded).decode("ascii")
        blocks.append(ImageBlock(data=canonical_b64, media_type=media_type, name=name))
    return blocks


def _file_format(raw: bytes) -> tuple[str, str | None]:
    """A browser textarea normalizes line separators. Only edit round-trippable files."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "", "文件编码不是有效的 UTF-8，为避免损坏原文，仅允许只读预览"
    if "\x00" in text:
        return "", "文件包含二进制数据，仅允许只读预览"
    body = text.replace("\r\n", "")
    styles = [sep for sep, exists in (("\r\n", "\r\n" in text), ("\n", "\n" in body), ("\r", "\r" in body)) if exists]
    if len(styles) > 1:
        return "", "文件使用混合换行符，请在保留原始行尾的编辑器中修改"
    return (styles[0] if styles else "\n"), None


def _save_text_version(target: Path, content: str, expected: str | None) -> tuple[bytes, str]:
    with file_lock(target):
        path = win_long_path(target)
        if expected is not None:
            try:
                with path.open("rb") as stream:
                    # A complete draft can grow beyond the initial preview limit.
                    previous = stream.read(MAX_FILE_WRITE_BYTES + 1)
            except FileNotFoundError:
                raise FileExistsError("文件已被移动或删除，请先另存当前修改") from None
            if len(previous) > MAX_FILE_WRITE_BYTES or hashlib.sha256(previous).hexdigest() != expected:
                raise FileExistsError("磁盘文件已变化，当前草稿已保留。请先对照磁盘版本")
            sep, error = _file_format(previous)
            if error or redact(previous.decode("utf-8-sig"))[1]:
                raise ValueError(error or "已脱敏的内容为只读")
            content = content.replace("\r\n", "\n").replace("\r", "\n").replace("\n", sep)
            if previous.startswith(b"\xef\xbb\xbf"):
                content = "\ufeff" + content
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_FILE_WRITE_BYTES:
            raise OverflowError("文件超过 2MB 写入上限")
        atomic_write_bytes(target, encoded)
        return encoded, hashlib.sha256(encoded).hexdigest()


async def _read_json_dict(request: Request) -> tuple[dict[str, Any] | None, Response | None]:
    try:
        body = await request.json()
    except ValueError:
        return None, JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
    if not isinstance(body, dict):
        return None, JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
    return body, None


def _put_bounded_nowait(
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None],
    item: tuple[str, dict[str, Any]] | None,
) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass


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


def _provider_summary(project: Path, *, user_config_file: Path | None = None) -> list[dict[str, Any]]:
    try:
        if user_config_file is not None:
            raw = _read_raw_user_config(user_config_file)
            out: list[dict[str, Any]] = []
            for item in raw.get("providers") or []:
                if not isinstance(item, dict):
                    continue
                out.append({
                    "name": str(item.get("name") or item.get("use") or ""),
                    "model": str(item.get("model") or ""),
                    "protocol": str(item.get("protocol") or ""),
                    "context_window": int(item.get("context_window", 0) or 0),
                })
            return out
        cfg = load_effective(project)
    except Exception:
        return []
    out = []
    for item in getattr(cfg, "providers", ()):
        out.append({
            "name": str(getattr(item, "name", "")),
            "model": str(getattr(item, "model", "")),
            "protocol": str(getattr(item, "protocol", "")),
            "context_window": int(getattr(item, "context_window", 0) or 0),
        })
    return out


def _is_loopback_host(host_header: str, allowed_hosts: set[str] | None) -> bool:
    raw = (host_header or "").strip().lower()
    if not raw:
        return False
    if allowed_hosts is not None:
        return raw in allowed_hosts
    hostname = raw.split(":", 1)[0] if not raw.startswith("[") else raw.split("]", 1)[0].lstrip("[")
    return hostname in {"127.0.0.1", "localhost", "::1"}


def _origin_allowed(request: Request, allowed_hosts: set[str] | None) -> bool:
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return True
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    return _is_loopback_host(parsed.netloc, allowed_hosts)


def _auth_ok(request: Request, expected_token: str) -> bool:
    header = (request.headers.get("authorization") or "").strip()
    if header.lower().startswith("bearer "):
        supplied = header[7:].strip()
        if supplied and hmac.compare_digest(supplied, expected_token):
            return True
    return False


def create_app(state: ServerState) -> Starlette:
    """Construct the Starlette ASGI app serving REST, SSE, PTY terminal, and the desktop Web SPA."""

    def _bearer_from_request(request: Request) -> str:
        header = (request.headers.get("authorization") or "").strip()
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return ""

    def _guard_with_scope(request: Request, *, require_auth: bool = True) -> tuple[UserScope | None, Response | None]:
        if not _is_loopback_host(request.headers.get("host", ""), state.allowed_hosts):
            return None, JSONResponse({"error": "host_not_allowed"}, status_code=403)
        if not _origin_allowed(request, state.allowed_hosts):
            return None, JSONResponse({"error": "origin_not_allowed"}, status_code=403)
        if not require_auth:
            return None, None
        if state.multi_user:
            supplied = _bearer_from_request(request)
            acct = state.verify_bearer_account(supplied)
            if acct is None:
                return None, JSONResponse({"error": "unauthorized"}, status_code=401)
            try:
                scope = UserScope.from_account(acct)
            except ValueError:
                return None, JSONResponse({"error": "unauthorized"}, status_code=401)
            return scope, None
        if not _auth_ok(request, state.token):
            return None, JSONResponse({"error": "unauthorized"}, status_code=401)
        return None, None

    def _guard(request: Request, *, require_auth: bool = True) -> Response | None:
        if require_auth and request.scope.get("cp_auth_verified"):
            return None
        _scope, blocked = _guard_with_scope(request, require_auth=require_auth)
        return blocked

    def _auth_route(endpoint: Callable[[Request], Any]) -> Callable[[Request], Any]:
        async def _wrapped(request: Request) -> Response:
            if not _is_loopback_host(request.headers.get("host", ""), state.allowed_hosts):
                return JSONResponse({"error": "host_not_allowed"}, status_code=403)
            if not _origin_allowed(request, state.allowed_hosts):
                return JSONResponse({"error": "origin_not_allowed"}, status_code=403)
            if state.multi_user:
                supplied = _bearer_from_request(request)
                acct = await asyncio.to_thread(state.verify_bearer_account, supplied)
                if acct is None:
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                try:
                    scope = UserScope.from_account(acct)
                except ValueError:
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                request.scope["cp_user_scope"] = scope
                request.scope["cp_auth_verified"] = True
                with bind_user_scope(scope):
                    resp: Response = await endpoint(request)
                    return resp
            if not _auth_ok(request, state.token):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            request.scope["cp_auth_verified"] = True
            resp = await endpoint(request)
            return resp

        return _wrapped

    async def auth_me(request: Request) -> Response:
        scope = current_user_scope()
        if not state.multi_user or scope is None:
            return JSONResponse({"mode": "single_user"})
        return JSONResponse({
            "mode": "multi_user",
            "user_id": scope.user_id,
            "tenant_id": scope.tenant_id,
            "role": scope.role,
            "username": scope.username,
        })

    async def health(request: Request) -> Response:
        blocked = _guard(request, require_auth=False)
        if blocked is not None:
            return blocked
        from .. import __version__
        from ..llm.concurrency import concurrency_stats
        from ..observability import runtime_metrics_snapshot

        llm = concurrency_stats()
        snap = runtime_metrics_snapshot()
        return JSONResponse({
            "status": "ok",
            "version": __version__,
            "backend": "codepulse.server",
            "auth_mode": "multi_user" if state.multi_user else "single_user",
            "uptime_s": snap["uptime_s"],
            "active_runs": sum(1 for rec in list(state._active_turns.values()) if not getattr(rec, "done", False)),
            "max_active_turns": state.max_active_turns,
            "rejected_turns_total": state.rejected_turns_total,
            "open_handles": snap.get("open_handles"),
            "private_bytes": snap.get("private_bytes"),
            "llm_in_flight": llm["total_in_flight"],
            "llm_queued": llm["total_queued"],
        })

    async def metrics_endpoint(request: Request) -> Response:
        blocked = _guard(request, require_auth=True)
        if blocked is not None:
            return blocked
        if state.multi_user:
            scope = current_user_scope()
            if scope is None or not scope.is_admin:
                return JSONResponse({"error": "需要管理员权限"}, status_code=403)
        from ..observability import format_prometheus_metrics, measure_event_loop_lag_ms, runtime_metrics_snapshot

        active_runs = sum(1 for rec in list(state._active_turns.values()) if not getattr(rec, "done", False))
        lag_ms = await measure_event_loop_lag_ms()
        snap = runtime_metrics_snapshot(extra={
            "active_runs": active_runs,
            "active_sessions": len(state._active_turns),
            "max_active_turns": state.max_active_turns,
            "rejected_turns_total": state.rejected_turns_total,
            "runtime_pool_size": state.runtime_pool.size(),
            "tasks": state.runtime_pool.task_metrics_snapshot(),
            "pending_permissions": len(state._pending_permissions),
            "event_loop_lag_ms": lag_ms,
        })
        if (request.query_params.get("format") or "").strip().lower() == "prometheus":
            return Response(format_prometheus_metrics(snap), media_type="text/plain; version=0.0.4; charset=utf-8")
        return JSONResponse(snap)

    async def bootstrap(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        projects = state.projects()
        active = projects[0] if projects else None
        allowed_modes = (
            VALID_PERMISSION_MODES
            if state.can_bypass_permissions()
            else (VALID_PERMISSION_MODES - {"bypassPermissions"})
        )
        scope = current_user_scope()
        scoped_cfg = state.config_file_for(scope) if (state.multi_user and scope is not None and not scope.is_admin) else None
        return JSONResponse({
            "projects": [{"path": str(p), "name": p.name or str(p)} for p in projects],
            "active_project": str(active) if active is not None else "",
            "providers": _provider_summary(active, user_config_file=scoped_cfg) if active is not None else [],
            "permission_modes": sorted(allowed_modes),
            "has_chromium_app": _find_chromium_executable() is not None,
        })

    async def list_projects(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        projects = state.projects()
        return JSONResponse({
            "projects": [{"path": str(p), "name": p.name or str(p)} for p in projects],
        })

    async def list_providers(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        scope = current_user_scope()
        scoped_cfg = state.config_file_for(scope) if (state.multi_user and scope is not None and not scope.is_admin) else None
        return JSONResponse({"providers": _provider_summary(project, user_config_file=scoped_cfg)})

    # ---------- Sessions ----------
    def _session_info(meta: Any) -> dict[str, Any]:
        return {
            "session_id": meta.session_id,
            "title": redact(meta.title or meta.preview or "未命名会话")[0],
            "updated_at": meta.updated_at,
            "model": meta.model,
            "provider": meta.provider,
            "message_count": meta.message_count,
        }

    async def list_sessions_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        metas = await asyncio.to_thread(sessions.list_sessions, str(project))
        items = [
            {
                **_session_info(m),
                "size_bytes": m.size_bytes,
                "preview": redact(m.preview or "")[0],
            }
            for m in metas
        ]
        return JSONResponse({"project": str(project), "sessions": items})

    async def get_session_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        turn_key = make_turn_key(project, session_id)
        lease_holder = await asyncio.to_thread(inspect_session_lease, project, session_id)
        active = state.hub.get(turn_key)
        # Read prefix, projection and cursor together. Disk commits can trail live
        # output by many frames, especially during model streaming or parallel tools.
        if active is not None and active.display is not None:
            prefix = list(active.display.prefix)
            live_msgs = [redact_json_value(serialize_message(m)) for m in prefix
                         if not _is_hidden_transcript_message(m)]
            response = {
                "project": str(project),
                "messages": live_msgs,
                "display": redact_json_value(active.display.snapshot()),
                "running": not active.terminal_status,
                "active_run_id": active.run_id if not active.terminal_status else "",
                "terminal_status": active.terminal_status,
                "last_seq": active.last_seq,
                "pending_permissions": redact_json_value(active.pending_permission_payloads()),
                "locked_by": lease_holder.public_dict() if lease_holder is not None else None,
            }
            # Capture the projection and cursor before yielding. Merge only
            # metadata afterwards, leaving the live message sequence intact.
            meta = await asyncio.to_thread(sessions.live_session_meta, str(project), session_id, prefix)
            response["session"] = {**_session_info(meta), "message_count": len(live_msgs)}
            return JSONResponse(response)
        try:
            meta, conv = await asyncio.to_thread(sessions.load_session, str(project), session_id)
        except Exception as exc:
            return JSONResponse({"error": _safe_error_message("加载会话失败", exc)}, status_code=404)
        return JSONResponse({
            "project": str(project),
            "session": _session_info(meta),
            "messages": [redact_json_value(serialize_message(m)) for m in conv.messages() if not _is_hidden_transcript_message(m)],
            "running": active is not None,
            "active_run_id": active.run_id if active is not None else None,
            "last_seq": active.last_seq if active is not None else 0,
            "pending_permissions": redact_json_value(active.pending_permission_payloads()) if active is not None else [],
            "locked_by": lease_holder.public_dict() if lease_holder is not None else None,
        })

    async def create_session_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        try:
            body = await request.json()
        except ValueError:
            body = {}
        try:
            project = state.resolve_project(body.get("project") if isinstance(body, dict) else None)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        new_id = sessions.new_session_id()
        return JSONResponse({"project": str(project), "session_id": new_id})

    async def rename_session_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        title = str(body.get("title") or "").strip()
        if not title:
            return JSONResponse({"error": "标题不能为空"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        lease_holder = await asyncio.to_thread(inspect_session_lease, project, session_id)
        if lease_holder is not None:
            return JSONResponse(
                {"error": "该会话正在其他进程中运行，暂不可重命名", "locked_by": lease_holder.public_dict()},
                status_code=409,
            )
        try:
            saved = await asyncio.to_thread(sessions.rename_session, str(project), session_id, title)
        except Exception as exc:
            return JSONResponse({"error": _safe_error_message("重命名失败", exc)}, status_code=400)
        return JSONResponse({"ok": True, "session_id": session_id, "title": saved})

    async def delete_session_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if state.hub.get(make_turn_key(project, session_id)) is not None:
            return JSONResponse({"error": "请先停止正在生成的会话再删除"}, status_code=409)
        lease_holder = await asyncio.to_thread(inspect_session_lease, project, session_id)
        if lease_holder is not None:
            return JSONResponse(
                {"error": "该会话正在其他进程中运行，请先停止后再删除", "locked_by": lease_holder.public_dict()},
                status_code=409,
            )
        try:
            ok = await asyncio.to_thread(sessions.delete_session, str(project), session_id)
        except sessions.SessionInUseError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("删除会话失败", exc)}, status_code=500)
        return JSONResponse({"ok": bool(ok), "session_id": session_id})

    # ---------- Agent Turn SSE ----------
    async def post_message_sse(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        prompt = str(body.get("prompt") or "").strip()
        images = _parse_image_attachments(body.get("images"))
        if not prompt and not images:
            return JSONResponse({"error": "prompt 或附件不能为空"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        model = str(body.get("model") or "").strip()
        perm_mode = str(body.get("permission_mode") or "default").strip()
        if perm_mode not in VALID_PERMISSION_MODES:
            perm_mode = "default"
        if perm_mode == "bypassPermissions" and not state.can_bypass_permissions():
            return JSONResponse({"error": "服务端未允许 bypassPermissions 模式"}, status_code=403)
        mode_raw = str(body.get("mode") or "normal").strip().lower()
        plan_mode = PlanMode.PLAN if mode_raw == "plan" else PlanMode.NORMAL

        turn_key = make_turn_key(project, session_id)
        if (
            turn_key not in state._active_turns
            and state.max_active_turns > 0
            and len(state._active_turns) >= state.max_active_turns
        ):
            state.rejected_turns_total += 1
            return JSONResponse(
                {
                    "error": "当前并发任务已达上限，请稍后再试",
                    "max_active_turns": state.max_active_turns,
                },
                status_code=429,
                headers={"Retry-After": "5"},
            )
        turn = state.hub.reserve(turn_key)
        if turn is None:
            return JSONResponse({"error": "该会话正在生成中，请先停止或使用插话"}, status_code=409)

        loop = asyncio.get_running_loop()
        state._loop = loop
        cleanup_lock = threading.Lock()
        cleanup_claimed = False

        def _claim_cleanup() -> bool:
            nonlocal cleanup_claimed
            with cleanup_lock:
                if cleanup_claimed:
                    return False
                cleanup_claimed = True
                return True

        async def _run_cleanup_async(cleanup_fn: Callable[[], Any]) -> None:
            try:
                res = cleanup_fn()
                if asyncio.iscoroutine(res):
                    await asyncio.shield(res)
            except Exception:
                _LOG.debug("清理 Agent 服务失败", exc_info=True)

        def _schedule_orphan_cleanup(cleanup_fn: Callable[[], Any]) -> None:
            if not _claim_cleanup():
                return
            try:
                loop.call_soon_threadsafe(
                    lambda: state.hub.track_orphan_cleanup(
                        asyncio.create_task(_run_cleanup_async(cleanup_fn))
                    )
                )
            except RuntimeError:
                try:
                    res = cleanup_fn()
                    if asyncio.iscoroutine(res):
                        res.close()
                except Exception:
                    pass

        async def _permission_prompt(req: Any) -> str:
            perm_id, fut = state.register_turn_permission(turn, req)
            try:
                return await fut
            except asyncio.CancelledError:
                reason = "cancelled" if turn.cancelled else "expired"
                state.expire_turn_permission(turn, perm_id, reason=reason)
                raise

        existing_conv = None
        synced = False
        lease_lock = threading.Lock()
        lease_aborted = False

        def _acquire_in_thread() -> None:
            nonlocal lease_aborted
            acquired = SessionLease.acquire(
                project,
                session_id,
                client="desktop-web",
                run_id=turn.run_id,
            )
            with lease_lock:
                if lease_aborted or turn.cancelled:
                    should_release = True
                else:
                    turn.lease = acquired
                    should_release = False
            if should_release:
                acquired.release()

        def _release_lease() -> None:
            with lease_lock:
                lease = turn.lease
                turn.lease = None
            if lease is not None:
                lease.release()

        try:
            await asyncio.to_thread(_acquire_in_thread)
        except SessionLeaseBusy as exc:
            state.hub.release_placeholder(turn_key, turn)
            return JSONResponse(
                {"error": str(exc), "locked_by": exc.holder.public_dict()},
                status_code=409,
            )
        except BaseException as exc:
            with lease_lock:
                lease_aborted = True
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if isinstance(exc, Exception):
                return JSONResponse({"error": _safe_error_message("获取会话租约失败", exc)}, status_code=500)
            raise

        try:
            _meta, existing_conv = await asyncio.to_thread(sessions.load_session, str(project), session_id)
            synced = True
        except FileNotFoundError:
            pass
        except BaseException as exc:
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if isinstance(exc, Exception):
                return JSONResponse({"error": _safe_error_message("加载会话失败", exc)}, status_code=500)
            raise

        build_lock = threading.Lock()
        build_aborted = False
        built_holder: list[tuple[CoreSessionService, Callable[[], Any]]] = []

        def _build_in_thread() -> tuple[CoreSessionService, Callable[[], Any]] | None:
            extra_kwargs: dict[str, Any] = {} if state._custom_service_builder else {"runtime_pool": state.runtime_pool}
            result = state.service_builder(
                project,
                model=model,
                permission_mode=perm_mode,
                permission_prompt=_permission_prompt,
                session_id=session_id,
                conversation=existing_conv,
                synced=synced,
                **extra_kwargs,
            )
            with build_lock:
                if build_aborted or turn.cancelled:
                    orphan_cleanup: Callable[[], Any] | None = result[1]
                else:
                    built_holder.append(result)
                    orphan_cleanup = None
            if orphan_cleanup is not None:
                _schedule_orphan_cleanup(orphan_cleanup)
                return None
            return result

        try:
            built = await asyncio.to_thread(_build_in_thread)
        except BaseException as exc:
            with build_lock:
                build_aborted = True
                leaked_build = built_holder.pop() if built_holder else None
            if leaked_build is not None:
                _schedule_orphan_cleanup(leaked_build[1])
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if isinstance(exc, Exception):
                return JSONResponse({"error": _safe_error_message("初始化 Agent 失败", exc)}, status_code=500)
            raise

        if built is None or turn.cancelled:
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if built is not None and _claim_cleanup():
                await _run_cleanup_async(built[1])
            return JSONResponse({"error": "回合已取消"}, status_code=409)
        service, cleanup = built

        controller = getattr(service, "controller", None)

        def _append_user_msg() -> None:
            text = (prompt or "请查看附件图片") if images else prompt
            if controller is not None:
                controller.submit_user(text, images=images)
            elif images:
                service.conversation.add_user(text, images=images)
            else:
                service.conversation.add_user(prompt)

        try:
            await asyncio.to_thread(_append_user_msg)
            display = turn.display = WebTurn(prompt, tuple(service.conversation.messages()))
        except BaseException as exc:
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if _claim_cleanup():
                await _run_cleanup_async(cleanup)
            if isinstance(exc, Exception):
                return JSONResponse({"error": _safe_error_message("写入用户消息失败", exc)}, status_code=500)
            raise

        turn.service = service
        sub = state.hub.subscribe_new_turn(turn)

        def _seal_operations(cancelled: bool) -> None:
            if display.progress.pending:
                for update in display.close_pending(service.conversation.messages(), cancelled=cancelled):
                    state.hub.publish(turn, "agent", redact_json_value(update))

        async def _run_turn() -> None:
            try:
                if turn.cancelled:
                    state.hub.publish(turn, "done", {"cancelled": True})
                    return
                state.hub.publish(turn, "ready", {"project": str(project), "stage": display.progress.stage})
                turn_stream = (
                    controller.run(service.agent, mode=plan_mode, service=service)
                    if controller is not None
                    else service.run_turn(plan_mode)
                )
                async with aclosing(turn_stream) as stream:
                    async for event in stream:
                        raw = event_to_dict(event)
                        if raw.get("stop_reason") == "cancelled" and raw.get("text") == CANCELLED_NOTICE:
                            raw.pop("text")
                        data = display.project(raw)
                        if data:
                            state.hub.publish(turn, "agent", redact_json_value(data))
                persist_error = ""
                if controller is None and not turn.cancelled and service.conversation.on_append is None:
                    msgs = service.conversation.messages()

                    def _persist_fallback() -> None:
                        w = sessions.Writer(project, session_id, model=model)
                        try:
                            w.replace_all(msgs)
                        finally:
                            w.close()

                    try:
                        await asyncio.to_thread(_persist_fallback)
                    except Exception:
                        _LOG.warning("保存会话历史失败", exc_info=True)
                        persist_error = "保存会话历史失败"
                _seal_operations(turn.cancelled)
                done_frame: dict[str, Any] = {"cancelled": turn.cancelled}
                if "partial" in (display.meta.get("task_status"), display.meta.get("outcome")):
                    done_frame["verification_hint"] = verification_hint(getattr(service.agent, "completion_report", None))
                if display.meta.get("error") or display.meta.get("outcome") == "failed":
                    done_frame["failed"] = True
                if persist_error:
                    # The reply is already on screen: say plainly that it may
                    # not survive a reload instead of only logging it.
                    done_frame["persist_error"] = persist_error
                state.hub.publish(turn, "done", done_frame)
            except asyncio.CancelledError:
                _seal_operations(True)
                state.hub.publish(turn, "done", {"cancelled": True})
            except Exception as exc:
                _seal_operations(False)
                state.hub.publish(turn, "error", {"type": type(exc).__name__, "message": _safe_error_text(str(exc))})
            finally:
                turn.cleaning_up = True
                state.cancel_permissions_for(turn, reason="cancelled")
                try:
                    if _claim_cleanup():
                        await _run_cleanup_async(cleanup)
                finally:
                    try:
                        await asyncio.to_thread(_release_lease)
                    except Exception:
                        _LOG.debug("释放会话租约失败", exc_info=True)
                    turn.service = None
                    turn.task = None
                    state.hub.close_turn(turn)

        turn.task = asyncio.create_task(_run_turn())

        return StreamingResponse(
            state.hub.stream_events(turn, sub),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def get_session_events_sse(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        raw_after = request.query_params.get("after")
        if raw_after is None or raw_after == "":
            raw_after = request.headers.get("last-event-id")
        after = 0
        if raw_after is not None and raw_after != "":
            try:
                after = int(str(raw_after).strip())
            except ValueError:
                return JSONResponse({"error": "无效的 after / Last-Event-ID 游标"}, status_code=400)
            if after < 0:
                return JSONResponse({"error": "after 游标不能为负数"}, status_code=400)
        run_id = (request.query_params.get("run_id") or "").strip() or None
        turn_key = make_turn_key(project, session_id)
        record, sub, replay, single_control = state.hub.resolve_attach(
            turn_key,
            run_id=run_id,
            after=after,
        )
        return StreamingResponse(
            state.hub.stream_events(record, sub, replay, single_control),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def cancel_turn(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        raw_project = request.query_params.get("project")
        if not raw_project:
            try:
                maybe_body = await request.json()
                if isinstance(maybe_body, dict) and maybe_body.get("project"):
                    raw_project = str(maybe_body["project"])
            except Exception:
                pass
        if not raw_project:
            return JSONResponse({"error": "必须指定 project"}, status_code=400)
        try:
            project = state.resolve_project(raw_project)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        turn, _ambiguous = state.hub.find_by_session(session_id, project=project)
        if turn is None:
            return JSONResponse({"ok": True, "cancelled": False})
        turn.cancelled = True
        state.cancel_permissions_for(turn, reason="cancelled")
        if turn.service is None:
            return JSONResponse({"ok": True, "cancelled": True})
        did = turn.service.cancel()
        if not did and not turn.cleaning_up and turn.task is not None and not turn.task.done():
            turn.task.cancel()
            did = True
        return JSONResponse({"ok": True, "cancelled": bool(did)})

    async def steer_turn(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        raw_project = body.get("project") or request.query_params.get("project")
        if not raw_project:
            return JSONResponse({"error": "必须指定 project"}, status_code=400)
        try:
            project = state.resolve_project(str(raw_project))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        turn, _ambiguous = state.hub.find_by_session(session_id, project=project)
        if turn is None:
            return JSONResponse({"error": "当前没有运行中的任务"}, status_code=409)
        text = str(body.get("text") or "").strip()
        if not text:
            return JSONResponse({"error": "text 不能为空"}, status_code=400)
        if turn.service is None:
            return JSONResponse({"error": "会话正在初始化，请稍后重试"}, status_code=409)
        result = turn.service.steer(text)
        return JSONResponse({"ok": True, "result": str(result)})

    async def reply_permission(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        perm_id = request.path_params["permission_id"]
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        decision = str(body.get("decision") or "deny").strip()
        session_id = str(body.get("session_id") or "").strip()
        run_id = str(body.get("run_id") or "").strip()
        raw_project = str(body.get("project") or "").strip()
        if not raw_project or not session_id or not run_id or not _valid_session_id(session_id):
            return JSONResponse({"error": "必须指定有效的 project、session_id 和 run_id"}, status_code=400)
        try:
            project = state.resolve_project(raw_project)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            matched = state.resolve_permission(
                perm_id,
                decision,
                session_id=session_id,
                project=project,
                run_id=run_id,
                require_scope=True,
            )
        except PermissionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        if not matched:
            return JSONResponse({
                "ok": False,
                "permission_id": perm_id,
                "decision": decision,
                "reason": "not_found_or_expired",
            })
        return JSONResponse({"ok": True, "permission_id": perm_id, "decision": decision})

    # ---------- Files & Editor ----------
    async def list_files_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
            target = state.resolve_sandbox_path(project, request.query_params.get("rel", ""))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not target.is_dir():
            return JSONResponse({"error": "目标不是目录"}, status_code=400)
        entries: list[dict[str, Any]] = []
        truncated = False
        try:
            children = sorted(
                target.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.casefold()),
            )
            for child in children:
                if child.name.startswith(".") or child.name in _SKIP_DIR_NAMES:
                    continue
                if child.is_file() and secret_file_name(str(child)):
                    continue
                if len(entries) >= MAX_DIR_ENTRIES:
                    truncated = True
                    break
                try:
                    resolved = child.resolve()
                    rel_path = resolved.relative_to(project.resolve())
                except ValueError:
                    continue
                if any(part.startswith(".") for part in rel_path.parts) or secret_file_name(str(resolved)):
                    continue
                rel = rel_path.as_posix()
                try:
                    size = resolved.stat().st_size if resolved.is_file() else 0
                except OSError:
                    size = 0
                entries.append({
                    "name": child.name,
                    "rel": rel,
                    "is_dir": child.is_dir(),
                    "size": size,
                    "ext": child.suffix.lower() if child.is_file() else "",
                })
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("读取目录失败", exc)}, status_code=500)
        return JSONResponse({
            "project": str(project),
            "rel": "" if target == project else target.relative_to(project).as_posix(),
            "entries": entries,
            "truncated": truncated,
        })

    async def read_file_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
            target = state.resolve_sandbox_path(project, request.query_params.get("rel", ""))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        io_target = win_long_path(target)
        if not io_target.is_file():
            return JSONResponse({"error": "文件不存在"}, status_code=404)
        try:
            with io_target.open("rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                raw = fh.read(MAX_FILE_READ_BYTES)
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("读取文件失败", exc)}, status_code=500)
        if b"\x00" in raw[:4096]:
            return JSONResponse({
                "project": str(project),
                "rel": target.relative_to(project).as_posix(),
                "name": target.name,
                "binary": True,
                "size": size,
                "ext": target.suffix.lower(),
            })
        truncated = size > MAX_FILE_READ_BYTES
        reason = None if truncated else _file_format(raw)[1]
        text, redacted_hits = redact(raw.decode("utf-8-sig", errors="replace"))
        return JSONResponse({
            "read_only_reason": reason,
            "version": None if reason or redacted_hits or truncated else hashlib.sha256(raw).hexdigest(),
            "project": str(project),
            "rel": target.relative_to(project).as_posix(),
            "name": target.name,
            "binary": False,
            "size": size,
            "truncated": size > MAX_FILE_READ_BYTES,
            "ext": target.suffix.lower(),
            "content": text,
            "secrets_redacted": redacted_hits,
        })

    async def write_file_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        rel = str(body.get("rel") or "").strip()
        if not rel:
            return JSONResponse({"error": "rel 不能为空"}, status_code=400)
        content = body.get("content")
        if not isinstance(content, str):
            return JSONResponse({"error": "content 必须是字符串"}, status_code=400)
        # Preserve the existing explicit write API. NEXT always supplies the
        # revision of the document it actually opened.
        version = body.get("version")
        if "version" in body and (not isinstance(version, str) or not re.fullmatch("[0-9a-f]{64}", version)):
            return JSONResponse({"error": "缺少有效文件版本，请重新打开文件"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project"))
            target = state.resolve_sandbox_path(project, rel)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if target.is_dir():
            return JSONResponse({"error": "目标路径是目录"}, status_code=400)
        try:
            encoded, version = await asyncio.to_thread(_save_text_version, target, content, version)
        except FileExistsError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except OverflowError as exc:
            return JSONResponse({"error": str(exc)}, status_code=413)
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("保存文件失败", exc)}, status_code=500)
        return JSONResponse({
            "ok": True,
            "rel": target.relative_to(project).as_posix(),
            "size": len(encoded),
            "version": version,
        })

    # ---------- Git Status & Diff ----------
    async def git_status_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        rc, out, err = await asyncio.to_thread(
            _run_git, project, ["-c", "core.quotepath=false", "status", "--porcelain=v1", "-b"],
        )
        if rc != 0:
            return JSONResponse({"is_repo": False, "branch": "", "files": [], "error": _safe_error_text(err.strip()) or "非 Git 仓库"})
        lines = out.splitlines()
        branch = ""
        files: list[dict[str, Any]] = []
        for idx, line in enumerate(lines):
            if idx == 0 and line.startswith("## "):
                branch = line[3:].strip()
                continue
            if len(line) < 4:
                continue
            status = line[:2].strip() or "?"
            path_part = line[3:].strip().strip('"')
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip('"')
            if secret_file_name(str(project / path_part)):
                continue
            files.append({"path": path_part, "status": status})
        return JSONResponse({"is_repo": True, "branch": branch, "files": files})

    async def git_diff_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
            rel = (request.query_params.get("path") or "").strip()
            if rel:
                target = state.resolve_sandbox_path(project, rel)
                rel = target.relative_to(project.resolve()).as_posix()
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        # In an unborn repository --cached compares the index to the
        # empty tree. Also show subsequent unstaged edits to those files.
        head_rc, _, _ = await asyncio.to_thread(_run_git, project, ["rev-parse", "--verify", "HEAD"])
        scopes = [["HEAD"]] if not head_rc else [["--cached"], []]
        chunks = []
        prefix = ["--literal-pathspecs", "-c", "core.quotepath=false", "diff", "--no-ext-diff", "--no-textconv"]
        for scope in scopes:
            paths = [rel] if rel else []
            if not rel:
                rc, names, err = await asyncio.to_thread(
                    _run_git, project, [*prefix, "--name-only", "-z", *scope],
                )
                if rc:
                    break
                paths = [name for name in names.split("\0") if name and not secret_file_name(str(project / name))]
                if not paths:
                    continue
            rc, chunk, err = await asyncio.to_thread(_run_git, project, [*prefix, *scope, "--", *paths])
            if rc:
                break
            if chunk:
                chunks.append(chunk)
        out = "\n".join(chunks)
        if len(out) > MAX_FILE_READ_BYTES:
            cut = out.rfind("\n", 0, MAX_FILE_READ_BYTES)
            raw_diff = out[:cut] if cut > 0 else out[:MAX_FILE_READ_BYTES]
            diff_truncated = True
        else:
            raw_diff = out
            diff_truncated = False
        safe_diff, redacted_hits = redact(raw_diff)
        return JSONResponse({
            "path": rel,
            "diff": safe_diff,
            "truncated": diff_truncated,
            "secrets_redacted": redacted_hits,
            "error": _safe_error_text(err.strip()) if rc != 0 else "",
        })

    # ---------- Safe Settings (Masked Secrets) ----------
    async def get_settings_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        cfg_file = state.config_file_for()
        raw = await asyncio.to_thread(_read_raw_user_config, cfg_file)
        providers_out: list[dict[str, Any]] = []
        for item in raw.get("providers") or []:
            if not isinstance(item, dict):
                continue
            key_val = item.get("api_key") or ""
            providers_out.append({
                "name": str(item.get("name") or ""),
                "display_name": str(item.get("display_name") or ""),
                "model": str(item.get("model") or ""),
                "protocol": str(item.get("protocol") or ""),
                "base_url": _sanitize_target_display(item.get("base_url") or ""),
                "use": str(item.get("use") or ""),
                "api_key_set": bool(str(key_val).strip()),
                "api_key_masked": _mask_secret(key_val),
            })
        mcp_out: list[dict[str, Any]] = []
        raw_mcp = raw.get("mcp_servers")
        if isinstance(raw_mcp, dict):
            for name, cfg in raw_mcp.items():
                if not isinstance(cfg, dict):
                    continue
                mcp_out.append({
                    "name": str(name),
                    "type": str(cfg.get("type") or ("http" if cfg.get("url") else "stdio")),
                    "enabled": bool(cfg.get("enabled", True)),
                    "target": _sanitize_target_display(cfg.get("url") or cfg.get("command") or ""),
                })
        elif isinstance(raw_mcp, list):
            for cfg in raw_mcp:
                if not isinstance(cfg, dict):
                    continue
                mcp_out.append({
                    "name": str(cfg.get("name") or ""),
                    "type": str(cfg.get("type") or ("http" if cfg.get("url") else "stdio")),
                    "enabled": bool(cfg.get("enabled", True)),
                    "target": _sanitize_target_display(cfg.get("url") or cfg.get("command") or ""),
                })
        return JSONResponse({
            "config_path": _display_config_path(cfg_file),
            "providers": providers_out,
            "mcp_servers": mcp_out,
        })

    async def upsert_provider_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        name = str(body.get("name") or "").strip()
        model = str(body.get("model") or "").strip()
        if not name or not model:
            return JSONResponse({"error": "name 和 model 不能为空"}, status_code=400)
        protocol = str(body.get("protocol") or "").strip().lower()
        if protocol and protocol not in _VALID_PROTOCOLS:
            return JSONResponse({"error": "protocol 必须是 anthropic / openai / openai-compat 之一"}, status_code=400)
        has_base_url = "base_url" in body
        base_url = str(body.get("base_url") or "").strip() if has_base_url else ""
        if base_url and not cp_config._valid_provider_base_url(base_url):
            return JSONResponse({"error": "base_url 必须是不含账号密码和控制字符的 http(s) 地址"}, status_code=400)
        display_name = str(body.get("display_name") or "").strip()
        api_key = str(body.get("api_key") or "").strip()
        if "•" in api_key:
            return JSONResponse({"error": "API 密钥不能包含脱敏圆点（•），留空可保留原密钥或请填写真实密钥"}, status_code=400)
        if api_key and not api_key.startswith("${") and not _API_KEY_CHARSET.fullmatch(api_key):
            return JSONResponse({"error": "API 密钥只能包含可见 ASCII 字符，请检查是否混入了空格、换行或全角符号"}, status_code=400)

        def _do_upsert(raw: dict[str, Any]) -> tuple[bool, str | None]:
            providers = raw.get("providers")
            if not isinstance(providers, list):
                providers = []
            existing = next(
                (p for p in providers if isinstance(p, dict) and str(p.get("name") or p.get("use") or "") == name),
                None,
            )
            if existing is None:
                preset = resolve_provider(name)
                eff_proto = protocol or (preset.protocol if preset is not None else "")
                if not eff_proto:
                    return False, "新增提供商需要填写 protocol（openai-compat / openai / anthropic）"
                norm_url = normalize_base_url(base_url, protocol=eff_proto) if base_url else ""
                target_url = norm_url or (preset.base_url if preset is not None else "") or ""
                key_required = preset.api_key_required if preset is not None else not is_loopback_url(target_url)
                has_preset_env = bool(
                    preset is not None
                    and preset.api_key_env
                    and os.environ.get(preset.api_key_env, "").strip()
                )
                if not api_key and key_required and not has_preset_env:
                    return False, "新增提供商需要填写 api_key（或 ${环境变量名}）"
                entry: dict[str, Any] = {"model": model}
                if preset is not None:
                    entry["use"] = preset.key
                    if name != preset.key:
                        entry["name"] = name
                    if protocol and protocol != preset.protocol:
                        entry["protocol"] = protocol
                else:
                    entry["name"] = name
                    entry["protocol"] = eff_proto
                if display_name:
                    entry["display_name"] = display_name
                if norm_url and (preset is None or norm_url != (preset.base_url or "")):
                    entry["base_url"] = norm_url
                if api_key:
                    entry["api_key"] = api_key
                elif not key_required:
                    entry["api_key"] = "local"
                providers.append(entry)
            else:
                preset = resolve_provider(str(existing.get("use") or ""))
                prev_proto = str(existing.get("protocol") or (preset.protocol if preset is not None else "") or "")
                eff_proto = protocol or prev_proto
                prev_raw_url = str(existing.get("base_url") or "")
                prev_target = prev_raw_url or (preset.base_url if preset is not None else "") or ""
                next_raw_url = base_url if has_base_url else prev_raw_url
                if next_raw_url and not existing.get("use_custom_protocol"):
                    next_norm_url = normalize_base_url(next_raw_url, protocol=eff_proto or "openai-compat")
                else:
                    next_norm_url = next_raw_url
                next_target = next_norm_url or (preset.base_url if preset is not None else "") or ""
                same_route = (
                    (eff_proto == prev_proto)
                    and ((not prev_target and not next_target) or same_http_origin(prev_target, next_target))
                )
                if not api_key and not same_route:
                    key_required = preset.api_key_required if preset is not None else not is_loopback_url(next_target)
                    if key_required:
                        return False, "连接地址或协议已变更，请重新填写 API Key"
                existing["model"] = model
                if display_name:
                    existing["display_name"] = display_name
                if protocol:
                    existing["protocol"] = protocol
                if has_base_url:
                    if next_norm_url:
                        existing["base_url"] = next_norm_url
                    else:
                        existing.pop("base_url", None)
                # Preserve existing secret when user leaves api_key empty on the same route.
                if api_key:
                    existing["api_key"] = api_key
            raw["providers"] = providers
            return True, None

        cfg_file = state.config_file_for()
        err_msg = await asyncio.to_thread(_mutate_raw_user_config, cfg_file, _do_upsert)
        if err_msg:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        return JSONResponse({"ok": True, "name": name, "model": model})

    async def delete_provider_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        name = request.path_params["name"]

        def _do_delete(raw: dict[str, Any]) -> tuple[bool, bool]:
            providers = raw.get("providers")
            if not isinstance(providers, list):
                return False, False
            new_list = [
                p for p in providers
                if not (isinstance(p, dict) and str(p.get("name") or p.get("use") or "") == name)
            ]
            if len(new_list) == len(providers):
                return False, False
            raw["providers"] = new_list
            return True, True

        cfg_file = state.config_file_for()
        found = await asyncio.to_thread(_mutate_raw_user_config, cfg_file, _do_delete)
        if not found:
            return JSONResponse({"ok": False, "error": "provider 不存在"}, status_code=404)
        return JSONResponse({"ok": True, "name": name})

    # ---------- Interactive PTY Terminal ----------
    def _check_terminal_project(tid: str, raw_proj: Any) -> Response | None:
        if state.multi_user or raw_proj or len(state.projects()) > 1:
            if not raw_proj:
                return JSONResponse({"error": "必须指定 project"}, status_code=400)
            try:
                project = state.resolve_project(str(raw_proj))
            except PermissionError as exc:
                return JSONResponse({"error": str(exc)}, status_code=403)
            except (ValueError, FileNotFoundError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            if not state.terminals.belongs_to_project(tid, project):
                return JSONResponse({"error": "终端不属于当前项目或用户"}, status_code=403)
        return None

    async def spawn_terminal_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        try:
            body = await request.json()
        except ValueError:
            body = {}
        try:
            cols = int(body.get("cols") or 100) if isinstance(body, dict) else 100
            rows = int(body.get("rows") or 28) if isinstance(body, dict) else 28
        except (ValueError, TypeError):
            return JSONResponse({"error": "cols 和 rows 必须是整数"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project") if isinstance(body, dict) else None)
            loop = asyncio.get_running_loop()
            info = await asyncio.to_thread(state.terminals.spawn, project, cols=cols, rows=rows, loop=loop)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except Exception as exc:
            return JSONResponse({"error": _safe_error_message("启动终端失败", exc)}, status_code=500)
        return JSONResponse(info)

    async def stream_terminal_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        tid = request.path_params["terminal_id"]
        if not state.terminals.exists(tid):
            return JSONResponse({"error": "终端不存在"}, status_code=404)
        proj_err = _check_terminal_project(tid, request.query_params.get("project"))
        if proj_err is not None:
            return proj_err

        async def _term_stream() -> AsyncIterator[bytes]:
            sub = state.terminals.subscribe(tid)
            if sub is None:
                return
            term_session, q, replay = sub
            try:
                from .terminal import strip_ansi
                if replay:
                    joined = "".join(replay)
                    yield _sse_frame("output", {"data": joined, "plain": strip_ansi(joined)})
                while True:
                    try:
                        event = await asyncio.wait_for(q.get(), timeout=HEARTBEAT_SECONDS)
                    except asyncio.TimeoutError:
                        yield b": ping\n\n"
                        continue
                    if event is None:
                        break
                    yield _sse_frame(event["type"], event)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                state.terminals.unsubscribe(term_session, q)

        return StreamingResponse(
            _term_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    async def terminal_input_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        tid = request.path_params["terminal_id"]
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        data = str(body.get("data") or "")
        proj_err = _check_terminal_project(tid, body.get("project") or request.query_params.get("project"))
        if proj_err is not None:
            return proj_err
        ok = await asyncio.to_thread(state.terminals.write, tid, data)
        return JSONResponse({"ok": ok})

    async def terminal_resize_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        tid = request.path_params["terminal_id"]
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        try:
            cols = int(body.get("cols") or 100)
            rows = int(body.get("rows") or 28)
        except (ValueError, TypeError):
            return JSONResponse({"error": "cols 和 rows 必须是整数"}, status_code=400)
        proj_err = _check_terminal_project(tid, body.get("project") or request.query_params.get("project"))
        if proj_err is not None:
            return proj_err
        ok = await asyncio.to_thread(state.terminals.resize, tid, cols, rows)
        return JSONResponse({"ok": ok})

    async def close_terminal_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        tid = request.path_params["terminal_id"]
        proj_err = _check_terminal_project(tid, request.query_params.get("project"))
        if proj_err is not None:
            return proj_err
        ok = await asyncio.to_thread(state.terminals.close, tid)
        return JSONResponse({"ok": ok})

    # ---------- Isolated Live Preview ----------
    async def start_preview_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project"))
            target = state.resolve_sandbox_path(project, str(body.get("rel") or ""))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if target.suffix.lower() not in {".html", ".htm"}:
            return JSONResponse({"error": "仅支持预览 .html / .htm 文件"}, status_code=400)
        if not target.is_file():
            return JSONResponse({"error": "HTML 文件不存在"}, status_code=404)
        try:
            info = await asyncio.to_thread(previews.start, target)
        except Exception as exc:
            return JSONResponse({"error": _safe_error_message("启动预览服务失败", exc)}, status_code=500)
        host_hdr = (request.headers.get("host") or "").strip()
        if host_hdr:
            state.register_frame_ancestor(f"http://{host_hdr}")
        sep = "&" if "?" in info["url"] else "?"
        iframe_url = f"{info['url']}{sep}_cp_preview={DESKTOP_PREVIEW_TOKEN}"
        return JSONResponse({
            "url": iframe_url,
            "direct_url": info["url"],
            "path": info["path"],
            "rel": target.relative_to(project).as_posix(),
            "reused": bool(info.get("reused")),
        })

    async def open_external_preview(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        url = str(body.get("url") or "").strip()
        parsed = urlsplit(url)
        if parsed.scheme != "http" or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost"}:
            return JSONResponse({"error": "仅允许打开本机预览地址"}, status_code=400)
        if not (parsed.port and previews.has_port(parsed.port)):
            return JSONResponse({"error": "预览服务端口未注册"}, status_code=400)
        exe = _find_chromium_executable()
        if not exe:
            return JSONResponse({"error": "未找到 Chrome 或 Edge 可执行文件"}, status_code=404)
        # Always replace any existing/spoofed _cp_preview query param with the live token.
        clean_params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "_cp_preview"]
        clean_params.append(("_cp_preview", DESKTOP_PREVIEW_TOKEN))
        launch_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(clean_params), parsed.fragment))
        try:
            subprocess.Popen(
                [exe, f"--app={launch_url}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=runtime_environment(),
            )
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("启动独立窗口失败", exc)}, status_code=500)
        return JSONResponse({"ok": True, "url": launch_url})

    async def shutdown_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        if state.multi_user:
            scope = current_user_scope()
            if scope is None or not scope.is_admin:
                return JSONResponse({"error": "需要管理员权限"}, status_code=403)
        def _schedule_shutdown() -> None:
            if state._shutdown_task is None or state._shutdown_task.done():
                state._shutdown_task = asyncio.create_task(state.shutdown())

        asyncio.get_running_loop().call_later(0.05, _schedule_shutdown)
        return JSONResponse({"ok": True})

    async def serve_spa(request: Request) -> Response:
        blocked = _guard(request, require_auth=False)
        if blocked is not None:
            return blocked
        rel = request.path_params.get("asset_path", "").lstrip("/")
        if rel == "favicon.ico":
            return Response(status_code=204)
        if state.web_dir is None:
            if rel:
                return JSONResponse({"error": "not_found"}, status_code=404)
            return JSONResponse(
                {"ok": True, "service": "CodePulse API"},
                headers={
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                    "X-Frame-Options": "DENY",
                    "Cache-Control": "no-store",
                },
            )
        if rel:
            candidate = (state.web_dir / rel).resolve()
            if not candidate.is_relative_to(state.web_dir) or not candidate.is_file():
                return JSONResponse({"error": "not_found"}, status_code=404)
            media, _ = mimetypes.guess_type(str(candidate))
            return FileResponse(
                candidate,
                media_type=media or "application/octet-stream",
                headers={
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                    "Cache-Control": "no-store",
                },
            )
        index_path = state.web_dir / "index.html"
        if not index_path.is_file():
            return JSONResponse({"error": "index.html missing"}, status_code=404)
        return FileResponse(
            index_path,
            media_type="text/html; charset=utf-8",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'self'; "
                    "script-src 'self'; "
                    "style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data: blob:; "
                    "font-src 'self' data:; "
                    "connect-src 'self'; "
                    "frame-src http://127.0.0.1:* http://localhost:*; "
                    "object-src 'none'; "
                    "base-uri 'none'; "
                    "frame-ancestors 'none'"
                ),
            },
        )

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        if state.idle_sweep_interval_seconds > 0 and (state._sweep_task is None or state._sweep_task.done()):
            state._sweep_task = asyncio.create_task(state._idle_sweep_loop())
        try:
            yield
        finally:
            sweep_task = state._sweep_task
            state._sweep_task = None
            if sweep_task is not None and not sweep_task.done():
                sweep_task.cancel()
                await asyncio.gather(sweep_task, return_exceptions=True)
            await state.shutdown()

    routes = [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/auth/me", _auth_route(auth_me), methods=["GET"]),
        Route("/api/metrics", _auth_route(metrics_endpoint), methods=["GET"]),
        Route("/api/bootstrap", _auth_route(bootstrap), methods=["GET"]),
        Route("/api/projects", _auth_route(list_projects), methods=["GET"]),
        Route("/api/providers", _auth_route(list_providers), methods=["GET"]),
        Route("/api/sessions", _auth_route(list_sessions_endpoint), methods=["GET"]),
        Route("/api/sessions", _auth_route(create_session_endpoint), methods=["POST"]),
        Route("/api/sessions/{session_id}", _auth_route(get_session_endpoint), methods=["GET"]),
        Route("/api/sessions/{session_id}", _auth_route(rename_session_endpoint), methods=["PATCH"]),
        Route("/api/sessions/{session_id}", _auth_route(delete_session_endpoint), methods=["DELETE"]),
        Route("/api/sessions/{session_id}/messages", _auth_route(post_message_sse), methods=["POST"]),
        Route("/api/sessions/{session_id}/events", _auth_route(get_session_events_sse), methods=["GET"]),
        Route("/api/sessions/{session_id}/cancel", _auth_route(cancel_turn), methods=["POST"]),
        Route("/api/sessions/{session_id}/steer", _auth_route(steer_turn), methods=["POST"]),
        Route("/api/permissions/{permission_id}", _auth_route(reply_permission), methods=["POST"]),
        Route("/api/files", _auth_route(list_files_endpoint), methods=["GET"]),
        Route("/api/files/content", _auth_route(read_file_endpoint), methods=["GET"]),
        Route("/api/files/content", _auth_route(write_file_endpoint), methods=["PUT"]),
        Route("/api/git/status", _auth_route(git_status_endpoint), methods=["GET"]),
        Route("/api/git/diff", _auth_route(git_diff_endpoint), methods=["GET"]),
        Route("/api/settings", _auth_route(get_settings_endpoint), methods=["GET"]),
        Route("/api/settings/provider", _auth_route(upsert_provider_endpoint), methods=["POST"]),
        Route("/api/settings/provider/{name}", _auth_route(delete_provider_endpoint), methods=["DELETE"]),
        Route("/api/terminal", _auth_route(spawn_terminal_endpoint), methods=["POST"]),
        Route("/api/terminal/{terminal_id}/stream", _auth_route(stream_terminal_endpoint), methods=["GET"]),
        Route("/api/terminal/{terminal_id}/input", _auth_route(terminal_input_endpoint), methods=["POST"]),
        Route("/api/terminal/{terminal_id}/resize", _auth_route(terminal_resize_endpoint), methods=["POST"]),
        Route("/api/terminal/{terminal_id}", _auth_route(close_terminal_endpoint), methods=["DELETE"]),
        Route("/api/preview/start", _auth_route(start_preview_endpoint), methods=["POST"]),
        Route("/api/preview/open-external", _auth_route(open_external_preview), methods=["POST"]),
        Route("/api/shutdown", _auth_route(shutdown_endpoint), methods=["POST"]),
        Route("/", serve_spa, methods=["GET"]),
        Route("/{asset_path:path}", serve_spa, methods=["GET"]),
    ]

    return Starlette(debug=False, routes=routes, lifespan=lifespan)
