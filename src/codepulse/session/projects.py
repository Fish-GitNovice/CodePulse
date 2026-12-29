"""Project registry and view snapshots, independent of either UI toolkit."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from functools import lru_cache
import hashlib
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..config import Config, load, user_config_path
from ..conversation import Conversation
from ..model_scope import same_path
from ..mutations import file_lock, win_long_path


# 项目路径的解析结果缓存。侧栏每刷一次会为**每一行**问一次项目名与置顶键，
# 而 `Path.resolve()` 在 Windows 上是一次 `GetFinalPathNameByHandle` 系统调用
# （实测 0.1~0.3 ms）。一份 80 条会话的列表因此要对同一批项目路径解析 160 次：
# 在积累了很多工作区的档案上实测单次刷新 52 ms，其中 35 ms 全花在这条系统调用上；
# 而刷新在每轮回复结束时都会跑一次（`AssistantMessage` → `_refresh_sessions`）。
# 只有两三个工作区时这条成本是常数级，但那不该靠"用户没多开工作区"来保证。
# 项目身份在一次运行期里不会变（换符号链接目标属于重建注册表的事），按绝对
# 路径字符串缓存是安全的；相对路径不缓存（会跟着 cwd 变）。
_RESOLVED_LIMIT = 512
_resolved_lock = threading.Lock()
_resolved_cache: OrderedDict[str, Path] = OrderedDict()


def resolved_path(project: str | Path) -> Path:
    """Memoised ``Path(project).resolve()``; see the cache note above."""
    path = project if isinstance(project, Path) else Path(project)
    if not path.is_absolute():
        return path.resolve()
    key = str(path)
    with _resolved_lock:
        cached = _resolved_cache.get(key)
        if cached is not None:
            _resolved_cache.move_to_end(key)
            return cached
    resolved = path.resolve()
    with _resolved_lock:
        _resolved_cache[key] = resolved
        _resolved_cache.move_to_end(key)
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


def _read_path_entries(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, (list, tuple)):
        return [item for item in raw if isinstance(item, str) and item.strip()]
    return []


def _path_key(project: str | Path) -> str:
    return os.path.normpath(str(project).strip()).casefold()


def _is_definitely_missing_dir(path: Path) -> bool:
    """Return True only when ``path`` is confirmed gone or no longer a directory.

    Transient OS errors (permission denied, unreachable network share, device not
    ready) preserve the registered space instead of silently dropping it from config.
    """
    try:
        st = os.stat(win_long_path(path))
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return not stat.S_ISDIR(st.st_mode)


class ProjectRegistry:
    def __init__(self, settings: Any, initial: Path, *, general_project: Path | None = None) -> None:
        self.settings = settings
        self.general_project = general_project.resolve() if general_project is not None else None
        self.paths: list[Path] = []
        self.views: dict[Path, ProjectView] = {}
        self._disk_stamp: tuple[int, int] | None = None
        self._disk_paths: set[str] | None = None
        self._disk_removed: set[str] | None = None
        self._dirty_paths = False
        removed = _read_path_entries(settings.value("projects/removed", []))
        self.removed = set(removed)
        self._removal_changes: dict[str, tuple[str, bool]] = {}
        dropped_on_init = False
        for item in _read_path_entries(settings.value("projects/paths", [])):
            try:
                path = resolved_path(Path(item).expanduser())
            except (OSError, ValueError, RuntimeError):
                dropped_on_init = True
                continue
            if path.is_dir() and path != self.general_project and path not in self.paths and not self.is_removed(path):
                self.paths.append(path)
            elif not path.is_dir():
                dropped_on_init = True
        self._dirty_paths = dropped_on_init
        self._last_written_paths = [str(path) for path in self.paths]
        self._capture_disk_snapshot()
        if not self.is_removed(initial):
            self.add(initial)

    def _settings_ini_path(self) -> Path | None:
        cls = type(self.settings)
        ini_format = getattr(getattr(cls, "Format", None), "IniFormat", None)
        fmt = getattr(self.settings, "format", None)
        fname = getattr(self.settings, "fileName", None)
        if ini_format is None or not callable(fmt) or not callable(fname):
            return None
        try:
            if fmt() != ini_format:
                return None
            raw_name = fname()
        except (OSError, RuntimeError, ValueError):
            return None
        if not raw_name or not isinstance(raw_name, str):
            return None
        return Path(raw_name)

    def _read_disk_snapshot(self) -> tuple[tuple[int, int], set[str], list[str]] | None:
        ini_path = self._settings_ini_path()
        if ini_path is None:
            return None
        try:
            st = ini_path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return None
        if self._disk_stamp == stamp:
            return None
        cls = type(self.settings)
        try:
            reader = cls(str(ini_path), cls.Format.IniFormat)
            if callable(getattr(reader, "setFallbacksEnabled", None)):
                reader.setFallbacksEnabled(False)
            disk_paths = _read_path_entries(reader.value("projects/paths", []))
            disk_removed = _read_path_entries(reader.value("projects/removed", []))
        except (OSError, RuntimeError, ValueError):
            return None
        return stamp, {_path_key(item) for item in disk_paths}, disk_removed

    def _capture_disk_snapshot(self) -> None:
        self._disk_stamp = None
        snapshot = self._read_disk_snapshot()
        if snapshot is None:
            self._disk_paths = None
            self._disk_removed = None
            return
        stamp, disk_paths, disk_removed = snapshot
        self._disk_stamp = stamp
        self._disk_paths = disk_paths
        self._disk_removed = {_path_key(item) for item in disk_removed}

    def _sync_external_removals(self) -> tuple[set[str], set[str]]:
        """Detect entries deleted from ``projects/paths`` or added to ``projects/removed`` on disk.

        Returns ``(removed_from_disk_keys, newly_blacklisted_keys)``. Only diffs
        against the previous on-disk snapshot so unsynced in-memory ``add()`` calls
        in this window are never undone.
        """
        snapshot = self._read_disk_snapshot()
        if snapshot is None:
            return set(), set()
        stamp, new_paths, new_removed_raw = snapshot
        new_removed = {_path_key(item) for item in new_removed_raw}
        prev_paths = self._disk_paths
        prev_removed = self._disk_removed
        self._disk_stamp = stamp
        self._disk_paths = new_paths
        self._disk_removed = new_removed
        if prev_paths is None or prev_removed is None:
            return set(), set()
        removed_from_disk = prev_paths - new_paths
        newly_blacklisted = new_removed - prev_removed
        if newly_blacklisted:
            existing_keys = {_path_key(item) for item in self.removed}
            for item in new_removed_raw:
                key = _path_key(item)
                if key in newly_blacklisted and key not in existing_keys:
                    self.removed.add(item)
                    existing_keys.add(key)
        return removed_from_disk, newly_blacklisted

    def add(self, project: str | Path) -> None:
        project = resolved_path(project)
        if self.is_removed(project):
            self.removed = {item for item in self.removed if item.casefold() != str(project).casefold()}
            self._removal_changes[_path_key(project)] = (str(project), False)
        if project != self.general_project and project not in self.paths:
            self.paths.append(project)
            self._dirty_paths = True

    def is_removed(self, project: str | Path) -> bool:
        name = str(resolved_path(project)).casefold()
        return any(item.casefold() == name for item in self.removed)

    def prune_missing(
        self,
        *,
        keep: Iterable[str | Path] = (),
        sync_external: bool = True,
    ) -> list[Path]:
        """Remove vanished directories and externally removed spaces from ``self.paths`` in place.

        Confirmed missing directories are dropped from ``self.paths`` without adding
        them to ``self.removed`` so recreating or restoring the folder works cleanly.
        Paths in ``keep`` (e.g., spaces with active runs) are never pruned.
        """
        protected = {_path_key(item) for item in keep if item}
        removed_from_disk: set[str] = set()
        newly_blacklisted: set[str] = set()
        if sync_external:
            removed_from_disk, newly_blacklisted = self._sync_external_removals()
        kept: list[Path] = []
        pruned: list[Path] = []
        locally_missing = False
        for path in self.paths:
            key = _path_key(path)
            if key in protected:
                kept.append(path)
                continue
            if key in removed_from_disk or key in newly_blacklisted:
                pruned.append(path)
                continue
            if _is_definitely_missing_dir(path):
                pruned.append(path)
                locally_missing = True
                continue
            kept.append(path)
        if not pruned:
            return []
        self.paths[:] = kept
        for path in pruned:
            self.views.pop(path, None)
        if locally_missing:
            self._dirty_paths = True
        else:
            # Pure external removal: match the updated baseline without marking
            # local state dirty so refresh_projects() will not overwrite another
            # window's concurrent additions to ``projects/paths``.
            deleted = {_path_key(path) for path in pruned}
            self._last_written_paths = [p for p in self._last_written_paths if _path_key(p) not in deleted]
        return pruned

    def remove(self, project: str | Path) -> None:
        project = resolved_path(project)
        self.paths[:] = [path for path in self.paths if path != project]
        self.removed.add(str(project))
        self._removal_changes[_path_key(project)] = (str(project), True)
        # 内存里的那份视图和"上次停留"指针都指向已经不存在的档案（移除项目会连
        # 聊天记录一起删）：留着它们，重新添加同一个文件夹时窗口会先去恢复一场
        # 已经不存在的对话，侧栏也可能按旧指针排序。项目名称（metadata/name）保留，
        # 那是用户起的名字，不是聊天记录。
        self.views.pop(project, None)
        key = self.session_key(project)
        self.settings.remove(key)
        self.settings.remove("activity/" + key)
        self.settings.remove("recent/" + key)
        self._dirty_paths = True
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
        if not self._dirty_paths and not self._removal_changes and paths == self._last_written_paths:
            return False
        ini = self._settings_ini_path()
        if ini is None:
            return self._persist_merged(sync)
        # Sync while the inter-process lock is held, including for normally deferred
        # writes. Otherwise the next window can still read the pre-merge list.
        with file_lock(ini):
            self.settings.sync()
            return self._persist_merged(True)

    def _persist_merged(self, sync: bool) -> bool:
        current = _read_path_entries(self.settings.value("projects/paths", []))
        disk = {_path_key(item): item for item in current}
        removed = {_path_key(item): item for item in _read_path_entries(self.settings.value("projects/removed", []))}
        for key, (name, deleting) in self._removal_changes.items():
            if deleting:
                removed[key] = name
            else:
                removed.pop(key, None)
        changed = bool(self._removal_changes)
        self.removed = set(removed.values())
        baseline = {_path_key(item) for item in self._last_written_paths}
        local = {_path_key(p): p for p in self.paths}
        # Preserve the on-disk order when this window has only appended/removed items.
        existing = [k for k in local if k in baseline and k in disk]
        original = [k for k in map(_path_key, self._last_written_paths) if k in local and k in disk]
        merged = {k: path for k, path in local.items() if k not in removed
                  and (k not in baseline or k in disk or k in self._removal_changes)}
        for key, name in disk.items():
            if key in baseline or key in merged or key in removed:
                continue
            path = Path(name)
            if path != self.general_project and not _is_definitely_missing_dir(path):
                merged[key] = path
        if existing == original:
            merged = {key: merged[key] for key in dict.fromkeys((*disk, *merged)) if key in merged}
        self.paths[:] = merged.values()
        paths = [str(p) for p in self.paths]
        if changed:
            self.settings.setValue("projects/removed", sorted(self.removed))
        if current != paths:
            self.settings.setValue("projects/paths", paths)
            changed = True
        if sync:
            self.settings.sync()
            self._capture_disk_snapshot()
        self._removal_changes.clear()
        self._dirty_paths = False
        self._last_written_paths = paths
        return changed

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
