"""Unified read-only inspection and per-domain revocation facade across user-owned trust stores.

Each trust domain keeps its own physical file on disk under ``userdirs.home()`` so
security boundaries, schemas, and file locks stay isolated and independently auditable.
This facade aggregates them for inspection, diagnostics, and explicit revocation without
merging or weakening any underlying store.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import bounded_yaml, config_trust, trust_store, userdirs
from .mutations import atomic_write, file_lock


@dataclass(frozen=True)
class TrustDomainSummary:
    """Snapshot of one trust store domain for a project (or global store)."""

    domain: str
    label: str
    path: Path
    exists: bool
    scope_type: str  # "project" | "global"
    entries: tuple[str, ...]
    count: int


# Trust-store domains backed by the standard `{project_root: {name: fingerprint}}` schema.
_STANDARD_PROJECT_DOMAINS: tuple[tuple[str, str, str], ...] = (
    ("mcp", "项目 MCP 服务器信任", "mcp_trust.yaml"),
    ("hooks", "项目 Hook 规则信任", "hook_trust.yaml"),
    ("skills", "项目 Skill 资产信任", "skill_trust.yaml"),
    ("agents", "项目子 Agent 定义信任", "agent_trust.yaml"),
    ("context", "项目指令与记忆信任", "context_trust.yaml"),
    ("tasks", "项目测试/构建配置信任", "task_trust.yaml"),
)


def _norm_project(project_root: str | Path) -> str:
    return os.path.normcase(str(Path(project_root).resolve()))


def _matching_mapping_keys(data: dict[str, Any], project_root: str | Path) -> list[str]:
    norm = _norm_project(project_root)
    matches: list[str] = []
    for key in data:
        if not isinstance(key, str):
            continue
        if key == norm:
            matches.append(key)
            continue
        try:
            if os.path.normcase(str(Path(key).resolve())) == norm or os.path.normcase(key) == norm:
                matches.append(key)
        except (OSError, ValueError):
            if os.path.normcase(key) == norm:
                matches.append(key)
    return matches


class TrustRegistry:
    """Facade for inspecting and revoking user-owned trust records across separate files."""

    def __init__(self, user_dir: str | Path | None = None) -> None:
        self.user_dir = Path(user_dir).expanduser() if user_dir is not None else None

    def _home(self) -> Path:
        return self.user_dir if self.user_dir is not None else userdirs.home()

    def _path(self, filename: str) -> Path:
        return self._home() / filename

    def domain_names(self) -> tuple[str, ...]:
        return (
            *(domain for domain, _, _ in _STANDARD_PROJECT_DOMAINS),
            "config",
            "permissions",
            "plugins",
        )

    def inspect_project(self, project_root: str | Path) -> list[TrustDomainSummary]:
        """Inspect all trust domains for ``project_root`` (plus installed plugin trust)."""
        root = Path(project_root).resolve()
        summaries: list[TrustDomainSummary] = []

        for domain, label, filename in _STANDARD_PROJECT_DOMAINS:
            path = self._path(filename)
            data = trust_store.load(path)
            matched: dict[str, str] = {}
            for key in _matching_mapping_keys(data, root):
                scope = data.get(key)
                if isinstance(scope, dict):
                    matched.update(scope)
            names = tuple(sorted(matched.keys()))
            summaries.append(
                TrustDomainSummary(
                    domain=domain,
                    label=label,
                    path=path,
                    exists=path.is_file(),
                    scope_type="project",
                    entries=names,
                    count=len(names),
                )
            )

        # Project model/media routing config trust (config_trust.yaml)
        cfg_path = self._path(config_trust.DEFAULT_FILENAME)
        cfg_data = config_trust.load_trust(cfg_path)
        cfg_entries: list[str] = []
        for key in _matching_mapping_keys(cfg_data, root):
            rec = cfg_data.get(key)
            if isinstance(rec, str) and rec:
                cfg_entries.append("all")
            elif isinstance(rec, dict):
                cfg_entries.extend(str(k) for k in rec.keys())
        cfg_unique = tuple(sorted(dict.fromkeys(cfg_entries)))
        summaries.append(
            TrustDomainSummary(
                domain="config",
                label="项目模型路由配置信任",
                path=cfg_path,
                exists=cfg_path.is_file(),
                scope_type="project",
                entries=cfg_unique,
                count=len(cfg_unique),
            )
        )

        # Permission rule / directory policy trust (permission_trust.yaml)
        perm_path = self._path("permission_trust.yaml")
        perm_entries: list[str] = []
        try:
            raw_perm = bounded_yaml.load(perm_path) if perm_path.is_file() else {}
        except Exception:
            raw_perm = {}
        if isinstance(raw_perm, dict):
            for key in _matching_mapping_keys(raw_perm, root):
                scope_map = raw_perm.get(key)
                if isinstance(scope_map, dict):
                    for scope_name, record in scope_map.items():
                        if isinstance(record, dict) and (record.get("fingerprint") or record.get("entries")):
                            perm_entries.append(str(scope_name))
        perm_unique = tuple(sorted(dict.fromkeys(perm_entries)))
        summaries.append(
            TrustDomainSummary(
                domain="permissions",
                label="项目权限规则文件信任",
                path=perm_path,
                exists=perm_path.is_file(),
                scope_type="project",
                entries=perm_unique,
                count=len(perm_unique),
            )
        )

        # Installed plugins trust (plugin-trust.yaml; keyed by installed dir)
        plugin_path = self._path("plugin-trust.yaml")
        plugin_data = trust_store.load(plugin_path)
        plugin_names: list[str] = []
        for scope in plugin_data.values():
            if isinstance(scope, dict):
                plugin_names.extend(str(k) for k in scope.keys())
        plugin_unique = tuple(sorted(dict.fromkeys(plugin_names)))
        summaries.append(
            TrustDomainSummary(
                domain="plugins",
                label="已安装插件信任",
                path=plugin_path,
                exists=plugin_path.is_file(),
                scope_type="global",
                entries=plugin_unique,
                count=len(plugin_unique),
            )
        )

        return summaries

    def revoke_domain(
        self,
        domain: str,
        project_root: str | Path,
        *,
        entry: str | None = None,
    ) -> bool:
        """Revoke trust for one domain (optionally one entry) without altering other trust files."""
        root = Path(project_root).resolve()
        std_map = {name: filename for name, _, filename in _STANDARD_PROJECT_DOMAINS}
        if domain in std_map:
            path = self._path(std_map[domain])
            if not path.is_file():
                return False
            if entry is not None:
                return trust_store.revoke(path, root, entry)
            before = trust_store.load(path)
            had = bool(_matching_mapping_keys(before, root))
            if not had:
                return False
            trust_store.forget(path, root)
            return True

        if domain == "config":
            cfg_path = self._path(config_trust.DEFAULT_FILENAME)
            if not cfg_path.is_file():
                return False
            before = config_trust.load_trust(cfg_path)
            if not _matching_mapping_keys(before, root):
                return False
            config_trust.forget_project(cfg_path, root)
            return True

        if domain == "permissions":
            perm_path = self._path("permission_trust.yaml")
            if not perm_path.is_file():
                return False
            changed = False
            with file_lock(perm_path):
                try:
                    raw = bounded_yaml.load(perm_path)
                except Exception:
                    return False
                if not isinstance(raw, dict):
                    return False
                keys = _matching_mapping_keys(raw, root)
                if not keys:
                    return False
                for key in keys:
                    if entry is None:
                        raw.pop(key, None)
                        changed = True
                    else:
                        scope_map = raw.get(key)
                        if isinstance(scope_map, dict) and entry in scope_map:
                            scope_map.pop(entry, None)
                            changed = True
                            if not scope_map:
                                raw.pop(key, None)
                if changed:
                    atomic_write(perm_path, bounded_yaml.dump(raw), mode=0o600)
            return changed

        if domain == "plugins":
            plugin_path = self._path("plugin-trust.yaml")
            if not plugin_path.is_file():
                return False
            changed = False
            with file_lock(plugin_path):
                data = trust_store.load(plugin_path, strict=False)
                for scope_key in list(data.keys()):
                    entries = data.get(scope_key)
                    if not isinstance(entries, dict):
                        continue
                    if entry is None:
                        if entries:
                            data.pop(scope_key, None)
                            changed = True
                    elif entry in entries:
                        entries.pop(entry, None)
                        changed = True
                        if not entries:
                            data.pop(scope_key, None)
                if changed:
                    atomic_write(plugin_path, bounded_yaml.dump(data), mode=0o600)
            return changed

        raise ValueError(f"未知信任域：{domain}")

    def revoke_all_project(self, project_root: str | Path) -> dict[str, bool]:
        """Revoke all project-scoped trust domains for ``project_root`` (leaves global plugin trust untouched)."""
        results: dict[str, bool] = {}
        for domain, _, _ in _STANDARD_PROJECT_DOMAINS:
            results[domain] = self.revoke_domain(domain, project_root)
        results["config"] = self.revoke_domain("config", project_root)
        results["permissions"] = self.revoke_domain("permissions", project_root)
        return results

    def format_report(self, project_root: str | Path) -> str:
        """Render a concise human-readable trust audit report for ``project_root``."""
        lines = [f"项目信任概览（{_norm_project(project_root)}）"]
        for item in self.inspect_project(project_root):
            if item.count == 0:
                lines.append(f"- {item.domain}（{item.label}）：无记录")
            else:
                preview = ", ".join(item.entries[:6])
                more = f" 等 {item.count} 项" if item.count > 6 else ""
                lines.append(f"- {item.domain}（{item.label}）：{preview}{more}")
        return "\n".join(lines)


__all__ = ["TrustDomainSummary", "TrustRegistry"]
