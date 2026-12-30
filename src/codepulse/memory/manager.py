"""Markdown notes with atomic writes and per-scope bounded indexes."""
from __future__ import annotations

import logging
import uuid
import hashlib
import os
from contextlib import ExitStack, contextmanager
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from ..mutations import atomic_write, file_lock
from ..permission.rule import secret_file_name
from ..safe_paths import plain_child
from ..secret_guard import redact, redact_json_value
from ..prompt.budget import MEMORY_BYTES, bounded_data_text
from ..user_scope import resolve_user_key, scope_hash
from ..userdirs import path as user_path

MAX_ENTRYPOINT_LINES = 200
MAX_ENTRYPOINT_BYTES = 25_000
TYPE_ALIASES = {
    "user_preference": "user",
    "correction_feedback": "feedback",
    "project_knowledge": "project",
    "reference_material": "reference",
    "episodic_event": "episodic",
    "event": "episodic",
    "personal_fact": "fact",
    "user_fact": "fact",
}
USER_SCOPED_TYPES = frozenset({"user", "feedback", "episodic", "fact"})
MEMORY_TYPES = {"user", "feedback", "project", "reference", "episodic", "fact"}
_LOCK = threading.RLock()
MAX_NOTE_BYTES = 128 * 1024
_EXPIRES = re.compile(r"^<!-- expires_at=([0-9T:.+-]{20,40}) --> ")


def _expiry(value) -> datetime | None:
    """A missing, ambiguous or malformed expiry must never authorize deletion."""
    try:
        parsed = datetime.fromisoformat(str(value)) if value else None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def _active_index(text: str) -> str:
    if "<!-- expires_at=" not in text:
        return text
    now = datetime.now(timezone.utc)
    kept = []
    for line in text.splitlines():
        marker = _EXPIRES.match(line)
        expires = _expiry(marker.group(1)) if marker else None
        if expires is None or expires > now:
            kept.append(line)
    return "\n".join(kept).strip()


def bounded_index(text: str) -> str:
    lines = text.splitlines()
    limited = "\n".join(lines[:MAX_ENTRYPOINT_LINES])
    marker = "\n(index truncated)"
    data = limited.encode("utf-8")
    if len(lines) > MAX_ENTRYPOINT_LINES or len(data) > MAX_ENTRYPOINT_BYTES:
        limited = data[:MAX_ENTRYPOINT_BYTES - len(marker.encode())].decode("utf-8", errors="ignore")
        if len(data) > MAX_ENTRYPOINT_BYTES:
            limited = limited.rpartition("\n")[0] or limited
        return limited + marker
    return limited


def parse_frontmatter(text: str) -> tuple[dict, str]:
    match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)(.*)\Z", text, re.DOTALL)
    if not match:
        return {}, text
    from .. import bounded_yaml

    header = bounded_yaml.loads(match.group(1))
    return (header if isinstance(header, dict) else {}), match.group(2)


@dataclass(frozen=True)
class MemoryFile:
    path: Path
    scope: str
    name: str
    description: str
    type: str
    body: str
    header: dict
    version: str = ''


