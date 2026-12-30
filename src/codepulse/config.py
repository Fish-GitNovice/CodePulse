"""配置加载与校验：读取 .codepulse/config.yaml，产出 providers 列表。

校验原则：任何问题都抛带位置的 ConfigError（如 "providers[1].api_key 不能为空"），
绝不带出崩溃堆栈——启动期配置错误要让人一眼看懂怎么改。
密钥支持 ${ENV_VAR} 引用。设置保存时对直接输入的模型密钥使用系统密钥库保护。
"""

from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import sys
from typing import Any, Literal

import yaml

from . import bounded_yaml, config_trust, userdirs
from .config_mcp import (
    DEFAULT_MCP_CALL_TIMEOUT as DEFAULT_MCP_CALL_TIMEOUT,
    MCPServerConfig as MCPServerConfig,
    _LEGACY_MCP_MIGRATED_MARKER as _LEGACY_MCP_MIGRATED_MARKER,
    _LEGACY_MCP_MIGRATION_DONE as _LEGACY_MCP_MIGRATION_DONE,
    _MCP_CACHE_LOCK as _MCP_CACHE_LOCK,
    _MCP_LAYER_CACHE as _MCP_LAYER_CACHE,
    _MCP_VAR_PATTERN as _MCP_VAR_PATTERN,
    _WARNED_UNSET_MCP_VARS as _WARNED_UNSET_MCP_VARS,
    _expand_mcp_value as _expand_mcp_value,
    _maybe_migrate_legacy_account_mcp as _maybe_migrate_legacy_account_mcp,
    _mcp_call_timeout as _mcp_call_timeout,
    _read_mcp_enabled as _read_mcp_enabled,
    _read_mcp_layer as _read_mcp_layer,
    load_mcp_servers as load_mcp_servers,
    mcp_server_names as mcp_server_names,
    migrate_legacy_account_mcp_servers as migrate_legacy_account_mcp_servers,
    project_mcp_server_names as project_mcp_server_names,
    remove_mcp_server as remove_mcp_server,
    set_mcp_disabled_tools as set_mcp_disabled_tools,
    set_mcp_server_enabled as set_mcp_server_enabled,
    set_mcp_tool_enabled as set_mcp_tool_enabled,
    upsert_mcp_server as upsert_mcp_server,
    valid_mcp_url as valid_mcp_url,
)
from .config_models import (
    Config as Config,
    ConfigChangedError as ConfigChangedError,
    ConfigError as ConfigError,
    ProviderConfig as ProviderConfig,
    select_provider as select_provider,
)
from .config_parsing import (
    _ENV_VAR_PATTERN as _ENV_VAR_PATTERN,
    _PLAINTEXT_WARN_LOCK as _PLAINTEXT_WARN_LOCK,
    _PROTOCOLS as _PROTOCOLS,
    _WARNED_PLAINTEXT_KEYS as _WARNED_PLAINTEXT_KEYS,
    _config_from_mapping as _config_from_mapping,
    _expand_api_key as _expand_api_key,
    _expand_env_refs as _expand_env_refs,
    _optional_int as _optional_int,
    _optional_number as _optional_number,
    _params_map as _params_map,
    _parse_positive_int_field as _parse_positive_int_field,
    _parse_provider_entry as _parse_provider_entry,
    _reasoning_dialect as _reasoning_dialect,
    _reasoning_effort_map as _reasoning_effort_map,
    _reasoning_efforts as _reasoning_efforts,
    _string_map as _string_map,
    _valid_provider_base_url as _valid_provider_base_url,
)
from .config_persistence import (
    _AUTH_SCHEME_PREFIX as _AUTH_SCHEME_PREFIX,
    _SECRET_HEADER as _SECRET_HEADER,
    _UNSET_VERSION as _UNSET_VERSION,
    _atomic_write_text as _atomic_write_text,
    _guard_secret_write as _guard_secret_write,
    _key_reference as _key_reference,
    _plaintext_secret_fields as _plaintext_secret_fields,
    _register_credential_value as _register_credential_value,
    _restrict_windows_acl as _restrict_windows_acl,
    _retain_hidden_providers as _retain_hidden_providers,
    _save_providers_locked as _save_providers_locked,
    config_version as config_version,
    provider_mapping as provider_mapping,
    provider_write_guard as provider_write_guard,
    save_providers as save_providers,
)
from .provider_catalog import resolve_capabilities


