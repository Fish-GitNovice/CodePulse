"""产物判定：谁是用户要的成品，与界面无关。

这一层刻意不碰 Qt——后台定时任务进程（``automation``）要在无人值守的执行里
登记产物，而它是「没有聊天界面」的独立服务；判定逻辑一旦依赖 PySide6，
后台就得为了认一个路径把整套界面依赖拉起来。

界面部分（卡片、面板、图标）在 :mod:`desktop_artifacts`，它从这里取判定。
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from .mutations import atomic_write, atomic_write_bytes, file_lock, win_long_path
from .permission.rule import secret_file_name
from .toolnames import canonical_tool_name

MAX_ARTIFACT_SNAPSHOT_BYTES = 16 * 1024 * 1024
_DELIVERABLES_INDEX_VERSION = 1

# 媒体生成工具的输出就是用户要的东西，不需要再显式声明。
IMPLICIT_ARTIFACT_TOOLS = frozenset({
    'generate_image',
    'generate_video',
    'mcp__comfyui__generate_image',
    'mcp__comfyui__generate_video',
})
ARTIFACT_TOOLS = frozenset({'deliver'}) | IMPLICIT_ARTIFACT_TOOLS


@dataclass(frozen=True)
class ArtifactSnapshot:
    """Immutable session-local copy captured when a deliverable is registered."""
    path: Path
    sha256: str
    size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            'path': str(self.path),
            'sha256': self.sha256,
            'size': self.size,
        }


@dataclass(frozen=True)
class ArtifactRecord:
    """Declared deliverable path, verification label, optional snapshot, and summary."""
    path: Path
    note: str = ''
    snapshot: ArtifactSnapshot | None = None
    summary: str = ''
    digest: str = ''

    def to_dict(self) -> dict[str, Any]:
        return {'path': str(self.path), 'note': self.note, 'summary': self.summary,
                'digest': self.digest, 'snapshot': self.snapshot.to_dict() if self.snapshot else None}


def file_sha256(path: Path, *, max_bytes: int = MAX_ARTIFACT_SNAPSHOT_BYTES) -> tuple[str, int] | None:
    """Return ``(sha256_hex, size)`` for a regular file within ``max_bytes``."""
    try:
        target = win_long_path(path)
        st = target.stat()
        if st.st_size > max_bytes:
            return None
        digest = hashlib.sha256()
        total = 0
        with target.open('rb') as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return None
                digest.update(chunk)
        return digest.hexdigest(), total
    except OSError:
        return None


def capture_artifact_snapshot(path: Path, session_dir: Path) -> ArtifactSnapshot | None:
    """Save a content-addressed copy of ``path`` under ``session_dir/artifacts``."""
    try:
        resolved = path.resolve()
        if secret_file_name(str(resolved)) is not None:
            return None
        io_src = win_long_path(resolved)
        if not io_src.is_file():
            return None
        st = io_src.stat()
        if st.st_size > MAX_ARTIFACT_SNAPSHOT_BYTES:
            return None
        with io_src.open('rb') as handle:
            data = handle.read(MAX_ARTIFACT_SNAPSHOT_BYTES + 1)
        if len(data) > MAX_ARTIFACT_SNAPSHOT_BYTES:
            return None
        digest = hashlib.sha256(data).hexdigest()
        artifacts_root = (Path(session_dir) / 'artifacts').resolve()
        target = (artifacts_root / digest[:16] / resolved.name).resolve()
        if not target.is_relative_to(artifacts_root):
            return None
        io_dst = win_long_path(target)
        existing = file_sha256(target) if io_dst.is_file() else None
        if existing is None or existing != (digest, len(data)):
            atomic_write_bytes(target, data, durable=False)
        return ArtifactSnapshot(path=target, sha256=digest, size=len(data))
    except (OSError, ValueError):
        return None


def _artifact_payload(content: Any):
    try:
        data = content if isinstance(content, dict) else json.loads(content)
    except (TypeError, ValueError):
        return None
    if isinstance(data, dict) and 'content' in data and isinstance(data['content'], str):
        try:
            inner = json.loads(data['content'])
            if isinstance(inner, dict):
                data = inner
        except (TypeError, ValueError):
            pass
    return data if isinstance(data, dict) else None


def artifact_digest(content: Any) -> str:
    data = _artifact_payload(content)
    return str(data.get('content_sha256') or '') if data else ''


def artifact_snapshot(content: Any) -> ArtifactSnapshot | None:
    """Extract optional snapshot metadata from a tool result payload."""
    data = _artifact_payload(content)
    if data is None:
        return None
    raw = data.get('snapshot')
    if not isinstance(raw, dict):
        return None
    raw_path = raw.get('path')
    digest = raw.get('sha256')
    size = raw.get('size')
    if (not isinstance(raw_path, str) or not raw_path.strip()
            or not isinstance(digest, str) or len(digest) != 64
            or not isinstance(size, int) or isinstance(size, bool) or size < 0):
        return None
    try:
        int(digest, 16)
        snap_path = Path(raw_path).expanduser().resolve()
    except (OSError, ValueError):
        return None
    return ArtifactSnapshot(path=snap_path, sha256=digest.lower(), size=size)


def _is_valid_snapshot_path(snap_path: Path, *, workspace_root: Path | None = None) -> bool:
    """Verify snapshot path resides inside ``.codepulse/sessions[/<client>]/<id>/artifacts/`` and is not a secret or symlink."""
    from .safe_paths import is_link

    if secret_file_name(str(snap_path)) is not None:
        return False
    if is_link(win_long_path(snap_path)):
        return False
    if workspace_root is not None:
        try:
            if not snap_path.resolve().is_relative_to(workspace_root.resolve()):
                return False
        except (OSError, ValueError):
            return False
    parts = [p.lower() for p in snap_path.parts]
    if '..' in parts:
        return False
    try:
        art_idx = len(parts) - 1 - parts[::-1].index('artifacts')
    except ValueError:
        return False
    if art_idx >= len(parts) - 1 or '.' in parts[art_idx + 1:]:
        return False
    session_id = parts[art_idx - 1]
    if session_id in {'', '.', '..'}:
        return False
    from .sessions import CLIENTS, CLIENT_TERMINAL
    client_subdirs = {c.lower() for c in CLIENTS if c != CLIENT_TERMINAL}
    # Terminal layout: .../.codepulse/sessions/<id>/artifacts/<file...>
    if art_idx >= 3 and parts[art_idx - 2] == 'sessions' and parts[art_idx - 3] == '.codepulse':
        return session_id not in client_subdirs
    # Scoped client layout (e.g. desktop): .../.codepulse/sessions/<client>/<id>/artifacts/<file...>
    return (
        art_idx >= 4
        and parts[art_idx - 2] in client_subdirs
        and parts[art_idx - 3] == 'sessions'
        and parts[art_idx - 4] == '.codepulse'
    )


def resolve_artifact_source(
    path: Path,
    snapshot: ArtifactSnapshot | None,
    *,
    workspace_root: Path | None = None,
) -> tuple[Path, bool]:
    """Return ``(effective_path, is_snapshot)``.

    Uses the original live path when its content still matches the delivered
    snapshot (so relative assets and live edits continue to work). Falls back
    to the immutable session snapshot if the disk path was overwritten by
    another session/task or removed.
    """
    target, saved, _ = checked_artifact_source(path, snapshot, workspace_root=workspace_root)
    return target, saved


def checked_artifact_source(path: Path, snapshot: ArtifactSnapshot | None, *,
                            workspace_root: Path | None = None, digest: str = '') -> tuple[Path, bool, bool]:
    """Resolve once and tell callers whether the selected file matches the delivery."""
    if snapshot is None:
        if not digest:
            return path, False, True  # Legacy path-only record, no version to compare.
        from .documents.document_text import DOCUMENT_SIZE_LIMIT
        current = file_sha256(path, max_bytes=DOCUMENT_SIZE_LIMIT) if path.is_file() else None
        return path, False, current is not None and current[0] == digest
    try:
        io_live = win_long_path(path)
        if io_live.is_file() and io_live.stat().st_size == snapshot.size:
            current = file_sha256(path)
            if current is not None and current[0] == snapshot.sha256:
                return path, False, True
    except OSError:
        pass
    try:
        resolved_snap = snapshot.path.resolve()
        # Derive workspace root from the snapshot's own `.codepulse` anchor and verify live path sits under it when possible.
        effective_root = workspace_root
        if effective_root is None:
            low_parts = [p.lower() for p in resolved_snap.parts]
            if '.codepulse' in low_parts:
                cp_idx = len(low_parts) - 1 - low_parts[::-1].index('.codepulse')
                if cp_idx > 0:
                    snap_ws = Path(*resolved_snap.parts[:cp_idx]).resolve()
                    try:
                        if path.resolve(strict=False).is_relative_to(snap_ws):
                            effective_root = snap_ws
                    except (OSError, ValueError):
                        pass
        if (
            _is_valid_snapshot_path(resolved_snap, workspace_root=effective_root)
            and win_long_path(resolved_snap).is_file()
            and file_sha256(resolved_snap) == (snapshot.sha256, snapshot.size)
        ):
            return resolved_snap, True, True
    except OSError:
        pass
    return path, False, False


def _deliverables_index_path(root: Path) -> Path:
    return Path(root).resolve() / '.codepulse' / 'deliverables.json'


def _deliverables_key(root: Path, path: Path) -> tuple[str, str] | None:
    try:
        resolved_root = Path(root).resolve()
        resolved_path = Path(path).resolve()
        if not resolved_path.is_relative_to(resolved_root):
            return None
        rel = resolved_path.relative_to(resolved_root)
        if not rel.parts or rel.parts[0] == '.codepulse':
            return None
        posix = rel.as_posix()
        return os.path.normcase(posix), posix
    except (OSError, ValueError):
        return None


def _read_deliverables_index(index_path: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(win_long_path(index_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    files = raw.get('files')
    if not isinstance(files, dict):
        return {}
    return {str(k): v for k, v in files.items() if isinstance(v, dict)}


def record_workspace_deliverable(root: Path, path: Path, session_id: str, *, sha256: str = '') -> None:
    """Record which session owns a delivered file in ``root`` so other sessions do not silently overwrite it."""
    sid = str(session_id or '').strip()
    if not sid:
        return
    key_pair = _deliverables_key(root, path)
    if key_pair is None:
        return
    key, rel_posix = key_pair
    index_path = _deliverables_index_path(root)
    try:
        with file_lock(index_path):
            files = _read_deliverables_index(index_path)
            files[key] = {
                'path': rel_posix,
                'session_id': sid,
                'sha256': str(sha256 or ''),
                'updated_at': time.time(),
            }
            payload = json.dumps(
                {'version': _DELIVERABLES_INDEX_VERSION, 'files': files},
                ensure_ascii=False,
                indent=2,
            )
            atomic_write(index_path, payload, durable=False)
    except OSError:
        pass


def find_foreign_deliverable(root: Path, path: Path, session_id: str) -> dict[str, Any] | None:
    """Return owner metadata if ``path`` was delivered by a different session in ``root``."""
    sid = str(session_id or '').strip()
    if not sid:
        return None
    key_pair = _deliverables_key(root, path)
    if key_pair is None:
        return None
    key, _rel_posix = key_pair
    index_path = _deliverables_index_path(root)
    try:
        with file_lock(index_path):
            entry = _read_deliverables_index(index_path).get(key)
    except OSError:
        return None
    if not isinstance(entry, dict):
        return None
    owner = str(entry.get('session_id') or '').strip()
    if not owner or owner == sid:
        return None
    return entry


def _purge_session_index(index_path: Path, sid: str) -> int:
    if not win_long_path(index_path).is_file():
        return 0
    try:
        with file_lock(index_path):
            files = _read_deliverables_index(index_path)
            removed = 0
            kept: dict[str, dict[str, Any]] = {}
            for key, entry in files.items():
                if str(entry.get('session_id') or '').strip() == sid:
                    removed += 1
                else:
                    kept[key] = entry
            if removed:
                payload = json.dumps(
                    {'version': _DELIVERABLES_INDEX_VERSION, 'files': kept},
                    ensure_ascii=False,
                    indent=2,
                )
                atomic_write(index_path, payload, durable=False)
            return removed
    except OSError:
        return 0


def release_session_deliverables(root: Path, session_id: str) -> int:
    """Remove deliverable and file-owner entries belonging to a deleted session."""
    sid = str(session_id or '').strip()
    if not sid:
        return 0
    removed = _purge_session_index(_deliverables_index_path(root), sid)
    removed += _purge_session_index(_file_owners_index_path(root), sid)
    return removed


def _file_owners_index_path(root: Path) -> Path:
    return Path(root).resolve() / '.codepulse' / 'file_owners.json'


def record_workspace_file_owner(root: Path, path: Path, session_id: str) -> None:
    """Track which session last modified a workspace file so another session's rewind cannot clobber it."""
    sid = str(session_id or '').strip()
    if not sid:
        return
    key_pair = _deliverables_key(root, path)
    if key_pair is None:
        return
    key, rel_posix = key_pair
    index_path = _file_owners_index_path(root)
    try:
        with file_lock(index_path):
            files = _read_deliverables_index(index_path)
            existing = files.get(key)
            if isinstance(existing, dict) and str(existing.get('session_id') or '').strip() == sid:
                return
            files[key] = {
                'path': rel_posix,
                'session_id': sid,
                'updated_at': time.time(),
            }
            payload = json.dumps(
                {'version': _DELIVERABLES_INDEX_VERSION, 'files': files},
                ensure_ascii=False,
                indent=2,
            )
            atomic_write(index_path, payload, durable=False)
    except OSError:
        pass


