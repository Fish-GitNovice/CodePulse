"""User-level plugin store (`~/.codepulse/plugins/`) with atomic state persistence."""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
import threading
from typing import Any

from filelock import FileLock

from codepulse import userdirs
from codepulse.plugins.manifest import (
    PluginInspection,
    PluginManifest,
    PluginManifestError,
    ThemeSpec,
    inspect_plugin_dir,
    parse_theme_file,
    resolve_component_paths,
)

log = logging.getLogger(__name__)


def default_plugins_dir() -> Path:
    """Root directory for user-installed manifest plugins (`~/.codepulse/plugins`)."""
    return userdirs.path("plugins")


@dataclass(frozen=True)
class InstalledPlugin:
    """One manifest plugin installed on disk inside the PluginStore."""

    manifest: PluginManifest
    root: Path
    enabled: bool
    inspection: PluginInspection
    source: str = ""
    installed_at: str = ""

    @property
    def id(self) -> str:
        return self.manifest.id

    @property
    def key(self) -> str:
        return self.manifest.id

    def component_paths(self) -> dict[str, Path | None]:
        return resolve_component_paths(self.root, self.manifest)

    def load_theme(self) -> ThemeSpec | None:
        paths = self.component_paths()
        if paths["theme"] is None:
            return None
        rel = self.manifest.theme or "theme.json"
        try:
            return parse_theme_file(self.root, rel)
        except PluginManifestError:
            log.warning("加载插件 %s 的 theme.json 失败", self.id, exc_info=True)
            return None


class PluginStore:
    """Manages installed plugins, enable/disable state, and custom marketplace registries."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root).expanduser() if root is not None else default_plugins_dir()
        self.installed_dir = self.root / "installed"
        self.state_file = self.root / "state.json"
        self._lock = threading.RLock()

    def _file_lock(self) -> FileLock:
        self.root.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.root / ".state.lock"), thread_local=False)

    def _read_state(self) -> dict[str, Any]:
        if not self.state_file.is_file():
            return {"enabled": {}, "sources": {}, "registries": []}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {"enabled": {}, "sources": {}, "registries": []}
        if not isinstance(data, dict):
            return {"enabled": {}, "sources": {}, "registries": []}
        return {
            "enabled": dict(data.get("enabled") or {}) if isinstance(data.get("enabled"), dict) else {},
            "sources": dict(data.get("sources") or {}) if isinstance(data.get("sources"), dict) else {},
            "registries": list(data.get("registries") or []) if isinstance(data.get("registries"), list) else [],
        }

    def _write_state(self, state: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state, ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, self.state_file)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def list_installed(self) -> list[InstalledPlugin]:
        if not self.installed_dir.is_dir():
            return []
        state = self._read_state()
        enabled_map = state["enabled"]
        sources_map = state["sources"]
        plugins: list[InstalledPlugin] = []
        for entry in sorted(self.installed_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            try:
                inspection = inspect_plugin_dir(entry)
            except (PluginManifestError, OSError) as exc:
                log.warning("跳过无效插件目录 %s：%s", entry, exc)
                continue
            pid = inspection.manifest.id
            enabled = bool(enabled_map.get(pid, False))
            meta = sources_map.get(pid) if isinstance(sources_map.get(pid), dict) else {}
            plugins.append(
                InstalledPlugin(
                    manifest=inspection.manifest,
                    root=entry,
                    enabled=enabled,
                    inspection=inspection,
                    source=str(meta.get("source") or ""),
                    installed_at=str(meta.get("installed_at") or ""),
                )
            )
        return plugins

    def get(self, plugin_id: str) -> InstalledPlugin | None:
        for plugin in self.list_installed():
            if plugin.id == plugin_id:
                return plugin
        return None

    def is_enabled(self, plugin_id: str) -> bool:
        plugin = self.get(plugin_id)
        return bool(plugin.enabled) if plugin is not None else False

    def set_enabled(self, plugin_id: str, enabled: bool) -> bool:
        with self._lock, self._file_lock():
            plugin = self.get(plugin_id)
            if plugin is None:
                return False
            state = self._read_state()
            state["enabled"][plugin_id] = bool(enabled)
            self._write_state(state)
            return True

    def record_install(self, plugin_id: str, *, enabled: bool = True, source: str = "", installed_at: str = "") -> None:
        with self._lock, self._file_lock():
            state = self._read_state()
            state["enabled"][plugin_id] = bool(enabled)
            state["sources"][plugin_id] = {"source": source, "installed_at": installed_at}
            self._write_state(state)

    def uninstall(self, plugin_id: str) -> bool:
        with self._lock, self._file_lock():
            plugin = self.get(plugin_id)
            if plugin is None:
                return False
            target = plugin.root.resolve()
            base = self.installed_dir.resolve()
            if base not in target.parents:
                raise ValueError(f"拒绝删除插件目录外的路径：{target}")
            shutil.rmtree(target)
            state = self._read_state()
            state["enabled"].pop(plugin_id, None)
            state["sources"].pop(plugin_id, None)
            self._write_state(state)
            return True

    # ---- Custom marketplace registry URLs -------------------------------

    def list_registries(self) -> tuple[str, ...]:
        with self._lock:
            state = self._read_state()
            return tuple(str(u).strip() for u in state["registries"] if isinstance(u, str) and u.strip())

    def add_registry(self, url: str) -> bool:
        cleaned = url.strip()
        if not cleaned:
            return False
        with self._lock, self._file_lock():
            state = self._read_state()
            existing = [str(u).strip() for u in state["registries"] if isinstance(u, str) and u.strip()]
            if cleaned in existing:
                return False
            existing.append(cleaned)
            state["registries"] = existing
            self._write_state(state)
            return True

    def remove_registry(self, url: str) -> bool:
        cleaned = url.strip()
        with self._lock, self._file_lock():
            state = self._read_state()
            existing = [str(u).strip() for u in state["registries"] if isinstance(u, str) and u.strip()]
            if cleaned not in existing:
                return False
            state["registries"] = [u for u in existing if u != cleaned]
            self._write_state(state)
            return True

    # ---- Enabled component collectors (used by Agent subsystems) --------

    def enabled_plugins(self) -> list[InstalledPlugin]:
        return [plugin for plugin in self.list_installed() if plugin.enabled]

    def enabled_skill_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        for plugin in self.enabled_plugins():
            skills_dir = plugin.component_paths()["skills"]
            if skills_dir is not None:
                dirs.append(skills_dir)
        return dirs

    def enabled_agent_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        for plugin in self.enabled_plugins():
            agents_dir = plugin.component_paths()["agents"]
            if agents_dir is not None:
                dirs.append(agents_dir)
        return dirs

    def enabled_hook_files(self) -> list[Path]:
        files: list[Path] = []
        for plugin in self.enabled_plugins():
            hooks_file = plugin.component_paths()["hooks"]
            if hooks_file is not None:
                files.append(hooks_file)
        return files

    def enabled_mcp_layers(self) -> list[tuple[str, dict[str, dict[str, Any]]]]:
        layers: list[tuple[str, dict[str, dict[str, Any]]]] = []
        for plugin in self.enabled_plugins():
            if plugin.manifest.mcp_servers:
                layers.append((plugin.id, dict(plugin.manifest.mcp_servers)))
        return layers

    def enabled_themes(self) -> list[tuple[InstalledPlugin, ThemeSpec]]:
        themes: list[tuple[InstalledPlugin, ThemeSpec]] = []
        for plugin in self.enabled_plugins():
            spec = plugin.load_theme()
            if spec is not None:
                themes.append((plugin, spec))
        return themes
