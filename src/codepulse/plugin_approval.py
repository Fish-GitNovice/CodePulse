"""Bind a loaded extension to one approved installation, including its helpers."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PluginApproval:
    store_root: str
    plugin_id: str
    digest: str

    @property
    def directory(self) -> Path:
        from .plugins.store import PluginStore

        return PluginStore(self.store_root).installed_dir / self.plugin_id

    def current(self) -> bool:
        # Lazy imports keep configuration and plugin discovery independent.
        from .plugins.store import PluginStore
        from .plugins.integrity import fingerprint
        from .safe_paths import is_link
        from . import trust_store

        store = PluginStore(self.store_root)
        try:
            if any(is_link(p) for p in (store.root, store.installed_dir, store.state_file, store.trust_file)):
                return False
            if store._read_state(strict=True)["enabled"].get(self.plugin_id) is not True:
                return False
            root = store.installed_dir / self.plugin_id
            if root.parent != store.installed_dir or root.name != self.plugin_id:
                return False
            if not trust_store.is_trusted(trust_store.load(store.trust_file), str(store.installed_dir.resolve()),
                                          self.plugin_id, self.digest):
                return False
            return fingerprint(root) == self.digest
        except (OSError, RuntimeError, ValueError):
            return False