def find_foreign_file_owner(root: Path, path: Path, session_id: str) -> dict[str, Any] | None:
    """Return foreign session metadata if another session later modified or delivered ``path``."""
    foreign_deliverable = find_foreign_deliverable(root, path, session_id)
    if foreign_deliverable is not None:
        return foreign_deliverable
    sid = str(session_id or '').strip()
    if not sid:
        return None
    key_pair = _deliverables_key(root, path)
    if key_pair is None:
        return None
    key, _rel_posix = key_pair
    index_path = _file_owners_index_path(root)
    if not win_long_path(index_path).is_file():
        return None
    try:
        with file_lock(index_path):
            entry = _read_deliverables_index(index_path).get(key)
    except OSError:
        return None
    if not isinstance(entry, dict):
        return None
    owner = str(entry.get('session_id') or '').strip()
    if not owner or owner == sid:
        return None
    return entry


STANDALONE_DELIVERABLE_SUFFIXES = frozenset({
    '.html', '.htm', '.svg', '.docx', '.xlsx', '.xlsm', '.pptx', '.pdf',
})

_OVERWRITE_INTENT_HINTS = (
    '覆盖', '替换', '重写',
    'overwrite', 'replace', 'rewrite',
)

_GENERIC_ARTIFACT_STEMS = frozenset({
    'index', 'main', 'app', 'demo', 'test', 'page', 'report',
    'game', 'data', 'file', 'home', 'site', 'web', 'view', 'list', 'form', 'card', 'info',
})

