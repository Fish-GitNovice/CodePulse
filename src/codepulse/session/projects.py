"""Project registry and view snapshots, independent of either UI toolkit."""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..config import load, user_config_path
from ..conversation import Conversation
from ..model_scope import catalogue_path, same_path


@dataclass
class ProjectView:
    conversation: Conversation
    session_id: str | None
    title: str
    draft: str = ""
    files: dict = field(default_factory=dict)
    images: dict = field(default_factory=dict)
    usage: tuple[int, int, int, int] = (0, 0, 0, 0)


class ProjectRegistry:
    def __init__(self, settings, initial: Path, *, general_project: Path | None = None):
        self.settings = settings
        self.general_project = general_project.resolve() if general_project is not None else None
        self.paths = []
        self.views: dict[Path, ProjectView] = {}
        removed = settings.value("projects/removed", [])
        removed = removed if isinstance(removed, (list, tuple)) else [removed] if removed else []
        self.removed = {item for item in removed if isinstance(item, str) and item.strip()}
        saved = settings.value("projects/paths", [])
        if isinstance(saved, str):
            saved = [saved]
        for item in saved if isinstance(saved, (list, tuple)) else []:
            if not isinstance(item, str) or not item.strip():
                continue
            try:
                path = Path(item).expanduser().resolve()
            except (OSError, ValueError, RuntimeError):
                continue
            if path.is_dir() and path != self.general_project and path not in self.paths and not self.is_removed(path):
                self.paths.append(path)
        if not self.is_removed(initial):
            self.add(initial)

    def add(self, project):
        project = Path(project).resolve()
        if self.is_removed(project):
            self.removed = {item for item in self.removed if item.casefold() != str(project).casefold()}
            self.settings.setValue("projects/removed", sorted(self.removed))
        if project != self.general_project and project not in self.paths:
            self.paths.append(project)

    def is_removed(self, project):
        name = str(Path(project).resolve()).casefold()
        return any(item.casefold() == name for item in self.removed)

    def remove(self, project):
        project = Path(project).resolve()
        self.paths[:] = [path for path in self.paths if path != project]
        self.removed.add(str(project))
        self.settings.setValue("projects/removed", sorted(self.removed))
        self.persist()

    @staticmethod
    def metadata_key(project):
        return "projects/metadata/" + ProjectRegistry.session_key(Path(project).resolve()).rsplit("/", 1)[1]

    def display_name(self, project):
        project = Path(project).resolve()
        if project == self.general_project:
            return "默认工作区"
        return str(self.settings.value(self.metadata_key(project) + "/name", "")) or project.name or str(project)

    def rename(self, project, name):
        name = " ".join(name.split())[:80]
        if not name:
            raise ValueError("项目名称不能为空")
        self.settings.setValue(self.metadata_key(project) + "/name", name)
        self.settings.sync()

    def is_pinned(self, project):
        return self.settings.value(self.metadata_key(project) + "/pinned", False, type=bool)

    def toggle_pin(self, project):
        self.settings.setValue(self.metadata_key(project) + "/pinned", not self.is_pinned(project))
        self.settings.sync()

    def section(self, project):
        return str(self.settings.value(self.metadata_key(project) + "/section", ""))

    def sections(self):
        values = self.settings.value("projects/sections", [])
        return list(values) if isinstance(values, (list, tuple)) else [values] if values else []

    def set_section(self, project, name):
        name = " ".join(name.split())[:40]
        sections = self.sections()
        if name and name not in sections:
            sections.append(name)
            self.settings.setValue("projects/sections", sections)
        self.settings.setValue(self.metadata_key(project) + "/section", name)
        self.settings.sync()

    def ordered_projects(self):
        sections = ["", *self.sections()]
        return sorted(self.paths, key=lambda path: (
            not self.is_pinned(path), sections.index(self.section(path)) if self.section(path) in sections else len(sections),
            self.paths.index(path)))

    def archived_sessions(self, project):
        values = self.settings.value(self.metadata_key(project) + "/archived", [])
        return set(values if isinstance(values, (list, tuple)) else [values] if values else [])

    def is_archived(self, project, session_id):
        return session_id in self.archived_sessions(project)

    def archive_sessions(self, project, session_ids):
        values = self.archived_sessions(project) | set(session_ids)
        self.settings.setValue(self.metadata_key(project) + "/archived", sorted(values))
        self.settings.sync()

    def restore_archived_sessions(self, project):
        self.settings.remove(self.metadata_key(project) + "/archived")
        self.settings.sync()

    @property
    def session_paths(self):
        """普通聊天也参与最近列表，但不作为用户项目显示。"""
        paths = list(self.paths)
        if self.general_project is not None and self.general_project.is_dir():
            paths.append(self.general_project)
        return paths

    def persist(self):
        paths = [str(path) for path in self.paths]
        if self.settings.value("projects/paths", []) == paths:
            return
        self.settings.setValue("projects/paths", paths)
        self.settings.sync()

    @staticmethod
    def session_key(project):
        identity = hashlib.sha256(str(project).casefold().encode("utf-8")).hexdigest()
        return f"projects/session/{identity}"

    def remember(self, project, view: ProjectView):
        self.views[project] = view
        key = self.session_key(project)
        if view.session_id:
            self.settings.setValue(key, view.session_id)
        else:
            self.settings.remove(key)
        self.settings.sync()

    def visit_session(self, project, session_id):
        key = "recent/"+self.session_key(project)+"/"+session_id
        self.settings.setValue(key, time.time())

    def last_visited(self, project, session_id):
        key = "recent/"+self.session_key(project)+"/"+session_id
        try:
            return float(self.settings.value(key, 0))
        except (TypeError, ValueError, OverflowError):
            return 0.

    @staticmethod
    def prepare(project, current_config, user_config=None, *, loader=load, scope=None):
        """Validate everything before the UI changes the active project.

        ``scope`` 是模型清单范围（见 :mod:`codepulse.model_scope`）：``global``
        档下所有工作区共用用户级配置，项目自己的 ``.codepulse/config.yaml``
        不再参与解析，这里也就不能顺手把它加载进来。
        """
        project = Path(project).resolve()
        if not project.is_dir():
            raise FileNotFoundError(f"项目目录不可用：{project}")
        source = catalogue_path(project, scope, user_config=user_config)
        if source is None:
            return project, current_config, "current"
        origin = "global" if same_path(source, user_config_path(user_config)) else "project"
        return project, loader(source), origin