class MemoryManager:
    def __init__(
        self,
        work_dir: str | Path,
        user_dir: str | Path | None = None,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> None:
        self.project_root = Path(work_dir).resolve()
        self._project_key = hashlib.sha256(os.path.normcase(str(self.project_root)).encode()).hexdigest()[:24]
        self.project_dir = self.project_root / ".codepulse" / "memory"
        tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
        self.tenant_id = tid
        self.user_id = uid
        if user_dir is not None:
            self.user_dir = Path(user_dir).resolve()
        elif uid:
            self.user_dir = (user_path("memory") / "users" / scope_hash(tid, uid)).resolve()
        else:
            self.user_dir = Path(user_path("memory")).resolve()
        # 索引快照缓存：MEMORY.md 是 system prompt 的组成部分，桌面端每轮都会
        # 重建 system prompt。文本没变就复用上一份字符串，保证内容不变时
        # 逐字节一致——prompt cache 的前缀匹配才不会因为重新拼装而打断。
        self._reminder_cache_key: tuple | None = None
        self._reminder_cache_text: str = ""
        self._user_index_cache: tuple[tuple[int, int, int], str] | None = None

    def _validated_dir(self, scope: str, directory: Path) -> Path | None:
        """Ensure memory directory cannot escape its owning root via symlinks."""
        root = self.project_root if scope == "project" else self.user_dir
        try:
            return plain_child(root, directory.relative_to(root)).resolve()
        except (OSError, ValueError, RuntimeError):
            return None

    @contextmanager
    def _write_guard(self):
        # Different projects can share a user index. Acquire both locks in stable order.
        with _LOCK, ExitStack() as stack:
            indexes = {self.user_dir / "MEMORY.md", self.project_dir / "MEMORY.md"}
            for index in sorted(indexes, key=lambda p: os.path.normcase(str(p))):
                stack.enter_context(file_lock(index))
            yield

    def _scan(self, *, expired: bool = False) -> list[MemoryFile]:
        now = datetime.now(timezone.utc)
        memories = []
        for scope, directory in (("project", self.project_dir), ("user", self.user_dir)):
            base = self._validated_dir(scope, directory)
            if base is None or not base.is_dir():
                continue
            for path in directory.glob("*.md"):
                try:
                    if path.name.upper() == "MEMORY.MD":
                        continue
                    path = plain_child(base, Path(path.name))
                    stat = path.stat()
                    if (not path.is_file() or stat.st_nlink != 1 or stat.st_size > MAX_NOTE_BYTES
                            or secret_file_name(str(path))):
                        continue
                    raw_note = path.read_bytes()
                    header, body = parse_frontmatter(raw_note.decode("utf-8"))
                    deadline = _expiry(header.get("expires_at"))
                    if expired != (deadline is not None and deadline <= now):
                        continue
                    kind = header.get("type", (header.get("metadata") or {}).get("type", ""))
                    kind = TYPE_ALIASES.get(str(kind), str(kind))
                    if kind not in MEMORY_TYPES:
                        continue
                    name = str(header.get("name") or header.get("title") or path.stem)
                    desc = str(header.get("description") or next((line for line in body.splitlines() if line.strip()), ""))
                    memories.append(MemoryFile(path, scope, redact(name)[0][:200], redact(desc)[0][:300],
                                               kind, body, header, hashlib.sha256(raw_note).hexdigest()))
                except (OSError, ValueError, RuntimeError, yaml.YAMLError, AttributeError):
                    continue
        # Preserve deterministic order within ties without letting an ASCII
        # title outrank a newer preference in a bounded prompt index.
        memories.sort(key=lambda note: str(note.path))
        memories.sort(key=lambda note: str(note.header.get("updated") or note.header.get("created") or ""), reverse=True)
        memories.sort(key=lambda note: (note.type not in {"user", "feedback"}, note.type in {"fact", "episodic"}))
        return memories

    def load_all(self) -> list[MemoryFile]:
        with _LOCK:
            return self._scan()

    get_memories = load_all
    loadAll = load_all
    getMemories = load_all

    def list_files(self) -> tuple[list[str], list[str]]:
        """List both scopes without rebuilding indexes or reading note bodies."""
        def names(scope: str, directory: Path) -> list[str]:
            base = self._validated_dir(scope, directory)
            if base is None:
                return []
            try:
                return sorted(p.name for p in directory.iterdir() if p.is_file() and p.suffix.lower() == ".md"
                              and p.resolve().is_relative_to(base))
            except FileNotFoundError:
                return []
            except OSError:
                logging.getLogger(__name__).warning("无法读取记忆目录：%s", directory, exc_info=True)
                return []
        with _LOCK:
            return names("project", self.project_dir), names("user", self.user_dir)

    @classmethod
    def index_line(cls, note: MemoryFile) -> str:
        deadline = _expiry(note.header.get("expires_at"))
        marker = f"<!-- expires_at={deadline.isoformat()} --> " if deadline else ""
        event_date = note.header.get("event_date")
        date_tag = f", {cls._one_line(str(event_date))[:40]}" if isinstance(event_date, str) and event_date.strip() else ""
        if note.type in {"episodic", "fact"}:
            marker += f"<!-- origin={note.header.get('origin_project', 'unknown')} --> "
        return marker + f"- [{cls._one_line(note.name)}]({note.path.name}) ({note.type}{date_tag}) — {cls._one_line(note.description)}"

    def rebuild_index(self, *, missing_only: bool = False, scopes: set[str] | None = None) -> None:
        with self._write_guard():
            notes = self._scan()
            for scope, directory in (("project", self.project_dir), ("user", self.user_dir)):
                base = self._validated_dir(scope, directory)
                if base is None:
                    continue
                items = [note for note in notes if note.scope == scope]
                if not directory.exists() and not items:
                    continue
                if scopes is not None and scope not in scopes:
                    continue
                try:
                    index_file = plain_child(base, Path("MEMORY.md"))
                except ValueError:
                    continue
                if missing_only and index_file.exists():
                    continue
                lines = [self.index_line(n) for n in items]
                atomic_write(index_file, bounded_index("\n".join(lines)), mode=0o600)
            self._reminder_cache_key = None
            self._user_index_cache = None

    rebuildIndex = rebuild_index

    @staticmethod
    def _one_line(text: str) -> str:
        return " ".join(text.split()).replace("[", "(").replace("]", ")")

    def allows_personal_note(self, header: dict) -> bool:
        return (os.getenv("CODEPULSE_SHARE_PERSONAL_MEMORY", "").lower() in {"1", "true", "on"}
                or header.get("origin_project") == self._project_key)

    def _visible_user_index(self, text: str) -> str:
        visible = []
        for line in text.splitlines():
            line = _EXPIRES.sub("", line)
            match = re.match(r"<!-- origin=([a-f0-9]{24}|unknown) --> ", line)
            if match or re.search(r"\.md\) \((?:episodic|fact)[,)]", line):
                if not self.allows_personal_note({"origin_project": match[1] if match else None}):
                    continue
                if match:
                    line = line[match.end():]
            visible.append(line)
        return "\n".join(visible)

    def _full_user_index(self, path: Path) -> str:
        # MEMORY.md is a shared, bounded preview. Only overflow needs a full scan.
        # Cache the unfiltered lines, since expiry and sharing can change between turns.
        with _LOCK:
            stat = path.stat()
            key = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if self._user_index_cache is None or self._user_index_cache[0] != key:
                lines = (self.index_line(n) for n in self._scan() if n.scope == "user")
                self._user_index_cache = key, "\n".join(lines)
            return self._user_index_cache[1]

    def read_index(self, scope: str) -> str:
        directory = self.project_dir if scope == "project" else self.user_dir
        base = self._validated_dir(scope, directory)
        if base is None:
            return ""
        try:
            root = self.project_root if scope == "project" else self.user_dir
            path = plain_child(root, (directory / "MEMORY.md").relative_to(root))
            if (not path.is_file() or path.stat().st_nlink != 1
                    or not path.resolve().is_relative_to(base) or secret_file_name(str(path))):
                return ""
            with path.open("r", encoding="utf-8-sig") as handle:
                raw = handle.read(MAX_ENTRYPOINT_BYTES + 1)
                if len(raw) > MAX_ENTRYPOINT_BYTES:
                    raw = raw[:MAX_ENTRYPOINT_BYTES].rpartition("\n")[0] or raw[:MAX_ENTRYPOINT_BYTES]
            if scope == "user" and raw.rstrip().endswith("(index truncated)"):
                raw = self._full_user_index(path)
            active = _active_index(raw.strip())
            if scope == "user":
                active = bounded_index(self._visible_user_index(active))
            return redact(active)[0]
        except (OSError, UnicodeError, ValueError, RuntimeError):
            return ""

    def build_system_reminder(self, *, preview: bool = False) -> str:
        from .context_trust import approved
        with _LOCK:
            snapshots = []
            for scope, directory in (("user", self.user_dir), ("project", self.project_dir)):
                text = self.read_index(scope)
                if scope == "project" and not preview and not approved(self.project_root, "memory", text):
                    continue
                if text:
                    snapshots.append((scope, directory, text))
            key = tuple(snapshots)
            if key == self._reminder_cache_key:
                return self._reminder_cache_text
            parts = []
            for scope, directory, text in snapshots:
                lines = text.splitlines()
                line_limit = MAX_ENTRYPOINT_LINES // len(snapshots) - 4
                if len(lines) > line_limit:
                    text = "\n".join(lines[:line_limit]) + "\n(index truncated)"
                parts.append(bounded_data_text(
                    f"{scope} memory directory: {directory}\n{text}", MEMORY_BYTES // len(snapshots) - 8, "记忆索引"))
            self._reminder_cache_key = key
            self._reminder_cache_text = bounded_index("\n\n".join(parts))
            return self._reminder_cache_text

    load_index = build_system_reminder
    buildSystemReminder = build_system_reminder

    def _safe_path(self, directory: Path, filename: str, *, scope: str = "") -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.md", filename) or filename.upper() == "MEMORY.MD":
            raise ValueError("无效的记忆文件名")
        base = self._validated_dir(scope or ("user" if directory == self.user_dir else "project"), directory)
        if base is None:
            raise ValueError("记忆目录越界")
        path = plain_child(base, Path(filename))
        if path.exists() and (not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > MAX_NOTE_BYTES):
            raise ValueError("记忆文件类型、链接数或大小不符合要求")
        resolved = path.resolve()
        if not resolved.is_relative_to(base) or secret_file_name(str(resolved)):
            raise ValueError("记忆路径越界")
        return path

    def _generation(self, scope: str, directory: Path) -> str:
        base = self._validated_dir(scope, directory)
        if base is None:
            raise ValueError("记忆目录越界")
        try:
            with plain_child(base, Path(".generation")).open("rb") as handle:
                return handle.read(64).decode("ascii")
        except FileNotFoundError:
            return ""

    def generations(self):
        with self._write_guard():
            return {scope: self._generation(scope, directory)
                    for scope, directory in (("user", self.user_dir), ("project", self.project_dir))}

    def apply(self, actions: list[dict], *, generations=None, versions=None) -> list[str]:
        saved = []
        changed: set[str] = set()
        with self._write_guard():
            for action in actions:
                filename = "<unknown>"
                try:
                    if not isinstance(action, dict):
                        from dataclasses import asdict
                        action = asdict(action)
                    operation = action.get("action", "create")
                    kind = TYPE_ALIASES.get(action.get("type"), action.get("type"))
                    if operation == "create":
                        if kind not in MEMORY_TYPES:
                            continue
                        scope = "user" if kind in USER_SCOPED_TYPES else "project"
                        slug = action.get("slug") or action.get("name")
                        if not isinstance(slug, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", slug):
                            continue
                        filename = f"{kind}_{slug}.md"
                    else:
                        scope = action.get("level")
                        filename = action.get("filename", "")
                    if scope not in {"user", "project"}:
                        continue
                    directory = self.user_dir if scope == "user" else self.project_dir
                    path = self._safe_path(directory, filename)
                    if generations is not None and self._generation(scope, directory) != generations.get(scope):
                        continue
                    if operation in ("update", "delete") and versions is not None:
                        expected = versions.get((scope, filename))
                        if not expected or not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                            continue
                    old_header = {}
                    if path.exists():
                        if operation == "create":
                            continue  # Never silently replace a different topic sharing the slug.
                        old_header, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
                    if operation == "delete":
                        if path.exists():
                            path.unlink()
                            changed.add(scope)
                            saved.append(filename)
                        continue
                    if operation not in {"create", "update"} or (operation == "update" and not path.exists()):
                        continue
                    kind = kind or TYPE_ALIASES.get(old_header.get("type"), old_header.get("type"))
                    if kind not in MEMORY_TYPES or scope != ("user" if kind in USER_SCOPED_TYPES else "project"):
                        continue
                    body = action.get("content") or action.get("body")
                    title = action.get("title") or action.get("name") or old_header.get("name")
                    if not isinstance(body, str) or not body.strip() or not isinstance(title, str) or not title.strip() or len(body.encode("utf-8")) > 100_000:
                        continue
                    now = datetime.now(timezone.utc).isoformat()
                    body = redact(body)[0]
                    description = action.get("description") or body.splitlines()[0]
                    header = {**old_header, "name": redact(title)[0][:200],
                              "description": redact(str(description))[0][:300], "type": kind,
                              "created": old_header.get("created", now), "updated": now}
                    if kind in {"episodic", "fact"}:
                        header.setdefault("origin_project", self._project_key)
                    raw_event_date = action.get("event_date")
                    if isinstance(raw_event_date, str) and raw_event_date.strip():
                        header["event_date"] = redact(self._one_line(raw_event_date.strip()))[0][:64]
                    if "ttl_days" in action:
                        days = action["ttl_days"]
                        if type(days) is not int or not 1 <= days <= 36500:
                            continue
                        header["expires_at"] = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
                    elif "expires_at" in action:
                        expires = _expiry(action["expires_at"])
                        if not expires:
                            continue
                        header["expires_at"] = expires.isoformat()
                    provenance = action.get('provenance')
                    if isinstance(provenance, dict):
                        header['provenance'] = {**provenance, 'recorded_at': now}
                    else:
                        # The previous quote supports the previous body, not
                        # an arbitrary direct rewrite of the current note.
                        header['provenance'] = {'method': 'direct_write', 'recorded_at': now}
                    if old_header.get('provenance'):
                        history = old_header.get('provenance_history')
                        history = history if isinstance(history, list) else []
                        header['provenance_history'] = [*history,
                                                        old_header['provenance']][-5:]
                    metadata = yaml.safe_dump(redact_json_value(header), allow_unicode=True, sort_keys=False)
                    text = "---\n" + metadata + "---\n\n" + body.strip() + "\n"
                    if len(text.encode("utf-8")) > MAX_NOTE_BYTES:
                        continue
                    atomic_write(path, text, mode=0o600)
                    changed.add(scope)
                    saved.append(filename)
                except (ValueError, TypeError, AttributeError, OSError, RuntimeError, yaml.YAMLError):
                    # 静默跳过会让"记忆已保存"变成谎言：extractor 只看 saved，
                    # slug 非法/正文超限/磁盘错误与成功无法区分。留一行可诊断。
                    logging.getLogger(__name__).warning(
                        "记忆写入失败，已跳过 %s", filename, exc_info=True)
                    continue
            if saved:
                self.rebuild_index(scopes=changed)
        return saved

    def expired_notes(self) -> tuple[MemoryFile, ...]:
        with _LOCK:
            return tuple(self._scan(expired=True))

    def prune_expired(self, confirmed: tuple[MemoryFile, ...]) -> int:
        """Delete only unchanged notes from the confirmed preview, under the writer locks."""
        with self._write_guard():
            approved = {note.path: note for note in confirmed}
            removed = 0
            changed: set[str] = set()
            for note in self._scan(expired=True):
                if note != approved.get(note.path):
                    continue
                directory = self.user_dir if note.scope == "user" else self.project_dir
                try:
                    self._safe_path(directory, note.path.name).unlink()
                except (OSError, ValueError):
                    continue
                changed.add(note.scope)
                removed += 1
            if changed:
                self.rebuild_index(scopes=changed)
            return removed

    def clear(self, scope: str = "project") -> str:
        return self.clear_result(scope)[1]

    def clear_result(self, scope: str = "project") -> tuple[bool, str]:
        deleted = failed = 0
        if scope not in {"project", "user", "all"}:
            raise ValueError("scope must be project, user or all")
        with self._write_guard():
            targets = (
                [("project", self.project_dir), ("user", self.user_dir)]
                if scope == "all"
                else [("project", self.project_dir) if scope == "project" else ("user", self.user_dir)]
            )
            for target_scope, directory in targets:
                base = self._validated_dir(target_scope, directory)
                if base is None:
                    failed += 1
                    continue
                try:
                    # Invalidate even pending creates, including for a currently empty scope.
                    atomic_write(plain_child(base, Path(".generation")), uuid.uuid4().hex, mode=0o600)
                    files = list(directory.iterdir())
                except FileNotFoundError:
                    continue
                except OSError:
                    failed += 1
                    continue
                for path in files:
                    if path.suffix.lower() != ".md":
                        continue
                    try:
                        if not path.resolve().is_relative_to(base):
                            failed += 1
                            continue
                        path.unlink()
                        deleted += path.name.upper() != "MEMORY.MD"
                    except FileNotFoundError:
                        continue
                    except OSError:
                        failed += 1
            try:
                self.rebuild_index(scopes={key for key, _ in targets})
            except OSError:
                failed += 1
        if failed:
            return False, f"未能完全清空 {scope} 范围的长期记忆。已删除 {deleted} 条笔记，{failed} 项操作失败，请检查文件权限后重试。"
        return True, f"已清空 {scope} 范围的长期记忆。"

class Manager(MemoryManager):
    """Compatibility facade matching the provider-aware API."""
    def __init__(
        self,
        project_dir,
        user_dir=None,
        provider=None,
        model: str = "",
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ):
        project = Path(project_dir)
        # Accept either <work>/.codepulse/memory or a work root.
        work = project.parent.parent if project.name == "memory" and project.parent.name == ".codepulse" else project
        super().__init__(work, user_dir=user_dir, user_id=user_id, tenant_id=tenant_id)
        self.provider, self.model = provider, model
        self._extractor = None

    def set_provider(self, provider, model: str = "") -> None:
        self.provider, self.model = provider, model
        self._extractor = None

    async def update_async(self, recent_msgs) -> None:
        import json
        from .extractor import MemoryExtractor, is_memory_source
        if self.provider is None:
            return
        records = [
            {"role": getattr(m, "role", ""), "content": getattr(m, "content", "")}
            for m in recent_msgs
            if is_memory_source(m)
        ]
        if not records:
            return
        if self._extractor is None:
            self._extractor = MemoryExtractor(self.provider, self)
        await self._extractor.extract(json.dumps(records, ensure_ascii=False))