def project_config_path(root: str | Path) -> Path:
    """项目级配置文件：``<项目根>/.codepulse/config.yaml``。"""
    return Path(root) / ".codepulse" / "config.yaml"


def user_config_path(user_config: str | Path | None = None) -> Path:
    """用户级（全局）配置文件；``None`` 走默认 ``~/.codepulse/config.yaml``。"""
    return Path(user_config).expanduser() if user_config else userdirs.path("config.yaml")


def resolve_config_path(root: str | Path, *, user_config: str | Path | None = None) -> Path | None:
    """按「项目级 → 用户级全局默认」解析模型配置，返回生效的那个路径。"""
    project = project_config_path(root)
    if project.exists():
        return project
    fallback = user_config_path(user_config)
    return fallback if fallback.exists() else None


def merge_provider_configs(
    user_providers: list[ProviderConfig],
    project_providers: list[ProviderConfig],
) -> list[ProviderConfig]:
    """Merge user-level and project-level provider lists."""
    project_names = {p.name for p in project_providers if p.name}
    project_groups = {
        (p.connection_id or p.name)
        for p in project_providers
        if (p.connection_id or p.name)
    }
    merged = [
        p for p in user_providers
        if p.name not in project_names and (p.connection_id or p.name) not in project_groups
    ]
    merged.extend(project_providers)
    return merged


def _tag_config_origin(
    cfg: Config,
    origin: Literal["", "user", "project", "magpie"],
    *,
    untrusted_indices: set[int] | frozenset[int] = frozenset(),
) -> Config:
    providers = [
        replace(p, origin=origin, untrusted=(idx in untrusted_indices))
        for idx, p in enumerate(cfg.providers)
    ]
    untrusted_names = {p.name for p in providers if p.untrusted and p.name}
    images = [
        replace(p, origin=origin, untrusted=(p.name in untrusted_names))
        for p in cfg.image_providers
    ]
    return replace(cfg, providers=providers, image_providers=images)


def merge_configs(
    user_cfg: Config | None,
    project_cfg: Config | None,
    *,
    include_magpie: bool = True,
) -> Config:
    """Combine user and project ``Config`` layers and optionally overlay Magpie."""
    if user_cfg is None and project_cfg is None:
        raise ConfigError("没有可合并的模型配置")
    if user_cfg is None:
        assert project_cfg is not None
        merged = project_cfg
    elif project_cfg is None:
        merged = user_cfg
    else:
        seen_warnings: set[str] = set()
        warnings: list[str] = []
        for w in (*user_cfg.warnings, *project_cfg.warnings):
            if w not in seen_warnings:
                seen_warnings.add(w)
                warnings.append(w)
        merged = Config(
            providers=merge_provider_configs(user_cfg.providers, project_cfg.providers),
            image_providers=merge_provider_configs(user_cfg.image_providers, project_cfg.image_providers),
            enable_subagent_background=(
                project_cfg.enable_subagent_background
                if project_cfg.enable_subagent_background is not None
                else user_cfg.enable_subagent_background
            ),
            coordinator_mode=bool(project_cfg.coordinator_mode or user_cfg.coordinator_mode),
            warnings=tuple(warnings),
        )
    if include_magpie:
        merged = _apply_magpie_overlay(merged)
    return merged


def _untrusted_provider_indices(dropped_fields: list[str]) -> set[int]:
    indices: set[int] = set()
    for field_name in dropped_fields:
        if field_name.startswith("providers["):
            rest = field_name[len("providers["):]
            idx_str, sep, _ = rest.partition("]")
            if sep and idx_str.isdigit():
                indices.add(int(idx_str))
    return indices


