"""Provider configuration serialization, atomic persistence, optimistic locking, and plaintext secret guard."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

import yaml

from . import bounded_yaml, config_secrets, config_trust, git_exclude
from .child_env import ENV_REF_PATTERN, is_credential
from .provider_catalog import resolve_model, resolve_provider
from .secret_guard import redact, register_secret

if TYPE_CHECKING:
    from .config_models import ProviderConfig

_UNSET_VERSION = object()
_ENV_VAR_PATTERN = ENV_REF_PATTERN
_SECRET_HEADER = re.compile(r"(?:authorization|token|secret|api[-_]?key|credential|passw(?:or)?d)", re.I)
_AUTH_SCHEME_PREFIX = re.compile(r"^(?:bearer|basic|token)\s+", re.I)


def _register_credential_value(key: str, value: str) -> None:
    """Register literal or expanded credential values (stripping auth scheme prefixes)."""
    if not (is_credential(key) or _SECRET_HEADER.search(key)):
        return
    stripped = _AUTH_SCHEME_PREFIX.sub("", value.strip(), count=1).strip()
    register_secret(stripped)
    register_secret(value)


def _key_reference(value: str) -> re.Match[str] | None:
    return _ENV_VAR_PATTERN.fullmatch(value) or re.fullmatch(r"\$([A-Za-z_][A-Za-z0-9_]*)", value)


def config_version(path: str | Path) -> str | None:
    """Fingerprint the exact file so an older settings page cannot restore removed models."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def _atomic_write_text(path: Path, text: str) -> None:
    """配置落盘：原子写原语 + 凭据文件的权限收紧。

    POSIX 下临时文件以 0600 创建（原语的 mode 参数在替换前施加）；
    Windows 上 `chmod` 是空操作，可见性完全由继承的 ACL 决定——
    漫游配置或宽松父目录会让其他账户读到明文凭据，所以落盘后用
    `icacls` 显式裁掉继承、只授当前账户（失败仅告警：能写入配置
    比权限完美更重要，2026-11-17 审计 P0-1）。
    """
    from .mutations import atomic_write

    atomic_write(path, text, mode=0o600)


def _restrict_windows_acl(path: Path) -> None:
    from .mutations import restrict_windows_acl

    restrict_windows_acl(path)


def provider_mapping(cfg: ProviderConfig) -> dict[str, Any]:
    """:class:`ProviderConfig` → 可写回 YAML 的映射。

    三个取舍，目标都是让写出来的配置**和手写的一样干净**：
    - 没配过的字段不落盘，否则每个 provider 都会被灌满
      未设置的 thinking / 推导出来的 max_output_tokens 这类噪音；
    - 用 ``use:`` 引入的 provider，协议 / 端点 / 名字若与目录预设一致就不重复写，
      保持"两行接入"的样子；改过（例如指向中转站）才显式落盘；
    - ``context_window`` / ``max_output_tokens`` 与目录预设推断出的值相同时也不写——
      那是推导出来的，不是用户钉死的，写进去反而会把预设锁死。
    """
    preset = resolve_provider(cfg.provider) if cfg.provider else None
    model_preset = resolve_model(cfg.provider, cfg.model) if cfg.provider else None
    data: dict[str, Any] = {}
    if preset is not None:
        data["use"] = cfg.provider
    if preset is None or cfg.name != preset.key:
        data["name"] = cfg.name
    if preset is None or preset.protocol != cfg.protocol:
        data["protocol"] = cfg.protocol
    if cfg.base_url and (preset is None or preset.base_url != cfg.base_url):
        data["base_url"] = cfg.base_url
    data["api_key"] = cfg.api_key
    data["model"] = cfg.model
    # Keep old metadata on existing entries for inherited defaults. It no longer
    # restricts routing; newly added models never need a purpose field.
    if cfg.purpose != "chat":
        data["purpose"] = cfg.purpose
    if cfg.connection_id:
        data["connection_id"] = cfg.connection_id
    if cfg.display_name:
        data["display_name"] = cfg.display_name
    if cfg.model_label:
        data["model_label"] = cfg.model_label
    if cfg.summary_model:
        data["summary_model"] = cfg.summary_model
    if cfg.thinking is not None:
        data["thinking"] = cfg.thinking
    derived_output = model_preset.max_output_tokens if model_preset is not None else None
    if cfg.max_output_tokens is not None and cfg.max_output_tokens != derived_output:
        data["max_output_tokens"] = cfg.max_output_tokens
    derived_window = model_preset.context_window if model_preset is not None else None
    if cfg.context_window is not None and cfg.context_window != derived_window:
        data["context_window"] = cfg.context_window
    if cfg.capabilities_explicit:
        data["capabilities"] = sorted(cfg.capabilities)
    if cfg.temperature is not None:
        data["temperature"] = cfg.temperature
    if cfg.top_p is not None:
        data["top_p"] = cfg.top_p
    if cfg.timeout is not None:
        data["timeout"] = cfg.timeout
    if cfg.max_retries is not None:
        data["max_retries"] = cfg.max_retries
    if cfg.headers:
        data["headers"] = dict(cfg.headers)
    if cfg.params:
        data["params"] = dict(cfg.params)
    if cfg.strict_tools:
        data["strict_tools"] = True
    if cfg.prompt_cache != "auto":
        data["prompt_cache"] = cfg.prompt_cache
    if cfg.use_custom_protocol:
        data["use_custom_protocol"] = True
    if cfg.reasoning_efforts:
        data["reasoning_efforts"] = list(cfg.reasoning_efforts)
    if cfg.reasoning_dialect:
        data["reasoning_dialect"] = cfg.reasoning_dialect
    if cfg.reasoning_effort_map:
        data["reasoning_effort_map"] = dict(cfg.reasoning_effort_map)
    return data


