"""MCP server configuration schema, layered reading, migration, and atomic mutations."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml

from . import bounded_yaml, config_secrets, userdirs
from .child_env import is_credential
from .config_persistence import _atomic_write_text, _guard_secret_write, _register_credential_value
from .plugin_approval import PluginApproval
from .secret_guard import register_secret

DEFAULT_MCP_CALL_TIMEOUT = 180.0
_MCP_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_WARNED_UNSET_MCP_VARS: set[tuple[str, str, str]] = set()
_MCP_CACHE_LOCK = threading.Lock()
_MCP_LAYER_CACHE: dict[Path, tuple[bytes, dict[str, Any]]] = {}
_LEGACY_MCP_MIGRATED_MARKER = ".legacy_account_mcp_migrated"
_LEGACY_MCP_MIGRATION_DONE: set[Path] = set()


def _mcp_call_timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 3600:
        raise ValueError("call_timeout 必须是大于 0 且不超过 3600 的秒数")
    return float(value)


def _user_config_path(user_config: str | Path | None = None) -> Path:
    return Path(user_config).expanduser() if user_config else userdirs.path("config.yaml")


@dataclass(frozen=True)
class MCPServerConfig:
    """A validated external MCP server definition.

    ``enabled`` 是唯一的"用户开关"：停用的条目仍然留在配置里（名字被占用，
    重名添加会被拒绝），但不会进入任何连接路径。它**不参与信任指纹**——
    关掉再打开不该让用户重新确认一次来源。
    """

    name: str
    type: Literal["stdio", "http"]
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    disabled_tools: tuple[str, ...] = ()
    call_timeout: float = DEFAULT_MCP_CALL_TIMEOUT
    plugin_approval: PluginApproval | None = field(default=None, repr=False)


def valid_mcp_url(value: str) -> bool:
    """MCP HTTP 端点只能是干净的 http(s) URL。

    拒绝 file/data 等 scheme，避免把标准库 urlopen 的执行面交给项目配置；
    也拒绝内嵌账号密码和换行（会把凭据/额外请求头带进网络层）。
    """
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value.strip())
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and (parsed.port is None or 1 <= parsed.port <= 65535)
            and not any(char in value for char in "\r\n\x00")
        )
    except (TypeError, ValueError):
        return False


def _expand_mcp_value(value: str, server: str, field_name: str) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in os.environ:
            warn_key = (str(server), str(field_name), str(name))
            if warn_key not in _WARNED_UNSET_MCP_VARS:
                _WARNED_UNSET_MCP_VARS.add(warn_key)
                print(f"[mcp] warning: {server}.{field_name} references unset ${{{name}}}", file=sys.stderr)
            return ""
        if is_credential(name):
            register_secret(os.environ[name])
        return os.environ[name]

    return _MCP_VAR_PATTERN.sub(replace, value)


def _resolve_mcp_layer_path(root: str | Path, layer: str, user_config: str | Path | None) -> Path:
    if layer == "project":
        return Path(root) / ".codepulse.yaml"
    if layer == "user":
        return _user_config_path(user_config)
    raise ValueError("layer 必须是 project 或 user")


def upsert_mcp_server(
    root: str | Path,
    name: str,
    definition: dict[str, Any],
    *,
    user_config: str | Path | None = None,
    layer: str = "project",
) -> None:
    """把一个 MCP server 写入某一层配置（保留文件其余内容），原子写。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name) or "__" in name:
        raise ValueError("服务器名只能包含字母、数字、下划线或短横线（1~100 位），且不能包含双下划线 '__'")
    kind = str(definition.get("type", ""))
    if kind not in {"stdio", "http"}:
        raise ValueError("type 必须是 stdio 或 http")
    if kind == "stdio" and not str(definition.get("command", "")).strip():
        raise ValueError("stdio 类型必须提供 command")
    if kind == "http" and not valid_mcp_url(str(definition.get("url", ""))):
        raise ValueError("http 类型的 url 必须是不含账号密码的 http(s) 地址")
    if "call_timeout" in definition:
        _mcp_call_timeout(definition["call_timeout"])
    if not isinstance(definition.get("enabled", True), bool):
        raise ValueError("enabled 必须是 true 或 false")
    path = _resolve_mcp_layer_path(root, layer, user_config)
    definition = dict(definition)
    if definition.get("enabled", True):
        definition.pop("enabled", None)
    from .mutations import file_lock

    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        data: dict[str, Any] = {}
        if path.exists():
            try:
                loaded = bounded_yaml.load(path)
            except (OSError, UnicodeError, yaml.YAMLError) as exc:
                raise ValueError(f"现有 {path.name} 无法解析，请先手动修复：{exc}") from exc
            if loaded is not None:
                if not isinstance(loaded, dict):
                    raise ValueError(f"现有 {path.name} 顶层必须是键值映射")
                data = loaded
        servers = data.setdefault("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ValueError("现有 mcp_servers 段必须是键值映射")
        existing_entry = servers.get(name)
        if isinstance(existing_entry, dict) and "call_timeout" in existing_entry:
            definition.setdefault("call_timeout", existing_entry["call_timeout"])
        if (
            isinstance(existing_entry, dict)
            and "disabled_tools" not in definition
            and isinstance(existing_entry.get("disabled_tools"), list)
            and existing_entry["disabled_tools"]
        ):
            definition["disabled_tools"] = list(existing_entry["disabled_tools"])
        servers[name] = definition
        _guard_secret_write(path, data, pattern=path.name)
        data = config_secrets.protect_config(path, data, providers=False)
        _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def remove_mcp_server(
    root: str | Path,
    name: str,
    *,
    user_config: str | Path | None = None,
    layer: str = "project",
) -> bool:
    """从指定层的 MCP 配置移除一个 server；返回是否真的移除了。"""
    path = _resolve_mcp_layer_path(root, layer, user_config)
    if not path.exists():
        return False
    from .mutations import file_lock

    with file_lock(path):
        if not path.exists():
            return False
        try:
            data = bounded_yaml.load(path)
        except (OSError, UnicodeError, yaml.YAMLError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("mcp_servers"), dict):
            return False
        if name not in data["mcp_servers"]:
            return False
        del data["mcp_servers"][name]
        _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return True


def set_mcp_server_enabled(
    root: str | Path,
    name: str,
    enabled: bool,
    *,
    user_config: str | Path | None = None,
    layer: str = "project",
    expected_file: bytes | None = None,
) -> bool:
    """把某层里的一个 MCP server 标记为启用/停用；返回是否真的改到了。"""
    path = _resolve_mcp_layer_path(root, layer, user_config)
    if not path.exists():
        return False
    from .mutations import file_lock

    with file_lock(path):
        if not path.exists():
            return False
        try:
            raw = path.read_bytes()
            if expected_file is not None and expected_file != raw:
                return False
            data = bounded_yaml.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("mcp_servers"), dict):
            return False
        definition = data["mcp_servers"].get(name)
        if not isinstance(definition, dict):
            return False
        if enabled:
            if "enabled" not in definition:
                return True
            definition.pop("enabled")
        else:
            if definition.get("enabled") is False:
                return True
            definition["enabled"] = False
        _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return True