_NEGATION_PREFIX_RE = re.compile(
    r"(?:不要|别|勿|切勿|禁止|避免|不可|不能|不许|无需|不用|\bdon't|\bdo\s+not|\bnever|\bavoid)[^,，。；;\n]{0,12}$"
)

_MAX_RUN_GUARD_TOTAL_BYTES = 32 * 1024 * 1024


def _current_turn_user_text(conversation: Any) -> str | None:
    """Return lowercased visible user text for the current turn, or ``None`` if absent."""
    history = getattr(conversation, 'history', None) if conversation is not None else None
    if not history:
        return None
    parts: list[str] = []
    for msg in reversed(history):
        if getattr(msg, 'role', None) != 'user' or getattr(msg, 'tool_results', None):
            continue
        text = str(getattr(msg, 'content', '') or '').strip()
        if not text:
            continue
        parts.append(text)
        if not getattr(msg, 'steering_id', ''):
            break
    if not parts:
        return None
    parts.reverse()
    return '\n'.join(parts).lower()


def _has_unnegated_token(text_lower: str, token: str, *, ascii_boundary: bool = True) -> bool:
    """Return True if ``token`` appears without a preceding negation in the same clause."""
    if not token:
        return False
    escaped = re.escape(token)
    if ascii_boundary:
        if token[0].isascii() and (token[0].isalnum() or token[0] == '_'):
            escaped = r'(?<![a-z0-9_])' + escaped
        if token[-1].isascii() and (token[-1].isalnum() or token[-1] == '_'):
            escaped = escaped + r'(?![a-z0-9_])'
    for match in re.finditer(escaped, text_lower):
        prefix = text_lower[:match.start()]
        if not _NEGATION_PREFIX_RE.search(prefix):
            return True
    return False


