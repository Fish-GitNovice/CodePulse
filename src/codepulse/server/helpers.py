"""Shared helpers, serialization, config mutation, and HTTP auth guards for ``codepulse.server``."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import subprocess
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .. import bounded_yaml, userdirs
from ..agent.runner_helpers import result_code_from_content
from ..config import load_effective
from ..git_safety import git_executable, inspection_environment
from ..llm import ImageBlock, ThinkingBlock, ToolResultBlock, ToolUseBlock
from ..mutations import atomic_write, atomic_write_bytes, file_lock, win_long_path
from ..secret_guard import MASK, redact
from ..tool.search import IGNORED_DIRS
from ..turn_presentation import action, command_exit, verification_hint
from ..user_scope import UserScope, bind_user_scope
from ..verification import display_outcome

if TYPE_CHECKING:
    from .state import ServerState

_LOG = logging.getLogger(__name__)

MAX_FILE_READ_BYTES = 512 * 1024
MAX_FILE_WRITE_BYTES = 2 * 1024 * 1024
MAX_IMAGES_PER_TURN = 8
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
        # A failed read must never supply an empty baseline for a write.
        try:
            raw = bounded_yaml.load(config_path)
        except FileNotFoundError:
            raw = {}
        if not isinstance(raw, dict) or ("providers" in raw and not isinstance(raw["providers"], list)):
            raise ValueError("配置结构无效")
        changed, result = mutator(raw)
        if changed:
            atomic_write(
                config_path,
                bounded_yaml.dump(raw, sort_keys=False),
                mode=0o600,
            )
        return result


def _parse_image_attachments(raw_images: Any) -> list[ImageBlock]:
    if raw_images is None:
        return []
    if not isinstance(raw_images, list):
        raise ValueError("images 必须为图片数组")
    if len(raw_images) > MAX_IMAGES_PER_TURN:
        raise ValueError(f"收到 {len(raw_images)} 张图片，单轮最多 {MAX_IMAGES_PER_TURN} 张，请分批提交")
    blocks: list[ImageBlock] = []
    for index, item in enumerate(raw_images, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 张图片格式无效")
        label = f"第 {index} 张图片"
        media_type = str(item.get("media_type") or "image/png").strip().lower()
        if media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
            raise ValueError(f"{label}格式不受支持，仅接受 PNG、JPEG、WebP 和 GIF")
        raw_b64 = str(item.get("data") or "").strip()
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        if len(raw_b64) > (MAX_IMAGE_BYTES * 4 // 3) + 16:
            raise ValueError(f"{label}超过 8 MiB")
        try:
            decoded = base64.b64decode(raw_b64, validate=True)
        except ValueError as exc:
            raise ValueError(f"{label}的 Base64 数据无效") from exc
        if not decoded or len(decoded) > MAX_IMAGE_BYTES:
            raise ValueError(f"{label}内容为空或超过 8 MiB")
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


def _bearer_from_request(request: Request) -> str:
    header = (request.headers.get("authorization") or "").strip()
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""


GuardFn = Callable[..., Response | None]
AuthRouteFn = Callable[[Callable[[Request], Any]], Callable[[Request], Any]]


def make_auth_guards(state: ServerState) -> tuple[GuardFn, AuthRouteFn]:
    """Build loopback host/origin/token guard and authenticated route wrapper for ``state``."""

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

    return _guard, _auth_route
