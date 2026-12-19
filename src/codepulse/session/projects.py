"""Project registry and view snapshots, independent of either UI toolkit."""
from __future__ import annotations

from collections import OrderedDict
from functools import lru_cache
import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..config import Config, load, user_config_path
from ..conversation import Conversation
from ..model_scope import catalogue_path, same_path


# 项目路径的解析结果缓存。侧栏每刷一次会为**每一行**问一次项目名与置顶键，
# 而 `Path.resolve()` 在 Windows 上是一次 `GetFinalPathNameByHandle` 系统调用
# （实测 0.1~0.3 ms）。一份 80 条会话的列表因此要对同一批项目路径解析 160 次：
# 在积累了很多工作区的档案上实测单次刷新 52 ms，其中 35 ms 全花在这条系统调用上；
# 而刷新在每轮回复结束时都会跑一次（`AssistantMessage` → `_refresh_sessions`）。
# 只有两三个工作区时这条成本是常数级，但那不该靠"用户没多开工作区"来保证。
# 项目身份在一次运行期里不会变（换符号链接目标属于重建注册表的事），按绝对
# 路径字符串缓存是安全的；相对路径不缓存（会跟着 cwd 变）。
_RESOLVED_LIMIT = 512
_resolved_cache: OrderedDict[str, Path] = OrderedDict()


def resolved_path(project: str | Path) -> Path:
    """Memoised ``Path(project).resolve()``; see the cache note above."""
    path = project if isinstance(project, Path) else Path(project)
    if not path.is_absolute():
        return path.resolve()
    key = str(path)
    cached = _resolved_cache.get(key)
    if cached is not None:
        _resolved_cache.move_to_end(key)
        return cached
    resolved = path.resolve()
    _resolved_cache[key] = resolved
    while len(_resolved_cache) > _RESOLVED_LIMIT:
        _resolved_cache.popitem(last=False)
    return resolved


@dataclass
class ProjectView:
    conversation: Conversation
    session_id: str | None
    title: str
    draft: str = ""
    files: dict[str, Any] = field(default_factory=dict)
    images: dict[str, Any] = field(default_factory=dict)
    usage: tuple[int, int, int, int] = (0, 0, 0, 0)
    last_input: int | None = None
    telemetry: Any = None