def _user_named_file(text_lower: str, path: Path) -> bool:
    """Return True when ``path``'s filename or non-generic stem appears unnegated in ``text_lower``."""
    name_lower = path.name.lower()
    if _has_unnegated_token(text_lower, name_lower):
        return True
    stem_lower = path.stem.lower()
    if not stem_lower or stem_lower in _GENERIC_ARTIFACT_STEMS:
        return False
    min_len = 3 if stem_lower.isascii() else 2
    if len(stem_lower) < min_len:
        return False
    return _has_unnegated_token(text_lower, stem_lower)


def user_requested_file_replacement(conversation: Any, path: Path) -> bool | None:
    """Return True if the current-turn user message indicates modifying/replacing ``path``.

    Returns ``None`` when there are no visible user text messages (e.g. direct tool tests).
    """
    current_text = _current_turn_user_text(conversation)
    if current_text is None:
        return None
    if _user_named_file(current_text, path):
        return True
    return any(_has_unnegated_token(current_text, hint) for hint in _OVERWRITE_INTENT_HINTS)


def has_other_workspace_sessions(root: Path, session_id: str) -> bool:
    """Return True if ``root/.codepulse/sessions`` already contains another session."""
    sid = str(session_id or '').strip()
    sessions_root = Path(root).resolve() / '.codepulse' / 'sessions'
    if not win_long_path(sessions_root).is_dir():
        return False
    try:
        for child in sessions_root.iterdir():
            if not child.is_dir():
                continue
            if child.name == 'desktop':
                for desk_child in child.iterdir():
                    if desk_child.is_dir() and desk_child.name != sid:
                        return True
            elif child.name != sid:
                return True
    except OSError:
        return False
    return False