def _load_optional_layer(
    path: Path,
    *,
    origin: Literal["user", "project"],
    project_root: str | Path | None = None,
    trust_path: str | Path | None = None,
    allow_empty_providers: bool = False,
) -> Config | None:
    if not path.is_file():
        return None
    data = _read_config_mapping(path)
    dropped: list[str] = []
    if project_root is not None:
        data = apply_config_trust(
            data, path=path, project_root=project_root, trust_path=trust_path, dropped=dropped,
        )
    if allow_empty_providers:
        if data is None or (isinstance(data, dict) and not data.get("providers")):
            return None
    untrusted_indices: set[int] | frozenset[int] = (
        _untrusted_provider_indices(dropped) if project_root is not None else frozenset()
    )
    cfg = _config_from_mapping(data, untrusted_indices=untrusted_indices, config_path=path)
    return _tag_config_origin(cfg, origin, untrusted_indices=untrusted_indices)


def load_merged(
    root: str | Path,
    *,
    user_config: str | Path | None = None,
    trust_path: str | Path | None = None,
    include_project: bool = True,
    include_magpie: bool = True,
) -> Config:
    """Load merged ``user + project + magpie`` model configuration."""
    user_file = user_config_path(user_config)
    proj_file = project_config_path(root) if include_project else None
    if proj_file is not None and _same_path(proj_file, user_file):
        proj_file = None

    user_cfg: Config | None = None
    proj_cfg: Config | None = None
    if user_file.is_file():
        user_cfg = _load_optional_layer(
            user_file,
            origin="user",
            allow_empty_providers=(proj_file is not None and proj_file.is_file()),
        )
    if proj_file is not None and proj_file.is_file():
        proj_cfg = _load_optional_layer(
            proj_file,
            origin="project",
            project_root=root,
            trust_path=trust_path,
            allow_empty_providers=(user_cfg is not None),
        )

    if user_cfg is None and proj_cfg is None:
        if include_project:
            raise ConfigError(
                f"配置文件不存在：既没有 {project_config_path(root)}，"
                f"也没有用户级默认 {user_file}\n"
                "请参考 .codepulse/config.yaml.example 创建其中之一"
            )
        raise ConfigError(
            f"配置文件不存在：{user_file}\n"
            "请参考 .codepulse/config.yaml.example 创建"
        )
    return merge_configs(user_cfg, proj_cfg, include_magpie=include_magpie)


def load_effective(
    root: str | Path,
    *,
    user_config: str | Path | None = None,
    trust_path: str | Path | None = None,
) -> Config:
    """加载项目生效配置：合并用户级全局默认与项目级覆盖，再叠加 Magpie。"""
    return load_merged(
        root,
        user_config=user_config,
        trust_path=trust_path,
        include_project=True,
        include_magpie=True,
    )


def effective_config_path(root: str | Path, *, user_config: str | Path | None = None) -> Path:
    """桌面端保存模型配置时该落到哪个文件。"""
    return resolve_config_path(root, user_config=user_config) or project_config_path(root)


def _config_project_root(path: Path, user_config: str | Path | None) -> Path | None:
    if _same_path(path, user_config_path(user_config)):
        return None
    if path.parent.name == ".codepulse" and path.name == "config.yaml":
        return path.parent.parent
    return None


def load(
    path: str | Path,
    *,
    project_root: str | Path | None = None,
    trust_path: str | Path | None = None,
    dropped_fields: list[str] | None = None,
    apply_magpie: bool = True,
) -> Config:
    """加载并校验配置，任何问题都抛 ConfigError，绝不带出崩溃堆栈。"""
    p = Path(path)
    data = _read_config_mapping(p)
    dropped: list[str] = []
    data = apply_config_trust(data, path=p, project_root=project_root, trust_path=trust_path, dropped=dropped)
    if dropped_fields is not None:
        dropped_fields.extend(dropped)
    cfg = _config_from_mapping(data, untrusted_indices=_untrusted_provider_indices(dropped), config_path=p)
    if project_root is not None and _same_path(p, project_config_path(project_root)):
        cfg = _tag_config_origin(cfg, "project", untrusted_indices=_untrusted_provider_indices(dropped))
    elif _same_path(p, user_config_path()):
        cfg = _tag_config_origin(cfg, "user")
    if apply_magpie and _is_app_config_file(p):
        cfg = _apply_magpie_overlay(cfg)
    return cfg


