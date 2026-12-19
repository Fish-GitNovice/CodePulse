"""Markdown notes with atomic writes and per-scope bounded indexes."""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml

from ..mutations import atomic_write, path_lock
from ..permission.rule import secret_file_name
from ..secret_guard import redact
from ..userdirs import path as user_path

MAX_ENTRYPOINT_LINES = 200
MAX_ENTRYPOINT_BYTES = 25_000
TYPE_ALIASES = {"user_preference": "user", "correction_feedback": "feedback", "project_knowledge": "project", "reference_material": "reference"}
MEMORY_TYPES = {"user", "feedback", "project", "reference"}
_LOCK = threading.RLock()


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
    header = yaml.safe_load(match.group(1))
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


class MemoryManager:
    def __init__(self, work_dir: str | Path, user_dir: str | Path | None = None) -> None:
        self.project_root = Path(work_dir).resolve()
        self.project_dir = self.project_root / ".codepulse" / "memory"
        self.user_dir = Path(user_dir or user_path("memory")).resolve()
        # 索引快照缓存：MEMORY.md 是 system prompt 的组成部分，桌面端每轮都会
        # 重建 system prompt。文本没变就复用上一份字符串，保证内容不变时
        # 逐字节一致——prompt cache 的前缀匹配才不会因为重新拼装而打断。
        self._reminder_cache_key: tuple | None = None
        self._reminder_cache_text: str = ""

    def _validated_dir(self, scope: str, directory: Path) -> Path | None:
        """Ensure memory directory cannot escape its owning root via symlinks."""
        try:
            resolved = directory.resolve()
        except OSError:
            return None
        if scope == "project" and not resolved.is_relative_to(self.project_root):
            return None
        if scope == "user" and not resolved.is_relative_to(self.user_dir):
            return None
        return resolved

    def _scan(self) -> list[MemoryFile]:
        memories = []
        for scope, directory in (("project", self.project_dir), ("user", self.user_dir)):
            base = self._validated_dir(scope, directory)
            if base is None or not base.is_dir():
                continue
            for path in directory.glob("*.md"):
                try:
                    resolved = path.resolve()
                except OSError:
                    continue
                if path.name == "MEMORY.md" or not resolved.is_relative_to(base) or secret_file_name(str(resolved)):
                    continue
                try:
                    header, body = parse_frontmatter(path.read_text(encoding="utf-8"))
                    kind = header.get("type", (header.get("metadata") or {}).get("type", ""))
                    kind = TYPE_ALIASES.get(str(kind), str(kind))
                    if kind not in MEMORY_TYPES:
                        continue
                    name = str(header.get("name") or header.get("title") or path.stem)
                    desc = str(header.get("description") or next((line for line in body.splitlines() if line.strip()), ""))
                    memories.append(MemoryFile(path, scope, name, desc, kind, body, header))
                except (OSError, UnicodeError, yaml.YAMLError, AttributeError):
                    continue
        return sorted(memories, key=lambda note: (note.name.casefold(), str(note.path)))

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

    def rebuild_index(self) -> None:
        with _LOCK:
            notes = self._scan()
            for scope, directory in (("project", self.project_dir), ("user", self.user_dir)):
                base = self._validated_dir(scope, directory)
                if base is None:
                    continue
                items = [note for note in notes if note.scope == scope]
                if not directory.exists() and not items:
                    continue
                lines = [f"- [{self._one_line(n.name)}]({n.path.name}) ({n.type}) — {self._one_line(n.description)}" for n in items]
                index_file = directory / "MEMORY.md"
                with path_lock(index_file):
                    if index_file.is_symlink() and not index_file.resolve().is_relative_to(base):
                        continue
                    atomic_write(index_file, bounded_index("\n".join(lines)))
            self._reminder_cache_key = None

    rebuildIndex = rebuild_index

    @staticmethod
    def _one_line(text: str) -> str:
        return " ".join(text.split()).replace("[", "(").replace("]", ")")

    def build_system_reminder(self) -> str:
        with _LOCK:
            # 按 mtime 判断 MEMORY.md 是否变化：没变就复用缓存文本。
            # 索引落在 system prompt 的稳定前缀里，只有内容真变了才值得
            # 换新文本（那会打断 prompt cache 前缀，代价是整段历史重付）。
            stats = []
            for scope, directory in (("project", self.project_dir), ("user", self.user_dir)):
                base = self._validated_dir(scope, directory)
                if base is None:
                    stats.append((scope, directory, None))
                    continue
                try:
                    mem_file = directory / "MEMORY.md"
                    resolved_file = mem_file.resolve()
                    if not resolved_file.is_relative_to(base) or secret_file_name(str(resolved_file)):
                        stats.append((scope, directory, None))
                        continue
                    st = resolved_file.stat()
                    stats.append((scope, directory, (st.st_mtime_ns, st.st_size, str(resolved_file))))
                except OSError:
                    stats.append((scope, directory, None))
            key = tuple(stats)
            if key == self._reminder_cache_key:
                return self._reminder_cache_text
            parts = []
            for scope, directory, meta in stats:
                if meta is None:
                    continue
                try:
                    text = Path(meta[2]).read_text(encoding="utf-8").strip()
                except (OSError, UnicodeError):
                    text = ""
                if not text:
                    continue
                text = redact(text)[0]
                parts.append(f"{scope} memory directory: {directory}\n{text}")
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
        path = directory / filename
        resolved = path.resolve()
        if not resolved.is_relative_to(base) or secret_file_name(str(resolved)):
            raise ValueError("记忆路径越界")
        return path

    def apply(self, actions: list[dict]) -> list[str]:
        saved = []
        with _LOCK:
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
                        scope = "user" if kind in {"user", "feedback"} else "project"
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
                    old_header = {}
                    if path.exists():
                        old_header, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
                    if operation == "delete":
                        if path.exists():
                            path.unlink()
                            saved.append(filename)
                        continue
                    if operation not in {"create", "update"} or (operation == "update" and not path.exists()):
                        continue
                    kind = kind or TYPE_ALIASES.get(old_header.get("type"), old_header.get("type"))
                    if kind not in MEMORY_TYPES or scope != ("user" if kind in {"user", "feedback"} else "project"):
                        continue
                    body = action.get("content") or action.get("body")
                    title = action.get("title") or action.get("name") or old_header.get("name")
                    if not isinstance(body, str) or not body.strip() or not isinstance(title, str) or not title.strip() or len(body.encode("utf-8")) > 100_000:
                        continue
                    now = datetime.now(timezone.utc).isoformat()
                    header = {**old_header, "name": title, "description": action.get("description") or body.splitlines()[0][:200], "type": kind,
                              "created": old_header.get("created", now), "updated": now}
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
                    atomic_write(path, "---\n" + yaml.safe_dump(header, allow_unicode=True, sort_keys=False) + "---\n\n" + body.strip() + "\n")
                    saved.append(filename)
                except (ValueError, TypeError, AttributeError, OSError, yaml.YAMLError):
                    # 静默跳过会让"记忆已保存"变成谎言：extractor 只看 saved，
                    # slug 非法/正文超限/磁盘错误与成功无法区分。留一行可诊断。
                    logging.getLogger(__name__).warning(
                        "记忆写入失败，已跳过 %s", filename, exc_info=True)
                    continue
            if saved:
                self.rebuild_index()
        return saved

    def clear(self, scope: str = "project") -> None:
        if scope not in {"project", "user", "all"}:
            raise ValueError("scope must be project, user or all")
        with _LOCK:
            targets = (
                [("project", self.project_dir), ("user", self.user_dir)]
                if scope == "all"
                else [("project", self.project_dir) if scope == "project" else ("user", self.user_dir)]
            )
            for target_scope, directory in targets:
                base = self._validated_dir(target_scope, directory)
                if base is None or not base.is_dir():
                    continue
                for path in directory.glob("*.md"):
                    try:
                        if path.resolve().is_relative_to(base):
                            path.unlink()
                    except OSError:
                        continue
            self.rebuild_index()

class Manager(MemoryManager):
    """Compatibility facade matching the provider-aware API."""
    def __init__(self, project_dir, user_dir=None, provider=None, model: str = ""):
        project = Path(project_dir)
        # Accept either <work>/.codepulse/memory or a work root.
        work = project.parent.parent if project.name == "memory" and project.parent.name == ".codepulse" else project
        super().__init__(work, user_dir=user_dir or user_path("memory"))
        self.provider, self.model = provider, model
        self._extractor = None

    def set_provider(self, provider, model: str = "") -> None:
        self.provider, self.model = provider, model
        self._extractor = None

    async def update_async(self, recent_msgs) -> None:
        import json
        from .extractor import MemoryExtractor
        if self.provider is None:
            return
        records = [
            {"role": getattr(m, "role", ""), "content": getattr(m, "content", "")}
            for m in recent_msgs
            if getattr(m, "role", "") in {"user", "assistant"} and isinstance(getattr(m, "content", ""), str) and getattr(m, "content", "")
        ]
        if not records:
            return
        if self._extractor is None:
            self._extractor = MemoryExtractor(self.provider, self)
        await self._extractor.extract(json.dumps(records, ensure_ascii=False))