def find_preexisting_space_deliverable(
    root: Path,
    path: Path,
    session_id: str,
    *,
    current_session_tracked: set[str] | None = None,
) -> dict[str, Any] | None:
    """Detect foreign-owned or pre-existing standalone deliverables in multi-session workspaces.

    Covers three cases without interfering with ordinary multi-session code edits:
    1. Any file explicitly delivered by another session in ``deliverables.json``.
    2. Standalone deliverable files (``.html/.htm/.svg/.docx/.xlsx/.pptx/.pdf``) written
       by another session in ``file_owners.json``.
    3. Pre-existing standalone deliverable files in a workspace that already has earlier
       sessions and was not created/tracked in the current session.
    """
    foreign_deliverable = find_foreign_deliverable(root, path, session_id)
    if foreign_deliverable is not None:
        return foreign_deliverable
    sid = str(session_id or '').strip()
    if not sid:
        return None
    if path.suffix.lower() not in STANDALONE_DELIVERABLE_SUFFIXES:
        return None
    foreign_owner = find_foreign_file_owner(root, path, session_id)
    if foreign_owner is not None:
        return foreign_owner
    key_pair = _deliverables_key(root, path)
    if key_pair is None:
        return None
    key, rel_posix = key_pair
    tracked = current_session_tracked or set()
    if key in tracked:
        return None
    if has_other_workspace_sessions(root, sid):
        return {'path': rel_posix, 'session_id': '历史会话'}
    return None


def snapshot_protected_deliverables(
    root: Path | str,
    session_id: str,
    conversation: Any,
    *,
    current_session_tracked: set[str] | None = None,
) -> dict[Path, tuple[int, int, str, bytes]]:
    """Capture pre-command bytes of foreign/pre-existing deliverables in ``root``.

    Used around shell ``run`` commands so even scripts/redirections cannot silently
    overwrite another session's deliverable when the user did not ask to replace it.
    """
    sid = str(session_id or '').strip()
    if not sid:
        return {}
    resolved_root = Path(root).resolve()
    tracked = current_session_tracked or set()
    candidates: dict[Path, None] = {}

    from .session.lease import active_project_lease_count, inspect_session_lease

    active_owner_cache: dict[str, bool] = {}
    active_peer_files: set[Path] = set()

    def _owner_actively_running(owner_id: str) -> bool:
        cached = active_owner_cache.get(owner_id)
        if cached is not None:
            return cached
        live = inspect_session_lease(resolved_root, owner_id) is not None
        active_owner_cache[owner_id] = live
        return live

    # 1. All foreign-owned entries in deliverables.json (skip actively running peer sessions).
    deliv_index = _deliverables_index_path(resolved_root)
    if win_long_path(deliv_index).is_file():
        try:
            with file_lock(deliv_index):
                entries = _read_deliverables_index(deliv_index)
        except OSError:
            entries = {}
        for entry in entries.values():
            owner = str(entry.get('session_id') or '').strip()
            rel = str(entry.get('path') or '').strip()
            if not owner or owner == sid or not rel:
                continue
            cand = (resolved_root / rel).resolve()
            if not cand.is_relative_to(resolved_root):
                continue
            if _owner_actively_running(owner):
                active_peer_files.add(cand)
                continue
            candidates[cand] = None

    # 2. Foreign-owned standalone deliverables in file_owners.json (skip actively running peer sessions).
    owners_index = _file_owners_index_path(resolved_root)
    if win_long_path(owners_index).is_file():
        try:
            with file_lock(owners_index):
                entries = _read_deliverables_index(owners_index)
        except OSError:
            entries = {}
        for entry in entries.values():
            owner = str(entry.get('session_id') or '').strip()
            rel = str(entry.get('path') or '').strip()
            if not owner or owner == sid or not rel:
                continue
            cand = (resolved_root / rel).resolve()
            if not (cand.is_relative_to(resolved_root) and cand.suffix.lower() in STANDALONE_DELIVERABLE_SUFFIXES):
                continue
            if _owner_actively_running(owner):
                active_peer_files.add(cand)
                continue
            candidates[cand] = None

    # 3. Pre-existing root-level standalone deliverables in multi-session workspaces.
    # An active peer may be producing a new root-level file. Do not treat
    # those live outputs as pre-existing deliverables (BUG-14c).
    own_leases = 1 if inspect_session_lease(resolved_root, sid) is not None else 0
    other_active_leases = active_project_lease_count(resolved_root) - own_leases
    if has_other_workspace_sessions(resolved_root, sid) and other_active_leases <= 0:
        try:
            for item in win_long_path(resolved_root).iterdir():
                if not item.is_file():
                    continue
                if item.suffix.lower() not in STANDALONE_DELIVERABLE_SUFFIXES:
                    continue
                cand = item.resolve()
                if cand in active_peer_files:
                    continue
                key_pair = _deliverables_key(resolved_root, cand)
                if key_pair is not None and key_pair[0] not in tracked:
                    candidates[cand] = None
        except OSError:
            pass

    guarded: dict[Path, tuple[int, int, str, bytes]] = {}
    total_bytes = 0
    current_text = _current_turn_user_text(conversation)
    for cand in candidates:
        try:
            if secret_file_name(str(cand)) is not None:
                continue
            if current_text is not None and _user_named_file(current_text, cand):
                continue
            io_cand = win_long_path(cand)
            if not io_cand.is_file():
                continue
            st = io_cand.stat()
            if st.st_size > MAX_ARTIFACT_SNAPSHOT_BYTES or total_bytes + st.st_size > _MAX_RUN_GUARD_TOTAL_BYTES:
                continue
            data = io_cand.read_bytes()
            if len(data) > MAX_ARTIFACT_SNAPSHOT_BYTES or total_bytes + len(data) > _MAX_RUN_GUARD_TOTAL_BYTES:
                continue
            digest = hashlib.sha256(data).hexdigest()
            guarded[cand] = (st.st_mtime_ns, len(data), digest, data)
            total_bytes += len(data)
        except OSError:
            continue
    return guarded


