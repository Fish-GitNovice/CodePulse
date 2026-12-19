"""A shared desktop profile with an explicit file path in every launch context."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid

from PySide6.QtCore import QSettings

from codepulse import userdirs
from codepulse.mutations import atomic_write
from codepulse.session.projects import ProjectRegistry
from codepulse.team.mailbox import file_lock
from codepulse.userdirs import path as user_path

_LEGACY_CONVERSATIONS_MIGRATED_MARKER = ".legacy_account_conversations_migrated"
_LEGACY_CONVERSATIONS_MIGRATION_VERSION = 2
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_PRESERVED_SIGNED_FIELDS = frozenset({"thinking_blocks", "response_items", "signature"})


@dataclass(frozen=True)
class LegacyConversationMigrationResult:
    """Summary of one-time legacy account conversation & project migration."""

    sessions: tuple[str, ...] = ()
    projects: tuple[str, ...] = ()
    activities: int = 0
    pins: int = 0
    workspace_files: int = 0
    rewritten_sessions: int = 0

    @property
    def migrated_any(self) -> bool:
        return bool(
            self.sessions
            or self.projects
            or self.activities
            or self.pins
            or self.workspace_files
            or self.rewritten_sessions
        )


def settings_path() -> Path:
    # 走 userdirs 而不是直接拼 ~/.codepulse：测试与诊断脚本用 CODEPULSE_HOME
    # 重定向整个用户目录时，桌面设置必须跟着走，否则会写进用户真实的 desktop.ini。
    return user_path("desktop.ini")


def _checked(settings):
    settings.sync()
    if settings.status() != QSettings.Status.NoError:
        raise OSError(f"无法读取或保存桌面设置：{settings.fileName()}（{settings.status().name}）")
    return settings


def open_desktop_settings(path=None, *, legacy=None, settings_factory=QSettings):
    """Migrate once, then never consult the process-dependent registry again.

    Publish the complete migration atomically under a process lock. Existing
    profiles are authoritative even when another launch context's old registry
    contains different values. An unreadable profile is reported, not replaced
    with defaults or with that older registry snapshot.
    """
    target = Path(path) if path is not None else settings_path()
    target = target.expanduser().resolve()
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(target.with_name(target.name + ".migration.lock")):
            if not target.exists():
                source = legacy if legacy is not None else settings_factory("CodePulse", "Desktop")
                source.sync()
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(dir=target.parent, prefix="desktop-migrate-",
                                                     suffix=".ini", delete=False) as stream:
                        temporary = Path(stream.name)
                    writer = settings_factory(str(temporary), QSettings.Format.IniFormat)
                    writer.setFallbacksEnabled(False)
                    for key in source.allKeys():
                        writer.setValue(key, source.value(key))
                    writer.setValue("storage/version", 1)
                    writer.setValue("storage/migrated_from", source.fileName())
                    writer.setValue("storage/migrated_at", datetime.now(timezone.utc).isoformat())
                    _checked(writer)
                    del writer
                    os.replace(temporary, target)
                    temporary = None
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
    settings = settings_factory(str(target), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    return _checked(settings)


def profile_stamp(settings) -> tuple | None:
    """A cheap identity for the profile file's current on-disk state.

    Two ints (mtime_ns, size) are enough to tell "someone else wrote since I
    last looked". Returns None when the file cannot be stat'd, which callers
    treat as "unknown — proceed", never as "changed".
    """
    try:
        stat = Path(settings.fileName()).stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def overwritten_by_another_process(settings, stamp: tuple | None) -> bool:
    """True when the profile changed on disk since ``stamp`` was taken.

    The multi-window failure mode: two windows both hold a snapshot in memory;
    the one closed last writes its stale copy and undoes the other's change.
    Callers that only *restore* convenience state (window geometry, last-viewed
    project) should skip their write in that case and keep the newer values.
    """
    if stamp is None:
        return False
    current = profile_stamp(settings)
    if current is None:
        return False
    return current != stamp


def _read_path_list(settings, key: str) -> list[str]:
    raw = settings.value(key, [])
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if isinstance(item, str) and item.strip()]
    return []


def _safe_resolve(raw: str | Path) -> Path | None:
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def _copy_session_tree_atomic(source: Path, dest: Path) -> bool:
    """Copy one session directory into ``dest`` without leaving partial state."""
    if dest.exists():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.parent / f".migrating-{dest.name}-{uuid.uuid4().hex[:8]}"
    try:
        shutil.copytree(source, staging)
        os.replace(staging, dest)
        return True
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _merge_workspace_files(source_root: Path, dest_root: Path) -> int:
    """Copy non-``.codepulse`` workspace files from legacy ``chats/`` without overwriting."""
    if not source_root.is_dir():
        return 0
    copied = 0
    dest_root.mkdir(parents=True, exist_ok=True)
    for root, dirnames, filenames in os.walk(source_root):
        rel_dir = Path(root).relative_to(source_root)
        # 跳过 .codepulse 元数据目录（会话档案已单独按安全规则迁移）。
        if rel_dir == Path("."):
            dirnames[:] = [d for d in dirnames if d != ".codepulse"]
        target_dir = dest_root / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            src_file = Path(root) / filename
            dst_file = target_dir / filename
            if dst_file.exists():
                continue
            try:
                shutil.copy2(src_file, dst_file)
                copied += 1
            except OSError:
                continue
    return copied


def _build_legacy_path_rewriter(legacy_chats: Path, target_chats: Path):
    """Build a case-insensitive path rewriter supporting both ``\\`` and ``/`` forms."""
    legacy_win = str(legacy_chats.resolve())
    legacy_win_escaped = legacy_win.replace("\\", "\\\\")
    legacy_posix = legacy_chats.resolve().as_posix()
    target_win = str(target_chats.resolve())
    target_win_escaped = target_win.replace("\\", "\\\\")
    target_posix = target_chats.resolve().as_posix()
    # 仅匹配完整路径前缀（后面紧跟分隔符、空白、引号、标点或串尾），同时覆盖嵌套 JSON 字符串中的双反斜杠。
    patterns: list[tuple[re.Pattern[str], str]] = []
    seen: set[str] = set()
    for src, dst in (
        (legacy_win_escaped, target_win_escaped),
        (legacy_win, target_win),
        (legacy_posix, target_posix),
    ):
        key = src.casefold()
        if key in seen:
            continue
        seen.add(key)
        patterns.append((
            re.compile(re.escape(src) + r"(?=$|[\\/'\"\s,;:)\]}<>])", re.IGNORECASE),
            dst,
        ))

    def _rewrite_str(text: str) -> str:
        updated = text
        for pattern, replacement in patterns:
            updated = pattern.sub(lambda _m, rep=replacement: rep, updated)
        return updated

    def _rewrite_value(value):
        if isinstance(value, str):
            return _rewrite_str(value)
        if isinstance(value, list):
            changed = False
            out = []
            for item in value:
                new_item = _rewrite_value(item)
                if new_item is not item:
                    changed = True
                out.append(new_item)
            return out if changed else value
        if isinstance(value, dict):
            changed = False
            out = {}
            for k, v in value.items():
                if k in _PRESERVED_SIGNED_FIELDS:
                    out[k] = v
                    continue
                new_v = _rewrite_value(v)
                if new_v is not v:
                    changed = True
                out[k] = new_v
            return out if changed else value
        return value

    return _rewrite_value


def _rewrite_session_legacy_paths(
    session_dir: Path,
    legacy_dirs: list[Path],
    target_chats: Path,
) -> bool:
    """Rewrite legacy ``chats`` absolute paths inside ``conversation.jsonl`` safely."""
    from codepulse.mutations import win_long_path
    conv_file = win_long_path(session_dir / "conversation.jsonl")
    if not conv_file.is_file() or not legacy_dirs:
        return False
    rewriters = [_build_legacy_path_rewriter(src, target_chats) for src in legacy_dirs]
    try:
        st = conv_file.stat()
        raw_lines = conv_file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False

    changed = False
    new_lines: list[str] = []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            new_lines.append(line)
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            new_lines.append(line)
            continue
        updated = obj
        for rewriter in rewriters:
            updated = rewriter(updated)
        if updated != obj:
            changed = True
            new_lines.append(json.dumps(updated, ensure_ascii=False))
        else:
            new_lines.append(line)

    if not changed:
        return False

    tmp_path = conv_file.with_name(f".rewrite-{uuid.uuid4().hex[:8]}.jsonl")
    try:
        tmp_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        os.utime(tmp_path, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp_path, conv_file)
        return True
    except OSError:
        tmp_path.unlink(missing_ok=True)
        return False


def _read_migration_marker_version(marker: Path) -> int:
    if not marker.exists():
        return 0
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return int(data.get("version", 1))
    except (OSError, ValueError, TypeError):
        pass
    return 1


def migrate_legacy_account_conversations(
    home: str | Path | None = None,
    *,
    settings_factory=QSettings,
) -> LegacyConversationMigrationResult:
    """将旧版登录账号目录（``<home>/users/*``）中的对话记录、作品文件与空间一次性合并回全局目录。

    移除登录功能后，默认工作区路径从 ``~/.codepulse/users/<id>/chats`` 退回
    ``~/.codepulse/chats``，桌面端配置从 ``~/.codepulse/users/<id>/desktop.ini``
    退回 ``~/.codepulse/desktop.ini``。本函数按旧账号目录修改时间从新到旧：

    1. 将 ``users/<id>/chats/.codepulse/sessions/desktop`` 中含 ``conversation.jsonl``
       的会话档案完整复制到全局 ``chats/.codepulse/sessions/desktop``（不覆盖已有会话，
       也不删除旧账号原件）；
    2. 将 ``users/<id>/chats`` 下除 ``.codepulse`` 外的作品与工作区文件补齐复制到全局
       ``chats/``，并把迁移会话中的旧绝对路径重写到全局 ``chats/``（保留 ``thinking_blocks``
       等签名字段原样不动），确保右侧 HTML 预览能正常走本地 HTTP 服务执行脚本；
    3. 将 ``users/<id>/desktop.ini`` 中仍存在的项目路径、项目自定义名称、活动排序时间戳
       （自动把旧默认工作区路径哈希重映射到全局默认工作区）与置顶状态补齐到全局 ``desktop.ini``；
    4. 写入带版本号的迁移标记文件，避免日后用户主动删除会话或移除项目后被旧文件复活。
    """
    home_dir = (Path(home).expanduser() if home is not None else userdirs.home()).resolve()
    users_dir = home_dir / "users"
    marker = home_dir / _LEGACY_CONVERSATIONS_MIGRATED_MARKER
    if not users_dir.is_dir():
        return LegacyConversationMigrationResult()
    if _read_migration_marker_version(marker) >= _LEGACY_CONVERSATIONS_MIGRATION_VERSION:
        return LegacyConversationMigrationResult()

    try:
        user_dirs = sorted(
            (entry for entry in users_dir.iterdir() if entry.is_dir()),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return LegacyConversationMigrationResult()
    if not user_dirs:
        return LegacyConversationMigrationResult()

    home_dir.mkdir(parents=True, exist_ok=True)
    migrated_sessions: list[str] = []
    migrated_projects: list[str] = []
    migrated_activities = 0
    migrated_pins = 0
    migrated_workspace_files = 0
    rewritten_sessions = 0

    with file_lock(marker.with_name(marker.name + ".lock")):
        marker_version = _read_migration_marker_version(marker)
        if marker_version >= _LEGACY_CONVERSATIONS_MIGRATION_VERSION:
            return LegacyConversationMigrationResult()

        target_chats = (home_dir / "chats").resolve()
        target_sessions_dir = target_chats / ".codepulse" / "sessions" / "desktop"
        legacy_chats_dirs = [(d / "chats").resolve() for d in user_dirs if (d / "chats").is_dir()]

        # 仅在首次（marker_version == 0）执行会话档案与 desktop.ini 合并，避免升级时复活用户已删除项。
        if marker_version == 0:
            # 1) 复制旧账号默认工作区下的桌面端会话档案（仅复制带 conversation.jsonl 的目录与单文件 .json）。
            for user_dir in user_dirs:
                legacy_sessions_dir = user_dir / "chats" / ".codepulse" / "sessions" / "desktop"
                if not legacy_sessions_dir.is_dir():
                    continue
                try:
                    entries = sorted(legacy_sessions_dir.iterdir(), key=lambda p: p.name)
                except OSError:
                    continue
                for entry in entries:
                    if entry.is_dir():
                        if not _SAFE_SESSION_ID.fullmatch(entry.name):
                            continue
                        if not (entry / "conversation.jsonl").is_file():
                            continue
                        dest = target_sessions_dir / entry.name
                        if not dest.exists() and _copy_session_tree_atomic(entry, dest):
                            migrated_sessions.append(entry.name)
                    elif entry.is_file() and entry.suffix == ".json":
                        stem = entry.stem
                        if not _SAFE_SESSION_ID.fullmatch(stem):
                            continue
                        dest = target_sessions_dir / entry.name
                        if not dest.exists():
                            target_sessions_dir.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(entry, dest)
                            migrated_sessions.append(stem)

            # 2) 合并旧账号 desktop.ini 中的项目列表、名称、活动时间戳与置顶标记。
            target_ini = home_dir / "desktop.ini"
            target_settings = settings_factory(str(target_ini), QSettings.Format.IniFormat)
            target_settings.setFallbacksEnabled(False)
            _checked(target_settings)

            existing_paths = _read_path_list(target_settings, "projects/paths")
            existing_norm: set[str] = set()
            allowed_project_keys: set[str] = set()
            for raw_path in existing_paths:
                resolved = _safe_resolve(raw_path)
                if resolved is not None:
                    existing_norm.add(str(resolved).casefold())
                    allowed_project_keys.add(ProjectRegistry.session_key(resolved))

            removed_norm: set[str] = set()
            for raw_path in _read_path_list(target_settings, "projects/removed"):
                resolved = _safe_resolve(raw_path)
                if resolved is not None:
                    removed_norm.add(str(resolved).casefold())

            target_chats_norm = str(target_chats).casefold()
            target_chats_key = ProjectRegistry.session_key(target_chats)
            allowed_project_keys.add(target_chats_key)

            settings_dirty = False
            for user_dir in user_dirs:
                legacy_ini = user_dir / "desktop.ini"
                if not legacy_ini.is_file():
                    continue
                legacy_settings = settings_factory(str(legacy_ini), QSettings.Format.IniFormat)
                legacy_settings.setFallbacksEnabled(False)
                legacy_settings.sync()
                if legacy_settings.status() != QSettings.Status.NoError:
                    continue

                legacy_chats = (user_dir / "chats").resolve()
                legacy_chats_norm = str(legacy_chats).casefold()
                legacy_chats_key = ProjectRegistry.session_key(legacy_chats)

                for raw_path in _read_path_list(legacy_settings, "projects/paths"):
                    resolved = _safe_resolve(raw_path)
                    if resolved is None or not resolved.is_dir():
                        continue
                    norm = str(resolved).casefold()
                    if norm in {target_chats_norm, legacy_chats_norm} or norm in removed_norm:
                        continue
                    proj_key = ProjectRegistry.session_key(resolved)
                    allowed_project_keys.add(proj_key)
                    if norm not in existing_norm:
                        existing_paths.append(str(resolved))
                        existing_norm.add(norm)
                        migrated_projects.append(str(resolved))
                        settings_dirty = True
                        # 补齐新迁入项目的上次停留会话指针（若目标尚未设置）。
                        legacy_last = legacy_settings.value(proj_key, None)
                        if legacy_last and target_settings.value(proj_key, None) is None:
                            target_settings.setValue(proj_key, legacy_last)
                    # 补齐自定义显示名（若目标尚未设置）。
                    meta_name_key = ProjectRegistry.metadata_key(resolved) + "/name"
                    legacy_name = str(legacy_settings.value(meta_name_key, "") or "").strip()
                    if legacy_name and not str(target_settings.value(meta_name_key, "") or "").strip():
                        target_settings.setValue(meta_name_key, legacy_name)
                        settings_dirty = True

                for key in legacy_settings.allKeys():
                    if key.startswith("activity/projects/session/"):
                        rest = key[len("activity/"):]
                        proj_key, sep, sid = rest.rpartition("/")
                        if not sep or not sid:
                            continue
                        if proj_key == legacy_chats_key:
                            dest_key = f"activity/{target_chats_key}/{sid}"
                        elif proj_key in allowed_project_keys:
                            dest_key = key
                        else:
                            continue
                        if target_settings.value(dest_key, None) is None:
                            value = legacy_settings.value(key)
                            if value is not None:
                                target_settings.setValue(dest_key, value)
                                migrated_activities += 1
                                settings_dirty = True
                    elif key.startswith("session_pins/projects/session/"):
                        if not legacy_settings.value(key, False, type=bool):
                            continue
                        rest = key[len("session_pins/"):]
                        proj_key, sep, sid = rest.rpartition("/")
                        if not sep or not sid:
                            continue
                        if proj_key == legacy_chats_key:
                            dest_key = f"session_pins/{target_chats_key}/{sid}"
                        elif proj_key in allowed_project_keys:
                            dest_key = key
                        else:
                            continue
                        if target_settings.value(dest_key, None) is None:
                            target_settings.setValue(dest_key, True)
                            migrated_pins += 1
                            settings_dirty = True

            if migrated_projects:
                target_settings.setValue("projects/paths", existing_paths)
                settings_dirty = True
            if settings_dirty:
                _checked(target_settings)

        # 3) 补齐旧默认工作区下的作品/文件，并把全局会话里的旧默认工作区绝对路径重写到新路径。
        if marker_version < 2:
            for legacy_chats in legacy_chats_dirs:
                migrated_workspace_files += _merge_workspace_files(legacy_chats, target_chats)
            if target_sessions_dir.is_dir() and legacy_chats_dirs:
                try:
                    session_entries = sorted(target_sessions_dir.iterdir(), key=lambda p: p.name)
                except OSError:
                    session_entries = []
                for session_entry in session_entries:
                    if session_entry.is_dir() and _rewrite_session_legacy_paths(
                        session_entry, legacy_chats_dirs, target_chats,
                    ):
                        rewritten_sessions += 1

        result = LegacyConversationMigrationResult(
            sessions=tuple(migrated_sessions),
            projects=tuple(migrated_projects),
            activities=migrated_activities,
            pins=migrated_pins,
            workspace_files=migrated_workspace_files,
            rewritten_sessions=rewritten_sessions,
        )
        try:
            payload = {
                "version": _LEGACY_CONVERSATIONS_MIGRATION_VERSION,
                "migrated_at": datetime.now(timezone.utc).isoformat(),
                "sessions": list(result.sessions),
                "projects": list(result.projects),
                "activities": result.activities,
                "pins": result.pins,
                "workspace_files": result.workspace_files,
                "rewritten_sessions": result.rewritten_sessions,
            }
            atomic_write(marker, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", mode=0o600)
        except OSError:
            pass
        return result


