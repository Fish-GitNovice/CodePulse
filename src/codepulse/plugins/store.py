"""User-level plugin store (`~/.codepulse/plugins/`) with atomic state persistence."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import shutil
import threading
from typing import Any
from uuid import UUID, uuid4

from filelock import FileLock

from codepulse import trust_store, userdirs
from codepulse.mutations import atomic_write, atomic_write_bytes, file_lock
from codepulse.safe_paths import is_link
from .integrity import fingerprint, require_https
from ..plugin_approval import PluginApproval
from codepulse.plugins.manifest import (
    PLUGIN_ID_PATTERN,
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
    fingerprint: str = ""
    trusted: bool = False

    @property
    def id(self) -> str:
        return self.manifest.id

    @property
    def key(self) -> str:
        return self.manifest.id

    @property
    def approval(self) -> PluginApproval:
        return PluginApproval(str(self.root.parent.parent.absolute()), self.id, self.fingerprint)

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
        self.trust_file = self.root.parent / "plugin-trust.yaml"
        self._lock = threading.RLock()
        self._journal = self.root / ".pending-change.json"
        if self._journal.exists():
            with self._file_lock():
                pass  # Recover before the first read after an interrupted operation.

    @contextmanager
    def _file_lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.root / ".state.lock"), thread_local=False):
            if self._journal.exists():
                with file_lock(self.trust_file):
                    self._rollback()
            yield

    def _rollback(self):
        """Restore just this plugin. A second interruption can repeat these steps."""
        change = json.loads(self._journal.read_text(encoding="utf-8"))
        pid = change["id"]
        if not PLUGIN_ID_PATTERN.fullmatch(pid):
            raise ValueError("插件恢复记录无效")
        target = self.installed_dir / pid
        old = self.installed_dir / (".previous-" + UUID(change["transaction"]).hex)
        if any(is_link(p) for p in (self.root, self.installed_dir, target, old, self._journal)):
            raise ValueError("拒绝从链接目录恢复插件")
        if old.exists() or not change["existed"]:
            if target.exists():
                shutil.rmtree(target)
            if old.exists():
                old.replace(target)
        previous = change["state"]
        if previous is None:
            self.state_file.unlink(missing_ok=True)
        elif not self.state_file.exists() or self.state_file.read_text(encoding="utf-8") != previous:
            atomic_write(self.state_file, previous, mode=0o600)
        scope = str(self.installed_dir.resolve())
        approval = change["approval"]
        if approval:
            if not trust_store.is_trusted(trust_store.load(self.trust_file), scope, pid, approval):
                trust_store.remember(self.trust_file, scope, pid, approval)
        else:
            trust_store.revoke(self.trust_file, scope, pid)
        self._journal.unlink()

    @contextmanager
    def _change_directory(self, plugin_id: str):
        """Caller holds the store lock. Removing the journal commits the whole change."""
        target = self.installed_dir / plugin_id
        transaction = uuid4().hex
        old = self.installed_dir / (".previous-" + transaction)
        if not PLUGIN_ID_PATTERN.fullmatch(plugin_id) or any(
            is_link(p) for p in (self.root, self.installed_dir, target, old, self._journal)
        ):
            raise ValueError("无效的插件事务路径")
        with file_lock(self.trust_file):
            trust = trust_store.load(self.trust_file, strict=True)
            scope = trust_store.normalize_root(self.installed_dir)
            approval = next((v.get(plugin_id) for k, v in trust.items()
                             if trust_store.normalize_root(k) == scope and plugin_id in v), None)
            change = {"id": plugin_id, "transaction": transaction,
                      "existed": target.exists(), "approval": approval,
                      "state": self.state_file.read_text(encoding="utf-8") if self.state_file.exists() else None}
            atomic_write(self._journal, json.dumps(change, ensure_ascii=False), mode=0o600)
            try:
                if target.exists():
                    target.replace(old)
                yield target
                self._journal.unlink()
            except BaseException:
                self._rollback()
                raise
            if old.exists():
                try:
                    shutil.rmtree(old)
                except OSError:
                    log.warning("插件已提交，未能清理旧目录 %s", old, exc_info=True)

    def _read_state(self, *, strict: bool = False) -> dict[str, Any]:
        empty = {"enabled": {}, "sources": {}, "registries": []}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or any(not isinstance(data.get(k, v), type(v)) for k, v in empty.items()):
                raise ValueError("invalid plugin state")
            return {**empty, **data}
        except FileNotFoundError:
            return empty
        except (OSError, ValueError) as exc:
            if strict:
                raise ValueError("插件状态文件损坏或不可读，原文件已保留") from exc
            return empty

    def _write_state(self, state: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_write(self.state_file, json.dumps(state, ensure_ascii=False, indent=2), mode=0o600)

    def list_installed(self) -> list[InstalledPlugin]:
        if is_link(self.root) or is_link(self.installed_dir) or not self.installed_dir.is_dir():
            return []
        state = self._read_state()
        trust = trust_store.load(self.trust_file)
        enabled_map = state["enabled"]
        sources_map = state["sources"]
        plugins: list[InstalledPlugin] = []
        for entry in sorted(self.installed_dir.iterdir()):
            if entry.name.startswith(".") or is_link(entry) or not entry.is_dir():
                continue
            try:
                digest = fingerprint(entry)
                inspection = inspect_plugin_dir(entry)
                if inspection.manifest.id != entry.name:
                    raise PluginManifestError("插件 ID 与安装目录不一致")
                if enabled_map.get(entry.name) is True and fingerprint(entry) != digest:
                    raise PluginManifestError("读取期间插件内容发生变化")
            except (PluginManifestError, OSError) as exc:
                log.warning("跳过无效插件目录 %s：%s", entry, exc)
                continue
            pid = inspection.manifest.id
            trusted = trust_store.is_trusted(trust, str(self.installed_dir.resolve()), pid, digest)
            enabled = enabled_map.get(pid) is True and trusted
            meta = sources_map.get(pid) if isinstance(sources_map.get(pid), dict) else {}
            plugins.append(
                InstalledPlugin(
                    manifest=inspection.manifest,
                    root=entry,
                    enabled=enabled,
                    inspection=inspection, fingerprint=digest, trusted=trusted,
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

    def _persist_approval(self, state: dict[str, Any], plugin_id: str, digest: str) -> None:
        if not state["enabled"].get(plugin_id):
            self._write_state(state)
            return
        # Installation and approval are one operation for other cooperating writers.
        with file_lock(self.trust_file):
            previous = self.trust_file.read_bytes() if self.trust_file.exists() else None
            trust_store.remember(self.trust_file, str(self.installed_dir.resolve()), plugin_id, digest)
            try:
                self._write_state(state)
            except Exception:
                if previous is None:
                    self.trust_file.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(self.trust_file, previous, mode=0o600)
                raise

    def set_enabled(self, plugin_id: str, enabled: bool, *, expected: str | None = None) -> bool:
        with self._lock, self._file_lock():
            plugin = self.get(plugin_id)
            if plugin is None or (enabled and expected is not None and expected != plugin.fingerprint):
                return False
            state = self._read_state(strict=True)
            state["enabled"][plugin_id] = bool(enabled)
            self._persist_approval(state, plugin_id, plugin.fingerprint)
            return True

    def _record_install_locked(self, plugin_id: str, *, enabled: bool, source: str, installed_at: str,
                               digest: str, archive_sha256: str = "") -> None:
        state = self._read_state(strict=True)
        state["enabled"][plugin_id] = enabled
        state["sources"][plugin_id] = {"source": source, "installed_at": installed_at,
                                        "fingerprint": digest, "sha256": archive_sha256}
        self._persist_approval(state, plugin_id, digest)

    def record_install(self, plugin_id: str, *, enabled: bool = False, source: str = "", installed_at: str = "") -> None:
        with self._lock, self._file_lock():
            plugin = self.get(plugin_id)
            if plugin is None:
                raise ValueError("找不到有效的已安装插件")
            self._record_install_locked(plugin_id, enabled=enabled, source=source, installed_at=installed_at,
                                        digest=plugin.fingerprint)

    def uninstall(self, plugin_id: str) -> bool:
        with self._lock, self._file_lock():
            plugin = self.get(plugin_id)
            if plugin is None:
                return False
            target = plugin.root.resolve()
            base = self.installed_dir.resolve()
            if base not in target.parents:
                raise ValueError(f"拒绝删除插件目录外的路径：{target}")
            state = self._read_state(strict=True)
            with self._change_directory(plugin_id):
                state["enabled"].pop(plugin_id, None)
                state["sources"].pop(plugin_id, None)
                self._write_state(state)
                trust_store.revoke(self.trust_file, str(self.installed_dir.resolve()), plugin_id)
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
        require_https(cleaned)
        with self._lock, self._file_lock():
            state = self._read_state(strict=True)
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
            state = self._read_state(strict=True)
            existing = [str(u).strip() for u in state["registries"] if isinstance(u, str) and u.strip()]
            if cleaned not in existing:
                return False
            state["registries"] = [u for u in existing if u != cleaned]
            self._write_state(state)
            return True

    # ---- Enabled component collectors (used by Agent subsystems) --------

    def enabled_plugins(self) -> list[InstalledPlugin]:
        return [plugin for plugin in self.list_installed() if plugin.enabled]

    def approved_components(self, kind: str) -> list[tuple[Path, PluginApproval]]:
        result = []
        for plugin in self.enabled_plugins():
            component = plugin.component_paths()[kind]
            if component is not None:
                result.append((component, plugin.approval))
        return result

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