def protect_command_inputs(root: Path, sid: str, command: str, guarded: dict) -> dict[Path, Path]:
    """Block known write targets and keep original bytes for opaque commands.

    A before/after comparison cannot attribute a file change to a process. In
    particular it never authorizes a write to the working copy on return.
    """
    from .sessions import get_session_file_path

    if not guarded:
        return {}
    # This preflight covers common explicit output targets. It is NOT used as
    # proof that an arbitrary program is safe or wrote any particular path.
    writing = re.search(
        r"(?i)(?:>{1,2}|\b(?:rm|del|erase|mv|move|cp|copy|tee|remove-item|set-content|out-file|"
        r"add-content|writefile(?:sync)?|unlink(?:sync)?|remove|rename|replace|truncate|"
        r"write_text|write_bytes|writealltext|writeallbytes|rmtree)\b|"
        r"\bopen\s*\([^)]*,\s*[\x22'][rwax+]*[wax+])", command,
    )
    # A read and a write often occur in the same command (copy/export).
    # Remove only the source operand. A second mention as a destination
    # must still block the command, and all inputs are still snapshotted.
    literal = r"""(?:'[^'\r\n]*'|"[^"\r\n]*")"""
    refs = re.sub(rf"(?i)\bPath\(\s*r?{literal}\s*\)\s*\.read_(?:bytes|text)\s*\(", "(", command)
    refs = re.sub(
        rf"(?im)(^|[;&|])\s*(?:cat|type|get-content|cp|copy|copy-item)\s+(?:{literal}|[^\s;&|<>]+)(?=\s|[>|])",
        r"\1 ", refs,
    )
    normalized = os.path.normcase(refs.replace("\\", "/")).replace("\\", "/")
    backups = {}
    folder = get_session_file_path(str(root), sid).parent / "artifacts"
    for path, (_, size, digest, data) in guarded.items():
        rel = path.relative_to(root.resolve()).as_posix()
        needle = os.path.normcase(rel).replace("\\", "/")
        if writing and re.search(r"(?<![\w.-])" + re.escape(needle) + r"(?![\w.-])", normalized):
            raise PermissionError(f"命令涉及受保护的成品文件 {rel}，请指定独立输出文件或先确认替换。")
        target = folder / digest / path.name
        if not target.resolve().is_relative_to(folder.parent.resolve()):
            raise OSError("会话备份路径无效")
        if file_sha256(target) != (digest, size):
            atomic_write_bytes(target, data, durable=True)
        backups[path] = target
    return backups