def set_mcp_tool_enabled(
    root: str | Path,
    name: str,
    tool_name: str,
    enabled: bool,
    *,
    user_config: str | Path | None = None,
    layer: str = "project",
) -> bool:
    """Persist per-tool enable/disable state for one MCP server via ``disabled_tools``."""
    clean_tool = str(tool_name or "").strip()
    if not clean_tool:
        raise ValueError("工具名称不能为空")
    path = _resolve_mcp_layer_path(root, layer, user_config)
    if not path.exists():
        return False
    from .mutations import file_lock

    with file_lock(path):
        if not path.exists():
            return False
        try:
            data = bounded_yaml.load(path)
        except (OSError, UnicodeError, yaml.YAMLError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("mcp_servers"), dict):
            return False
        definition = data["mcp_servers"].get(name)
        if not isinstance(definition, dict):
            return False
        raw_disabled = definition.get("disabled_tools")
        disabled = {
            str(item).strip()
            for item in (raw_disabled if isinstance(raw_disabled, list) else ())
            if str(item).strip()
        }
        before = set(disabled)
        if enabled:
            disabled.discard(clean_tool)
        else:
            disabled.add(clean_tool)
        if disabled == before:
            return True
        if disabled:
            definition["disabled_tools"] = sorted(disabled)
        else:
            definition.pop("disabled_tools", None)
        _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return True


def set_mcp_disabled_tools(
    root: str | Path,
    name: str,
    disabled_tools: list[str] | tuple[str, ...] | set[str],
    *,
    user_config: str | Path | None = None,
    layer: str = "project",
) -> bool:
    """Replace the ``disabled_tools`` list for one MCP server atomically."""
    path = _resolve_mcp_layer_path(root, layer, user_config)
    if not path.exists():
        return False
    cleaned = sorted({str(item).strip() for item in (disabled_tools or ()) if str(item).strip()})
    from .mutations import file_lock

    with file_lock(path):
        if not path.exists():
            return False
        try:
            data = bounded_yaml.load(path)
        except (OSError, UnicodeError, yaml.YAMLError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("mcp_servers"), dict):
            return False
        definition = data["mcp_servers"].get(name)
        if not isinstance(definition, dict):
            return False
        if cleaned:
            definition["disabled_tools"] = cleaned
        else:
            definition.pop("disabled_tools", None)
        _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return True