@contextmanager
def provider_write_guard(versions: dict[Path, str | None]) -> Iterator[None]:
    """Check all affected files before the first write, in a consistent lock order."""
    from .config import ConfigChangedError
    from .mutations import file_lock

    with ExitStack() as stack:
        for path in sorted(versions, key=lambda p: os.path.normcase(str(p.resolve()))):
            stack.enter_context(file_lock(path))
            if config_version(path) != versions[path]:
                raise ConfigChangedError("模型配置已被其他窗口或程序修改，请重新打开设置后再保存。")
        yield


def _retain_hidden_providers(
    existing: list[dict[str, Any]],
    visible: list[ProviderConfig],
    edited: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Only rows originally shown in the editor can be removed by that editor."""
    from .config import ConfigError

    visible_names = {cfg.name for cfg in visible}
    result = list(edited)

    def name_of(row: dict[str, Any]) -> str:
        name = str(row.get("name") or "")
        if name.strip():
            return name
        preset = resolve_provider(str(row.get("use") or ""))
        return preset.key if preset else ""

    new_names = {name_of(row) for row in edited}
    for index, original in enumerate(existing):
        if not isinstance(original, dict):
            raise ConfigError(f"providers[{index}] 应该是键值对")
        name = name_of(original)
        if name in visible_names:
            continue
        if name in new_names:
            raise ConfigError(f"模型名称 {name} 已被隐藏的配置占用，请换一个名称。")
        result.insert(index, original)
    return result


def save_providers(
    root: str | Path,
    providers: list[ProviderConfig],
    *,
    user_config: str | Path | None = None,
    expected_version: str | None | object = _UNSET_VERSION,
    config_path: str | Path | None = None,
    image_provider: str | None | object = _UNSET_VERSION,
    image_defaults: dict[str, Any] | None = None,
    trust_path: str | Path | None = None,
    trusted_sections: tuple[str, ...] = ("providers",),
    allow_empty: bool = False,
    original_providers: list[ProviderConfig] | None = None,
    inherited_image_names: tuple[str, ...] = (),
) -> Path:
    """把 provider 列表写回生效的 config.yaml，返回写入的路径。"""
    from .config import effective_config_path
    from .mutations import file_lock

    path = Path(config_path) if config_path is not None else effective_config_path(root, user_config=user_config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        return _save_providers_locked(
            path,
            providers,
            user_config=user_config,
            expected_version=expected_version,
            image_provider=image_provider,
            image_defaults=image_defaults,
            trust_path=trust_path,
            trusted_sections=trusted_sections,
            allow_empty=allow_empty,
            original_providers=original_providers,
            inherited_image_names=inherited_image_names,
        )


def _save_providers_locked(
    path: Path,
    providers: list[ProviderConfig],
    *,
    user_config: str | Path | None = None,
    expected_version: str | None | object = _UNSET_VERSION,
    image_provider: str | None | object = _UNSET_VERSION,
    image_defaults: dict[str, Any] | None = None,
    trust_path: str | Path | None = None,
    trusted_sections: tuple[str, ...] = ("providers",),
    allow_empty: bool = False,
    original_providers: list[ProviderConfig] | None = None,
    inherited_image_names: tuple[str, ...] = (),
) -> Path:
    from . import config as _cfg

    if expected_version is not _UNSET_VERSION and config_version(path) != expected_version:
        raise _cfg.ConfigChangedError("模型配置已被其他窗口或程序修改，请重新打开设置后再保存。")
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = bounded_yaml.load(path)
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise _cfg.ConfigError(f"现有 {path.name} 无法解析，请先手动修复：{exc}") from exc
        if loaded is not None:
            if not isinstance(loaded, dict):
                raise _cfg.ConfigError(f"{path.name} 顶层必须是键值映射")
            data = loaded
    before = {**data}
    pending_rows: set[int] = set()
    project_root = _cfg._config_project_root(path, user_config)
    if not providers and allow_empty:
        data.pop("providers", None)
    else:
        sources_by_name: dict[str, dict[str, Any]] = {}
        sources_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for item in (data.get("providers") or []):
            if isinstance(item, dict):
                item_name = str(item.get("name") or item.get("use") or "")
                item_model = str(item.get("model") or "")
                sources_by_name.setdefault(item_name, item)
                sources_by_key[(item_name, item_model)] = item
        rows = []
        for cfg in providers:
            source = sources_by_key.get((cfg.name, cfg.model)) or sources_by_name.get(cfg.name, {})
            if cfg.untrusted:
                # Keep the original connection on disk without authorizing it
                # when the user edits a label, model or a different connection.
                if project_root is None or not source or not cfg.model.strip() or cfg.protocol != "unconfigured":
                    raise _cfg.ConfigError("请重新确认项目模型的连接设置后再保存。")
                row = {**source, "model": cfg.model}
                rows.append(row)
                pending_rows.add(id(row))
                continue
            row = provider_mapping(cfg)
            raw_key = source.get("api_key", "")
            preset = resolve_provider(source.get("use", ""))
            if not raw_key and preset and preset.api_key_env:
                raw_key = "${" + preset.api_key_env + "}"
            key_ref = _key_reference(raw_key.strip()) if isinstance(raw_key, str) else None
            if key_ref and os.environ.get(key_ref.group(1), "").strip() == cfg.api_key:
                row["api_key"] = raw_key
            for key, value in source.get("headers", {}).items() if isinstance(source.get("headers"), dict) else ():
                if isinstance(value, str) and _ENV_VAR_PATTERN.search(value):
                    try:
                        expanded = _cfg._expand_env_refs(value, f"headers.{key}")
                    except _cfg.ConfigError:
                        continue
                    if expanded == cfg.headers.get(key):
                        row.setdefault("headers", {})[key] = value
            rows.append(row)
        data["providers"] = rows
    if original_providers is not None:
        retained = _retain_hidden_providers(
            before.get("providers") or [], original_providers, data.get("providers") or [],
        )
        if retained:
            data["providers"] = retained
            if project_root is not None:
                # Rows omitted from this editor must keep their prior trust state.
                trust = config_trust.load_trust(trust_path)
                if "providers" not in config_trust.trusted_sections(trust, project_root, before):
                    reviewed = config_trust.approved_provider_indices(trust, project_root, before)
                    pending_rows.update(
                        id(row) for i, row in enumerate(before.get("providers") or [])
                        if i not in reviewed
                    )
    if image_provider is _UNSET_VERSION and original_providers is None:
        # Migrate the old role flag into a default-model reference, rather than
        # retaining a role that hides the model from one of the two callers.
        legacy_image = next((cfg.name for cfg in providers if cfg.purpose == "image"), None)
        previous = data.get("image_generation", {})
        if legacy_image and isinstance(previous, dict) and not ("provider" in previous or previous.get("model")):
            image_provider = legacy_image
    if image_provider is not _UNSET_VERSION:
        if (image_provider is not None and image_provider not in inherited_image_names
                and image_provider not in {cfg.name for cfg in providers}):
            raise _cfg.ConfigError("所选图片生成模型不存在，请重新选择。")
        # A reference replaces legacy connection fields only after an explicit
        # models edit. Keep rendering defaults, never retain a second API key.
        previous = data.get("image_generation", image_defaults or {})
        if not isinstance(previous, dict):
            raise _cfg.ConfigError("image_generation 需要为键值映射。")
        data["image_generation"] = {
            key: value for key, value in previous.items()
            if key in {"size", "quality", "timeout", "backend", "comfyui"}
        }
        if image_defaults:
            data["image_generation"].update({
                key: value for key, value in image_defaults.items()
                if key in {"size", "quality", "timeout", "backend", "comfyui"}
            })
        data["image_generation"]["provider"] = image_provider
    # Validate the complete replacement before touching a working config file.
    pending = {i for i, row in enumerate(data.get("providers") or []) if id(row) in pending_rows}
    if not (allow_empty and not providers) and not _cfg._config_from_mapping(data, untrusted_indices=pending, config_path=path).providers:
        raise _cfg.ConfigError("至少要保留一个模型。")
    _guard_secret_write(path, data)
    data = config_secrets.protect_config(path, data, skip=pending, servers=False)
    if project_root is not None:
        # 仅确认本次明确编辑的区域，保留但不授权其他媒体连接。
        # 先记录授权：信任库写入失败时不改变现有配置。
        try:
            config_trust.remember_sections(
                trust_path, project_root, before, data, trusted_sections,
                pending_providers=pending,
            )
        except (OSError, ValueError) as exc:
            raise _cfg.ConfigError(f"无法记录项目配置信任：{exc}") from exc
    _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return path


def _plaintext_secret_fields(data: dict[str, Any]) -> list[str]:
    """Names (not values) of plaintext credentials that would land on disk."""
    found: list[str] = []

    def plain(value: Any, *, api_key: bool = False, header: bool = False) -> bool:
        if not isinstance(value, str):
            return False
        text = value.strip()
        if not text or text.lower() in {"local", "none"} or config_secrets.sealed(text):
            return False
        if header:
            text = re.sub(r"^(?:bearer|basic) +", "", text, flags=re.I)
        return (_key_reference(text) if api_key else _ENV_VAR_PATTERN.fullmatch(text)) is None

    rows = data.get("providers")
    for index, item in enumerate(rows if isinstance(rows, list) else []):
        if not isinstance(item, dict):
            continue
        if plain(item.get("api_key"), api_key=True):
            found.append(f"providers[{index}].api_key")
        headers = item.get("headers")
        if isinstance(headers, dict):
            for name, value in headers.items():
                if _SECRET_HEADER.search(str(name)) and plain(value, header=True):
                    found.append(f"providers[{index}].headers.{name}")
        pending = [(item.get("params"), f"providers[{index}].params")]
        seen: set[int] = set()
        while pending:
            node, prefix = pending.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, list):
                pending.extend((v, f"{prefix}[{i}]") for i, v in enumerate(node))
            if isinstance(node, dict):
                for key, child in node.items():
                    if key == "extra_headers" and isinstance(child, dict):
                        for header, value in child.items():
                            if plain(value, header=True) and (_SECRET_HEADER.search(str(header)) or is_credential(str(header))):
                                found.append(f"{prefix}.extra_headers.{header}")
                    if isinstance(child, (dict, list)):
                        pending.append((child, f"{prefix}.{key}"))
    image = data.get("image_generation")
    if isinstance(image, dict):
        if plain(image.get("api_key")):
            found.append("image_generation.api_key")
        comfy = image.get("comfyui")
        if isinstance(comfy, dict) and plain(comfy.get("auth_password")):
            found.append("image_generation.comfyui.auth_password")
    video = data.get("video_generation")
    if isinstance(video, dict) and plain(video.get("auth_password")):
        found.append("video_generation.auth_password")
    # MCP 定义：env / headers 里的明文凭据同样会随仓库外带（2026-11-17 审计
    # P0-1）。键名凭 `is_credential` 判定；无凭据字样的值再用 secret_guard 的
    # 形态规则兜一层（sk-/AKIA/PEM 等认得出前缀的串不落到明文）。
    servers = data.get("mcp_servers")
    for server_name, item in (servers or {}).items() if isinstance(servers, dict) else ():
        if not isinstance(item, dict):
            continue
        for section in ("headers", "env"):
            values = item.get(section)
            if not isinstance(values, dict):
                continue
            for key, value in values.items():
                if not plain(value, header=section == "headers"):
                    continue
                if is_credential(str(key)) or _SECRET_HEADER.search(str(key)) or redact(str(value))[1] > 0:
                    found.append(f"mcp_servers.{server_name}.{section}.{key}")
    return found


def _guard_secret_write(path: Path, data: dict[str, Any], *, pattern: str = git_exclude.PATTERN) -> None:
    """Keep secrets out of tracked files and make new configs git-ignored."""
    from .config import ConfigError

    try:
        repository = git_exclude.repo_root(path)
    except OSError:
        repository = None
    if repository is None:
        return
    secrets = _plaintext_secret_fields(data)
    tracked = git_exclude.is_tracked(repository, path)
    ignored = False if tracked else git_exclude.ensure_ignored(path, pattern=pattern, root=repository, tracked=False)
    if secrets and not ignored:
        where = "已被 Git 跟踪" if tracked else "无法被 Git 忽略"
        raise ConfigError(
            f"{path.name} {where}，拒绝写入明文密钥（{', '.join(secrets)}）。"
            "请改用 \"${ENV_VAR}\" 引用环境变量，或把该文件从版本库移除并加入忽略规则。"
        )