def changed_command_inputs(guarded: dict, backups: dict[Path, Path]) -> dict[str, str]:
    """Report conflicts without overwriting an editor's concurrent save."""
    return {str(path): str(backup) for path, backup in backups.items()
            if file_sha256(path) != (guarded[path][2], guarded[path][1])}


def artifact_path(name, arguments, content, is_error, root):
    name = canonical_tool_name(name)
    if name not in ARTIFACT_TOOLS:
        return None
    arguments = arguments if isinstance(arguments, dict) else {}
    raw = arguments.get('path')
    if name in IMPLICIT_ARTIFACT_TOOLS:
        if is_error:
            return None
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict) or data.get('status') != 'ok':
            return None
        raw = data.get('path')
    elif is_error:
        # 校验没通过的成品仍然是用户要的那个文件：卡片保留并标注「校验未通过」，
        # 否则入口连同文件名一起消失，用户只看到一句「部分完成」。
        # 文件不存在、交付的是目录这类错误没有可交付的东西，照旧不出卡片。
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            return None
        verification = data.get('verification') if isinstance(data, dict) else None
        if not isinstance(verification, dict) or verification.get('status') != 'failed':
            return None
        raw = data.get('path') or raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        path = Path(raw).expanduser()
        return (path if path.is_absolute() else Path(root) / path).resolve()
    except (OSError, ValueError):
        return None


def _clean_summary_text(value: Any, *, max_len: int = 120) -> str:
    if not isinstance(value, str):
        return ''
    text = ' '.join(value.split()).strip()
    if not text:
        return ''
    if len(text) > max_len:
        return text[:max_len - 1].rstrip() + '…'
    return text


def artifact_summary(name: str, arguments: Any, content: Any) -> str:
    """Extract a concise human-readable introduction for a delivered artifact."""
    canonical = canonical_tool_name(name)
    if canonical not in ARTIFACT_TOOLS:
        return ''
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict) and 'content' in data and isinstance(data['content'], str):
        try:
            inner = json.loads(data['content'])
            if isinstance(inner, dict):
                data = inner
        except (TypeError, ValueError):
            pass
    if isinstance(data, dict):
        summary = _clean_summary_text(data.get('summary'))
        if summary:
            return summary
    args = arguments if isinstance(arguments, dict) else {}
    summary = _clean_summary_text(args.get('summary'))
    if summary:
        return summary
    if canonical in IMPLICIT_ARTIFACT_TOOLS:
        return _clean_summary_text(args.get('prompt'), max_len=72)
    return ''


def verification_note(content):
    """交付声明的补充说明：读不到内容或结构没过时，卡片上要写清楚是哪一种。"""
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return ''
    verification = data.get('verification') if isinstance(data, dict) else None
    if not isinstance(verification, dict):
        return ''
    # Only show a positive file-check label when it has real validator evidence;
    # a model's bare "passed" declaration does not establish that a file was read.
    checks = verification.get('checks')
    if verification.get('status') == 'passed' and isinstance(checks, list):
        for check in checks:
            if (isinstance(check, dict) and check.get('kind') == 'file' and check.get('passed')
                    and isinstance(check.get('evidence'), dict)
                    and check['evidence'].get('status') == 'structure_valid'):
                from .verification import file_verification
                if file_verification(check['evidence'])['status'] == 'partial':
                    return '部分检查完成'
                return '文件检查通过'
    return {'unverified': '内容未校验', 'unsupported': '格式未校验', 'failed': '校验未通过',
            'partial': '部分检查完成'}.get(
        verification.get('status'), '')


def validation_update(name, arguments, content, root):
    """An explicit later check may update an existing artifact, never create one."""
    if canonical_tool_name(name) != 'validate_file':
        return None
    try:
        report = json.loads(content)
        if not isinstance(report, dict) or 'status' not in report:
            return None
        raw = arguments.get('path')
        if not isinstance(raw, str) or not raw.strip():
            return None
        path = (Path(root) / Path(raw).expanduser()).resolve()
        if report.get('path') and (Path(root) / report['path']).resolve() != path:
            return None
        from .verification import file_verification
        note = verification_note(json.dumps({'verification': file_verification(report)}))
        return path, note
    except (TypeError, ValueError, OSError):
        return None