def migrate_legacy_account_mcp_servers(user_config: str | Path | None = None) -> list[str]:
    """将旧版登录账号目录（``<home>/users/*/config.yaml``）中的 ``mcp_servers`` 一次性合并回全局配置。"""
    target = _user_config_path(user_config)
    home = target.parent
    users_dir = home / "users"
    marker = home / _LEGACY_MCP_MIGRATED_MARKER
    if not users_dir.is_dir() or marker.exists():
        return []

    try:
        candidates = sorted(
            (p for p in users_dir.glob("*/config.yaml") if p.is_file()),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []

    legacy_servers: dict[str, dict[str, Any]] = {}
    for source in candidates:
        try:
            loaded = bounded_yaml.load(source)
        except (OSError, UnicodeError, yaml.YAMLError):
            continue
        if not isinstance(loaded, dict):
            continue
        raw_servers = loaded.get("mcp_servers")
        if not isinstance(raw_servers, dict):
            continue
        for name, definition in raw_servers.items():
            key = str(name)
            if key in legacy_servers or not isinstance(definition, dict):
                continue
            if definition.get("type") not in {"stdio", "http"}:
                continue
            legacy_servers[key] = dict(definition)

    from .mutations import atomic_write, file_lock

    target.parent.mkdir(parents=True, exist_ok=True)
    migrated: list[str] = []
    with file_lock(target):
        if marker.exists():
            return []
        if legacy_servers:
            data: dict[str, Any] = {}
            if target.exists():
                try:
                    loaded = bounded_yaml.load(target)
                except (OSError, UnicodeError, yaml.YAMLError):
                    return []
                if loaded is not None:
                    if not isinstance(loaded, dict):
                        return []
                    data = loaded
            existing = data.get("mcp_servers")
            if existing is None:
                existing = {}
                data["mcp_servers"] = existing
            elif not isinstance(existing, dict):
                return []
            for name, definition in legacy_servers.items():
                if name not in existing:
                    existing[name] = definition
                    migrated.append(name)
            if migrated:
                _guard_secret_write(target, data)
                data = config_secrets.protect_config(target, data, providers=False)
                _atomic_write_text(target, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
                with _MCP_CACHE_LOCK:
                    _MCP_LAYER_CACHE.pop(target, None)
        try:
            marker_body = "\n".join(migrated) + ("\n" if migrated else "")
            atomic_write(marker, marker_body, mode=0o600)
        except OSError:
            pass
    return migrated


def _maybe_migrate_legacy_account_mcp(user_path: Path) -> None:
    from .config import ConfigError

    home = user_path.parent
    with _MCP_CACHE_LOCK:
        if home in _LEGACY_MCP_MIGRATION_DONE:
            return
    if not (home / "users").is_dir():
        return
    marker = home / _LEGACY_MCP_MIGRATED_MARKER
    if not marker.exists():
        try:
            migrate_legacy_account_mcp_servers(user_path)
        except (OSError, ConfigError):
            return
    if marker.exists():
        with _MCP_CACHE_LOCK:
            if len(_LEGACY_MCP_MIGRATION_DONE) >= 64:
                _LEGACY_MCP_MIGRATION_DONE.clear()
            _LEGACY_MCP_MIGRATION_DONE.add(home)


def _read_mcp_layer(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError:
        with _MCP_CACHE_LOCK:
            _MCP_LAYER_CACHE.pop(path, None)
        return {}
    stamp = hashlib.sha256(raw).digest()
    with _MCP_CACHE_LOCK:
        cached = _MCP_LAYER_CACHE.get(path)
        if cached is not None and cached[0] == stamp:
            return dict(cached[1])
    try:
        value = bounded_yaml.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        print(f"[mcp] warning: ignoring invalid config {path}: {exc}", file=sys.stderr)
        return {}
    if not isinstance(value, dict) or not isinstance(value.get("mcp_servers", {}), dict):
        return {}
    servers = dict(value.get("mcp_servers", {}))
    with _MCP_CACHE_LOCK:
        if len(_MCP_LAYER_CACHE) >= 32:
            _MCP_LAYER_CACHE.clear()
        _MCP_LAYER_CACHE[path] = (stamp, servers)
    return dict(servers)


def project_mcp_server_names(root: str | Path) -> set[str]:
    """列出项目级 .codepulse.yaml 中定义的 MCP 服务器名。"""
    return set(_read_mcp_layer(Path(root).resolve() / ".codepulse.yaml"))


def mcp_server_names(root: str | Path, *, user_config: str | Path | None = None) -> set[str]:
    """合并前两层后的 MCP 服务器名集合（项目级覆盖用户级，不做条目校验）。"""
    project_root = Path(root).resolve()
    user_path = _user_config_path(user_config)
    if user_config is None:
        _maybe_migrate_legacy_account_mcp(user_path)
    names: set[str] = set()
    for layer in (_read_mcp_layer(user_path), _read_mcp_layer(project_root / ".codepulse.yaml")):
        names.update(str(name) for name in layer)
    return names


def _read_mcp_enabled(raw: dict[str, Any]) -> bool:
    """解析 ``enabled``：只有明确写成假值才算停用。"""
    value = raw.get("enabled", True)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "no", "off", "0", "disabled"}
    return True


def load_mcp_servers(
    root: str | Path,
    *,
    user_config: str | Path | None = None,
    include_disabled: bool = False,
    include_plugins: bool | None = None,
) -> list[MCPServerConfig]:
    """Load plugin/user/project MCP servers; invalid entries are isolated and skipped."""
    from .config import ConfigError

    project_root = Path(root).resolve()
    user_path = _user_config_path(user_config)
    if user_config is None:
        _maybe_migrate_legacy_account_mcp(user_path)
    if include_plugins is None:
        include_plugins = user_config is None
    merged: dict[str, tuple[Any, PluginApproval | None]] = {}
    if include_plugins:
        from codepulse.plugins.store import PluginStore
        for plugin in PluginStore().enabled_plugins():
            for name, definition in (plugin.manifest.mcp_servers or {}).items():
                merged[str(name)] = definition, plugin.approval
    sources: dict[str, Path] = {}
    for source in (user_path, project_root / ".codepulse.yaml"):
        for name, definition in _read_mcp_layer(source).items():
            merged[str(name)] = definition, None
            sources[str(name)] = source
    servers: list[MCPServerConfig] = []
    for name, (raw, approval) in merged.items():
        if "__" in name or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name):
            print(f"[mcp] warning: skip server {name}: invalid server name (must not contain '__')", file=sys.stderr)
            continue
        if not isinstance(raw, dict):
            print(f"[mcp] warning: skip server {name}: definition must be a map", file=sys.stderr)
            continue
        kind = raw.get("type")
        if kind not in {"stdio", "http"}:
            print(f"[mcp] warning: skip server {name}: type must be stdio or http", file=sys.stderr)
            continue
        enabled = _read_mcp_enabled(raw)
        if not enabled and not include_disabled:
            continue
        if name in sources:
            try:
                raw = config_secrets.open_server(sources[name], name, raw)
            except ConfigError:
                print(f"[mcp] warning: skip server {name}: cannot unlock credentials", file=sys.stderr)
                continue
        try:
            call_timeout = _mcp_call_timeout(raw.get("call_timeout", DEFAULT_MCP_CALL_TIMEOUT))
        except ValueError as exc:
            print(f"[mcp] warning: skip server {name}: {exc}", file=sys.stderr)
            continue
        raw_disabled_tools = raw.get("disabled_tools")
        disabled_tools = tuple(sorted({
            str(item).strip()
            for item in (raw_disabled_tools if isinstance(raw_disabled_tools, list) else ())
            if isinstance(item, str) and item.strip()
        }))
        if kind == "stdio":
            command = raw.get("command")
            args = raw.get("args", [])
            env = raw.get("env", {})
            if not isinstance(command, str) or not command.strip():
                print(f"[mcp] warning: skip server {name}: stdio command is required", file=sys.stderr)
                continue
            if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
                print(f"[mcp] warning: skip server {name}: args must be a string list", file=sys.stderr)
                continue
            if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
                print(f"[mcp] warning: skip server {name}: env must be a string map", file=sys.stderr)
                continue
            expanded_env = {k: _expand_mcp_value(v, name, "env") for k, v in env.items()}
            for k, v in expanded_env.items():
                _register_credential_value(k, v)
            servers.append(MCPServerConfig(
                name, "stdio", command=command, args=tuple(args), env=expanded_env,
                plugin_approval=approval,
                enabled=enabled, disabled_tools=disabled_tools, call_timeout=call_timeout,
            ))
        else:
            url = raw.get("url")
            headers = raw.get("headers", {})
            if not isinstance(url, str) or not valid_mcp_url(url):
                print(f"[mcp] warning: skip server {name}: http url must be a plain http(s) address", file=sys.stderr)
                continue
            if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
                print(f"[mcp] warning: skip server {name}: headers must be a string map", file=sys.stderr)
                continue
            expanded_headers = {k: _expand_mcp_value(v, name, "headers") for k, v in headers.items()}
            for k, v in expanded_headers.items():
                _register_credential_value(k, v)
            servers.append(MCPServerConfig(
                name, "http", url=url, headers=expanded_headers,
                plugin_approval=approval,
                enabled=enabled, disabled_tools=disabled_tools, call_timeout=call_timeout,
            ))
    return servers