_MAGPIE_PROVIDER_NAME = "magpie"
_MAGPIE_DEFAULT_BASE_URL = "http://127.0.0.1:3425/v1"
_MAGPIE_DEFAULT_API_KEY = "magpie-codepulse"


def magpie_overlay_path() -> Path:
    """Magpie 适配插件写入的文件（用户级，默认 ``~/.codepulse/magpie.yaml``）。"""
    return userdirs.path("magpie.yaml")


def _magpie_provider() -> ProviderConfig | None:
    try:
        data = bounded_yaml.load(magpie_overlay_path())
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    model = str(data.get("model") or "").strip()
    if not model:
        return None
    base_url = str(data.get("base_url") or "").strip() or _MAGPIE_DEFAULT_BASE_URL
    if not _valid_provider_base_url(base_url):
        return None
    api_key = str(data.get("api_key") or "").strip() or _MAGPIE_DEFAULT_API_KEY
    if api_key != _MAGPIE_DEFAULT_API_KEY:
        _register_credential_value("api_key", api_key)
    return ProviderConfig(
        name=_MAGPIE_PROVIDER_NAME,
        protocol="openai-compat",
        api_key=api_key,
        model=model,
        base_url=base_url,
        capabilities=resolve_capabilities("openai-compat"),
        display_name="Magpie",
        origin="magpie",
    )


def _apply_magpie_overlay(cfg: Config) -> Config:
    provider = _magpie_provider()
    if provider is None:
        return cfg
    providers = [p for p in cfg.providers if p.name != _MAGPIE_PROVIDER_NAME]
    providers.append(provider)
    images = [p for p in cfg.image_providers if p.name != _MAGPIE_PROVIDER_NAME]
    images.append(provider)
    return replace(cfg, providers=providers, image_providers=images)


def _is_app_config_file(path: Path) -> bool:
    """是否是应用真正生效的模型配置（用户级，或项目 ``.codepulse/config.yaml``）。"""
    if _same_path(path, user_config_path()):
        return True
    return path.name == "config.yaml" and path.parent.name == ".codepulse"


_WARNED_UNTRUSTED_FIELDS: set[tuple[str, str]] = set()


def apply_config_trust(
    data: Any,
    *,
    path: str | Path,
    project_root: str | Path | None,
    trust_path: str | Path | None = None,
    dropped: list[str] | None = None,
) -> Any:
    """Apply the project-config routing trust gate and warn about dropped fields."""
    if project_root is None or not _same_path(path, project_config_path(project_root)):
        return data
    trust = config_trust.load_trust(trust_path)
    approved = config_trust.trusted_sections(trust, project_root, data)
    if approved == config_trust.ROUTING_SECTIONS:
        return data
    data, dropped_fields = config_trust.sanitize(
        data, approved=approved, approved_providers=config_trust.approved_provider_indices(trust, project_root, data),
    )
    if dropped is not None:
        dropped.extend(dropped_fields)
    for field_name in dropped_fields:
        warn_key = (os.path.normcase(str(Path(path).resolve(strict=False))), str(field_name))
        if warn_key in _WARNED_UNTRUSTED_FIELDS:
            continue
        _WARNED_UNTRUSTED_FIELDS.add(warn_key)
        print(
            f"[config] warning: 项目配置 {Path(path)} 中的 {field_name} 未受信任，已忽略。"
            "请在桌面端设置中检查并保存对应连接。",
            file=sys.stderr,
        )
    return data


def _read_config_mapping(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"配置文件不存在: {path}\n请参考 .codepulse/config.yaml.example 创建")
    try:
        return bounded_yaml.load(path)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"读取或解析配置失败: {exc}") from exc


def _same_path(left: str | Path, right: str | Path) -> bool:
    try:
        return os.path.normcase(str(Path(left).resolve(strict=False))) == os.path.normcase(
            str(Path(right).resolve(strict=False))
        )
    except (OSError, ValueError, RuntimeError):
        return False