def validation_updates(name, arguments, content, root):
    """File acceptance and standalone validation update the same saved cards."""
    if canonical_tool_name(name) != 'verify_task':
        update = validation_update(name, arguments, content, root)
        return [update] if update is not None else []
    try:
        report = json.loads(content)
        requested = {(Path(root) / Path(check['path']).expanduser()).resolve()
                     for check in arguments.get('checks', [])
                     if check.get('kind') == 'file' and check.get('path')}
        updates = []
        for check in report.get('checks', []):
            evidence = check.get('evidence', {})
            if check.get('kind') != 'file' or not evidence.get('path'):
                continue
            path = (Path(root) / evidence['path']).resolve()
            if path in requested:
                update = validation_update('validate_file', {'path': str(path)}, json.dumps(evidence), root)
                if update is not None:
                    if not check.get('passed') and update[1] == '文件检查通过':
                        # Bounded tool output may omit layout/calculation detail.
                        # The acceptance check's failure must still be retained.
                        update = path, '部分检查完成'
                    updates.append(update)
        return updates
    except (TypeError, ValueError, OSError, AttributeError):
        return []


def verification_matches(content, path, snapshot, *, digest=None, root=None):
    """Do not transfer a later verdict to a different delivered version."""
    expected = snapshot.sha256 if snapshot else digest
    if not expected:  # Legacy entries without a snapshot had only a live path.
        return True
    try:
        data = _artifact_payload(content)
        if not data:
            return False
        if 'checks' not in data:
            return data.get('content_sha256') == expected
        for check in data['checks']:
            evidence = check.get('evidence') or {}
            if check.get('kind') != 'file' or not evidence.get('path'):
                continue
            candidate = (Path(root or '.') / evidence['path']).resolve()
            if candidate == path:
                return evidence.get('content_sha256') == expected
        return False
    except (AttributeError, TypeError, ValueError, OSError):
        return False


def history_artifact_records(history, root) -> list[ArtifactRecord]:
    """按出现顺序返回 ``ArtifactRecord(路径, 标注, 快照)``；同一路径只留最后一次。"""
    calls: dict[str, Any] = {}
    entries: dict[Path, ArtifactRecord] = {}
    artifact_names = ARTIFACT_TOOLS | {'validate_file', 'verify_task'}
    resolved_root = None
    for message in history:
        for call in message.tool_uses:
            if canonical_tool_name(call.name) in artifact_names:
                calls[call.tool_use_id] = call
        if not calls:
            continue
        for result in message.tool_results:
            call = calls.get(result.tool_use_id)
            if call is None:
                continue
            if resolved_root is None:
                resolved_root = Path(root).resolve()
            content, failed = result.content, result.is_error
            if isinstance(content, str) and content.lstrip().startswith('{'):
                try:
                    envelope = json.loads(content)
                    if isinstance(envelope, dict) and 'content' in envelope:
                        content = envelope['content']
                        failed = failed or envelope.get('is_error', False)
                except (TypeError, ValueError):
                    pass
            updates = validation_updates(call.name, call.input, content, resolved_root)
            for path, note in updates:
                if path in entries:
                    prev = entries[path]
                    if not verification_matches(content, path, prev.snapshot, digest=prev.digest, root=resolved_root):
                        continue
                    entries[path] = ArtifactRecord(
                        path=prev.path, note=note, snapshot=prev.snapshot, summary=prev.summary, digest=prev.digest,
                    )
            if updates:
                continue
            path = artifact_path(call.name, call.input, content, failed, resolved_root)
            if path is not None:
                snap = artifact_snapshot(content)
                summary = artifact_summary(call.name, call.input, content)
                digest = artifact_digest(content)
                entries[path] = ArtifactRecord(
                    path=path, note=verification_note(content), snapshot=snap, summary=summary, digest=digest,
                )
    return list(entries.values())


def history_artifact_entries(history, root):
    """按出现顺序返回 ``(路径, 标注)``；同一路径只留最后一次。

    定时任务要把标注一起存下来（后台进程没有界面，重开时只能靠存下的数据
    还原卡片），工作台只要路径。
    """
    # This two-field compatibility format cannot carry a snapshot reference.
    return [(record.snapshot.path if record.snapshot and
             _is_valid_snapshot_path(record.snapshot.path, workspace_root=Path(root)) and
             file_sha256(record.snapshot.path) == (record.snapshot.sha256, record.snapshot.size)
             else record.path, record.note) for record in history_artifact_records(history, root)]


def history_artifacts(history, root):
    return [record.path for record in history_artifact_records(history, root)]