class ProjectRegistry:
    def __init__(self, settings: Any, initial: Path, *, general_project: Path | None = None) -> None:
        self.settings = settings
        self.general_project = general_project.resolve() if general_project is not None else None
        self.paths: list[Path] = []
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
                path = resolved_path(Path(item).expanduser())
            except (OSError, ValueError, RuntimeError):
                continue
            if path.is_dir() and path != self.general_project and path not in self.paths and not self.is_removed(path):
                self.paths.append(path)
        if not self.is_removed(initial):
            self.add(initial)

    def add(self, project: str | Path) -> None:
        project = resolved_path(project)
        if self.is_removed(project):
            self.removed = {item for item in self.removed if item.casefold() != str(project).casefold()}
            self.settings.setValue("projects/removed", sorted(self.removed))
        if project != self.general_project and project not in self.paths:
            self.paths.append(project)

    def is_removed(self, project: str | Path) -> bool:
        name = str(resolved_path(project)).casefold()
        return any(item.casefold() == name for item in self.removed)

    def remove(self, project: str | Path) -> None:
        project = resolved_path(project)
        self.paths[:] = [path for path in self.paths if path != project]
        self.removed.add(str(project))
        self.settings.setValue("projects/removed", sorted(self.removed))
        # 内存里的那份视图和"上次停留"指针都指向已经不存在的档案（移除项目会连
        # 聊天记录一起删）：留着它们，重新添加同一个文件夹时窗口会先去恢复一场
        # 已经不存在的对话，侧栏也可能按旧指针排序。项目名称（metadata/name）保留，
        # 那是用户起的名字，不是聊天记录。
        self.views.pop(project, None)
        key = self.session_key(project)
        self.settings.remove(key)
        self.settings.remove("activity/" + key)
        self.settings.remove("recent/" + key)
        self.persist()

    @staticmethod
    def metadata_key(project: str | Path) -> str:
        return "projects/metadata/" + ProjectRegistry.session_key(resolved_path(project)).rsplit("/", 1)[1]

    def display_name(self, project: str | Path) -> str:
        project = resolved_path(project)
        if project == self.general_project:
            return "默认工作区"
        return str(self.settings.value(self.metadata_key(project) + "/name", "")) or project.name or str(project)

    def rename(self, project: str | Path, name: str) -> None:
        name = " ".join(name.split())[:80]
        if not name:
            raise ValueError("项目名称不能为空")
        self.settings.setValue(self.metadata_key(project) + "/name", name)
        self.settings.sync()

    def ordered_projects(self) -> list[Path]:
        """侧栏里的先后＝加入的先后。

        这里以前按「置顶 → 分区顺序 → 加入顺序」排，但那两档状态只有工作区右键
        菜单能改；菜单收成「打开文件夹 / 重命名 / 移除项目」后没有入口，排序也就
        只剩加入顺序这一件事。
        """
        return list(self.paths)

    @property
    def session_paths(self) -> list[Path]:
        """普通聊天也参与最近列表，但不作为用户项目显示。"""
        paths = list(self.paths)
        if self.general_project is not None and self.general_project.is_dir():
            paths.append(self.general_project)
        return paths

    def persist(self, *, sync: bool = True) -> bool:
        paths = [str(path) for path in self.paths]
        if self.settings.value("projects/paths", []) == paths:
            return False
        self.settings.setValue("projects/paths", paths)
        if sync:
            self.settings.sync()
        return True

    @staticmethod
    @lru_cache(maxsize=256)
    def _session_key_for_casefold(casefolded: str) -> str:
        identity = hashlib.sha256(casefolded.encode("utf-8")).hexdigest()
        return f"projects/session/{identity}"

    @staticmethod
    def session_key(project: str | Path) -> str:
        return ProjectRegistry._session_key_for_casefold(str(project).casefold())

    def remember(self, project: Path, view: ProjectView, *, sync: bool = True) -> None:
        self.views[project] = view
        key = self.session_key(project)
        if view.session_id:
            self.settings.setValue(key, view.session_id)
        else:
            self.settings.remove(key)
        if sync:
            self.settings.sync()

    def touch_activity(self, project: str | Path, session_id: str) -> None:
        """记下这条会话**最近一轮对话结束**的时刻——「最近」列表按它排序。

        只在轮次终结（完成/失败/停止）时调用：点开会话不改变列表顺序，
        谁先跑完谁到最前。键名用 `activity/` 命名空间，旧版按点击写的
        `recent/` 值不再参与排序。
        """
        key = "activity/"+self.session_key(project)+"/"+session_id
        self.settings.setValue(key, time.time())

    def last_activity(self, project: str | Path, session_id: str) -> float:
        key = "activity/"+self.session_key(project)+"/"+session_id
        try:
            return float(self.settings.value(key, 0))
        except (TypeError, ValueError, OverflowError):
            return 0.

    def forget_session(self, project: str | Path, session_id: str) -> None:
        """会话被删除后清掉它的索引项：最近活动时间（含旧版访问时间），以及指向它的「上次停留」。"""
        resolved = resolved_path(project)
        view = self.views.get(resolved)
        if view is not None and view.session_id == session_id:
            self.views.pop(resolved, None)
        key = self.session_key(project)
        self.settings.remove("activity/" + key + "/" + session_id)
        self.settings.remove("recent/" + key + "/" + session_id)
        if self.settings.value(key, "") == session_id:
            self.settings.remove(key)
            self.settings.sync()

    @staticmethod
    def prepare(
        project: str | Path,
        current_config: Config,
        user_config: str | Path | None = None,
        *,
        loader: Callable[[Path], Config] = load,
        scope: str | None = None,
    ) -> tuple[Path, Config, str]:
        """Validate everything before the UI changes the active project.

        ``scope`` 是模型清单范围（见 :mod:`codepulse.model_scope`）：``global``
        档下所有工作区共用用户级配置，项目自己的 ``.codepulse/config.yaml``
        不再参与解析，这里也就不能顺手把它加载进来。
        """
        from codepulse.config import load_merged, merge_configs

        project = resolved_path(project)
        if not project.is_dir():
            raise FileNotFoundError(f"项目目录不可用：{project}")
        user_file = user_config_path(user_config)
        project_file = project / ".codepulse" / "config.yaml"
        include_project = (
            scope != "global"
            and project_file.is_file()
            and not same_path(project_file, user_file)
        )
        has_user = user_file.is_file()
        if not has_user and not include_project:
            return project, current_config, "current"
        if loader is load:
            cfg = load_merged(
                project,
                user_config=user_config,
                include_project=include_project,
                include_magpie=True,
            )
            origin = "project" if include_project and not has_user else "global"
            return project, cfg, origin
        user_cfg = loader(user_file) if has_user else None
        proj_cfg = loader(project_file) if include_project else None
        merged = merge_configs(user_cfg, proj_cfg, include_magpie=False)
        origin = "project" if include_project and not has_user else "global"
        return project, merged, origin
