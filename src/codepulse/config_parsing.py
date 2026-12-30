"""Provider configuration schema parsing, env expansion, and validation."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Literal
from urllib.parse import urlsplit

from . import config_secrets
from .child_env import ENV_REF_PATTERN
from .config_models import Config, ConfigError, ProviderConfig
from .config_persistence import _key_reference, _register_credential_value
from .provider_catalog import (
    CAP_THINKING,
    ProviderPreset,
    is_loopback_url,
    provider_keys,
    resolve_capabilities,
    resolve_model,
    resolve_provider,
)
from .reasoning import REASONING_LEVELS
from .secret_guard import register_secret

_PROTOCOLS = ("anthropic", "openai", "openai-compat")
_ENV_VAR_PATTERN = ENV_REF_PATTERN

_WARNED_PLAINTEXT_KEYS: set[tuple[int, str]] = set()
_PLAINTEXT_WARN_LOCK = threading.Lock()


def _expand_api_key(
    value: object,
    index: int,
    *,
    warn_plaintext: bool = True,
    warnings_out: list[str] | None = None,
) -> str:
    """解析 api_key 中的 ${ENV_VAR}，并拒绝未解析的变量。"""
    raw = str(value).strip()
    match = _key_reference(raw)
    if match:
        env_name = match.group(1)
        resolved = os.environ.get(env_name, "").strip()
        if not resolved:
            raise ConfigError(
                f"providers[{index}].api_key 引用的环境变量 {env_name} 未设置"
            )
        register_secret(resolved)
        return resolved
    if warn_plaintext:
        msg = (
            f"providers[{index}].api_key 是明文密钥，"
            '建议改为 "${ENV_VAR}" 引用环境变量，避免密钥随配置文件泄露'
        )
        dedup_key = (index, hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12])
        should_print = False
        with _PLAINTEXT_WARN_LOCK:
            if dedup_key not in _WARNED_PLAINTEXT_KEYS:
                _WARNED_PLAINTEXT_KEYS.add(dedup_key)
                should_print = True
        if should_print:
            print(f"[config] warning: {msg}", file=sys.stderr)
        if warnings_out is not None:
            warnings_out.append(msg)
    register_secret(raw)
    return raw


def _expand_env_refs(value: str, where: str) -> str:
    """把字符串里所有 ``${VAR}`` 替换成环境变量值；未设置的变量报错。"""
    sensitive = any(
        word in where.lower()
        for word in ("authorization", "api-key", "apikey", "token", "secret", "key")
    )

    def replace_match(match: re.Match[str]) -> str:
        name = match.group(1)
        resolved = os.environ.get(name, "").strip()
        if not resolved:
            raise ConfigError(f"{where} 引用的环境变量 {name} 未设置")
        if sensitive:
            register_secret(resolved)
        return resolved

    return _ENV_VAR_PATTERN.sub(replace_match, value)


def _optional_number(
    item: dict[str, Any], key: str, index: int, *, low: float, high: float, low_exclusive: bool = False
) -> float | None:
    """解析可选浮点字段并做区间校验；未写返回 None（表示"用模型接口默认"）。"""
    raw = item.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ConfigError(f"providers[{index}].{key} 必须是数字")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"providers[{index}].{key} 必须是数字") from exc
    in_range = (low < value <= high) if low_exclusive else (low <= value <= high)
    if not in_range:
        bound = f"({low}, {high}]" if low_exclusive else f"{low} ~ {high}"
        raise ConfigError(f"providers[{index}].{key} 必须在 {bound} 之间，当前为 {value}")
    return value


def _optional_int(item: dict[str, Any], key: str, index: int, *, minimum: int) -> int | None:
    """解析可选整数字段；bool 与浮点一律拒绝（1.5 次重试没有意义）。"""
    raw = item.get(key)
    if raw is None:
        return None
    if isinstance(raw, (bool, float)):
        raise ConfigError(f"providers[{index}].{key} 必须是整数")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"providers[{index}].{key} 必须是整数") from exc
    if value < minimum:
        raise ConfigError(f"providers[{index}].{key} 不能小于 {minimum}")
    return value


def _string_map(item: dict[str, Any], key: str, index: int) -> dict[str, str]:
    """解析字符串键值对字段（headers），值支持 ${ENV} 引用。"""
    raw = item.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
    ):
        raise ConfigError(f"providers[{index}].{key} 必须是字符串键值对")
    expanded: dict[str, str] = {}
    for k, v in raw.items():
        resolved = _expand_env_refs(v, f"providers[{index}].{key}.{k}")
        _register_credential_value(k, resolved)
        expanded[k] = resolved
    return expanded


def _reasoning_efforts(raw: object, index: int) -> tuple[str, ...]:
    """解析用户声明的推理档位；空列表/未写都表示"按模型自动识别"。"""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ConfigError(f"providers[{index}].reasoning_efforts 必须是档位名列表")
    levels: list[str] = []
    for value in raw:
        name = str(value).strip().lower()
        if name not in REASONING_LEVELS:
            raise ConfigError(
                f"providers[{index}].reasoning_efforts 含未知档位 {value!r}；"
                f"可用：{', '.join(REASONING_LEVELS)}"
            )
        if name not in levels:
            levels.append(name)
    return tuple(level for level in REASONING_LEVELS if level in levels)


def _reasoning_dialect(raw: object, index: int, protocol: str) -> Literal["", "effort", "budget"]:
    """解析推理方言兜底（"" / "effort" / "budget"）；"auto" 归一为空串。"""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ConfigError(f"providers[{index}].reasoning_dialect 必须是字符串（auto / effort / budget）")
    name = raw.strip().lower()
    if name in ("", "auto"):
        return ""
    if name == "effort":
        return "effort"
    if name == "budget":
        if protocol != "openai-compat":
            raise ConfigError(f"providers[{index}].reasoning_dialect=budget 仅适用于 openai-compat")
        return "budget"
    raise ConfigError(
        f"providers[{index}].reasoning_dialect 含未知方言 {raw!r}；可用：auto, effort, budget"
    )


def _reasoning_effort_map(raw: object, index: int) -> dict[str, str]:
    """解析 UI 档位到 API effort 值的显式映射（如 {max: xhigh}）。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"providers[{index}].reasoning_effort_map 必须是键值映射")
    mapped: dict[str, str] = {}
    for raw_level, raw_api in raw.items():
        level = str(raw_level).strip().lower()
        if level not in REASONING_LEVELS:
            raise ConfigError(
                f"providers[{index}].reasoning_effort_map 含未知档位 {raw_level!r}；"
                f"可用：{', '.join(REASONING_LEVELS)}"
            )
        if not isinstance(raw_api, str) or not raw_api.strip():
            raise ConfigError(f"providers[{index}].reasoning_effort_map.{raw_level} 必须是非空字符串")
        mapped[level] = raw_api.strip().lower()
    return mapped


def _params_map(item: dict[str, Any], index: int) -> dict[str, Any]:
    """附加请求体参数：不做 ${ENV} 展开（它们是模型参数，不是密钥），原样透传。"""
    raw = item.get("params")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"providers[{index}].params 必须是键值映射")
    return dict(raw)


def _parse_positive_int_field(item: dict[str, Any], key: str, index: int) -> int | None:
    raw = item.get(key)
    if raw is None:
        return None
    if isinstance(raw, (bool, float)):
        raise ConfigError(f"providers[{index}].{key} 必须是正整数")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"providers[{index}].{key} 必须是整数") from exc
    if value <= 0:
        raise ConfigError(f"providers[{index}].{key} 必须是正整数")
    return value


def _valid_provider_base_url(value: str) -> bool:
    """Validate provider base_url: http(s) only, no userinfo or control characters."""
    if not isinstance(value, str) or not value.strip():
        return False
    if any(ord(char) < 32 or char.isspace() for char in value.strip()):
        return False
    try:
        parsed = urlsplit(value.strip())
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and "@" not in parsed.netloc
            and (parsed.port is None or 1 <= parsed.port <= 65535)
        )
    except (TypeError, ValueError):
        return False


def _resolve_provider_identity(
    item: dict[str, Any], i: int, warnings: list[str]
) -> tuple[ProviderPreset | None, str, str, str]:
    use = item.get("use")
    preset: ProviderPreset | None = None
    if use is not None and str(use).strip():
        preset = resolve_provider(str(use))
        if preset is None:
            raise ConfigError(
                f"providers[{i}].use 未知的内置 provider {use!r}；"
                f"可用：{', '.join(provider_keys())}"
            )
    raw_protocol = item.get("protocol")
    if raw_protocol is None or not str(raw_protocol).strip():
        if preset is None:
            raise ConfigError(
                f"providers[{i}].protocol 不能为空"
                "（或写 `use: <内置 provider>` 让目录补齐）"
            )
        raw_protocol = preset.protocol
    protocol = str(raw_protocol).strip().lower()
    if protocol not in _PROTOCOLS:
        raise ConfigError(
            f"providers[{i}].protocol 必须是 {' / '.join(_PROTOCOLS)} 之一，"
            f"当前为 {raw_protocol!r}"
        )
    raw_name = item.get("name")
    if raw_name is None or not str(raw_name).strip():
        if preset is None:
            raise ConfigError(f"providers[{i}].name 不能为空")
        raw_name = preset.key
    raw_base_peek = item.get("base_url")
    has_explicit_base = raw_base_peek is not None and bool(str(raw_base_peek).strip())
    if preset is None and not has_explicit_base:
        inferred = resolve_provider(str(raw_name).strip())
        if inferred is not None and inferred.protocol == protocol and inferred.base_url:
            preset = inferred
            warn_msg = (
                f"providers[{i}] 仅写了 name: {inferred.key} 而未写 use: {inferred.key}，"
                f"已自动匹配内置端点（{inferred.base_url}），建议改写为 use: {inferred.key}"
            )
            print(f"[config] warning: {warn_msg}", file=sys.stderr)
            warnings.append(warn_msg)
    raw_model = item.get("model")
    if raw_model is None or not str(raw_model).strip():
        raise ConfigError(f"providers[{i}].model 不能为空")
    return preset, protocol, str(raw_name), str(raw_model).strip()


def _resolve_provider_api_key(
    item: dict[str, Any],
    i: int,
    *,
    preset: ProviderPreset | None,
    sealed_key: bool,
    warnings: list[str],
) -> tuple[str, bool]:
    raw_key = item.get("api_key")
    key_from_preset = False
    key_is_placeholder = False
    if raw_key is None or not str(raw_key).strip():
        if preset is None:
            raise ConfigError(f"providers[{i}].api_key 不能为空")
        if preset.api_key_required:
            raw_key = "${" + preset.api_key_env + "}"
            key_from_preset = True
        else:
            raw_key = "local"
            key_is_placeholder = True
    try:
        api_key = _expand_api_key(
            raw_key, i, warn_plaintext=not (key_is_placeholder or sealed_key), warnings_out=warnings,
        )
    except ConfigError as exc:
        if key_from_preset and preset is not None:
            raise ConfigError(
                f"{exc}\n提示：providers[{i}] 用了内置 provider {preset.key!r}，"
                f"密钥默认从环境变量 {preset.api_key_env} 读取；也可显式写 api_key 覆盖。"
            ) from exc
        raise
    return api_key, key_is_placeholder


def _resolve_provider_endpoint_and_options(
    item: dict[str, Any],
    i: int,
    *,
    preset: ProviderPreset | None,
    protocol: str,
    raw_name: str,
    model: str,
    api_key: str,
    key_is_placeholder: bool,
    warnings: list[str],
) -> tuple[str | None, frozenset[str], bool | None, bool, Literal["auto", "ephemeral"], bool]:
    raw_base = item.get("base_url")
    base_url = (
        str(raw_base).strip()
        if raw_base is not None and str(raw_base).strip()
        else (preset.base_url if preset is not None else None)
    )
    if base_url is not None and not _valid_provider_base_url(base_url):
        raise ConfigError(f"providers[{i}].base_url 必须是不含账号密码和控制字符的 http(s) 地址")
    if protocol == "openai-compat" and preset is None and base_url is None:
        warn_msg = (
            f"providers[{i}]（{raw_name}）使用 openai-compat 协议但未配置 base_url，"
            "请求将默认发往 api.openai.com；如使用第三方或中转服务请补充 base_url"
        )
        print(f"[config] warning: {warn_msg}", file=sys.stderr)
        warnings.append(warn_msg)
    requires_key = (
        preset.api_key_required if preset is not None else not is_loopback_url(base_url or "")
    )
    if not key_is_placeholder and requires_key and api_key != "local" and len(api_key) < 12:
        warn_msg = (
            f"providers[{i}].api_key 长度仅 {len(api_key)} 字符，疑似无效或占位密钥，"
            "请检查是否填写完整"
        )
        print(f"[config] warning: {warn_msg}", file=sys.stderr)
        warnings.append(warn_msg)

    try:
        capabilities = resolve_capabilities(
            protocol,
            provider=preset.key if preset is not None else "",
            model=model,
            explicit=item.get("capabilities"),
        )
    except ValueError as exc:
        raise ConfigError(f"providers[{i}].{exc}") from exc

    thinking = item.get("thinking")
    if thinking is not None and not isinstance(thinking, bool):
        raise ConfigError(f"providers[{i}].thinking 必须是 true、false 或 null")
    if thinking and CAP_THINKING not in capabilities:
        print(
            f"[config] warning: providers[{i}].thinking 已忽略——"
            f"协议 {protocol} 的能力声明里没有 thinking",
            file=sys.stderr,
        )
        thinking = None

    strict_tools = item.get("strict_tools", False)
    if not isinstance(strict_tools, bool):
        raise ConfigError(f"providers[{i}].strict_tools 必须是 true 或 false")
    raw_prompt_cache = item.get("prompt_cache", "auto")
    if raw_prompt_cache not in ("auto", "ephemeral"):
        raise ConfigError(f"providers[{i}].prompt_cache 必须是 auto 或 ephemeral")
    prompt_cache: Literal["auto", "ephemeral"] = raw_prompt_cache
    if prompt_cache == "ephemeral" and protocol != "openai-compat":
        raise ConfigError(f"providers[{i}].prompt_cache=ephemeral 仅适用于 openai-compat")
    use_custom_protocol = item.get("use_custom_protocol", False)
    if not isinstance(use_custom_protocol, bool):
        raise ConfigError(f"providers[{i}].use_custom_protocol 必须是 true 或 false")
    return base_url, capabilities, thinking, strict_tools, prompt_cache, use_custom_protocol


def _parse_provider_entry(
    raw_item: Any,
    i: int,
    *,
    untrusted_indices: set[int] | frozenset[int],
    config_path: Path | None,
    warnings: list[str],
) -> ProviderConfig:
    if not isinstance(raw_item, dict):
        raise ConfigError(f"providers[{i}] 应该是键值对")
    item = raw_item
    raw_purpose = item.get("purpose", "chat")
    if raw_purpose == "chat":
        purpose: Literal["chat", "image"] = "chat"
    elif raw_purpose == "image":
        purpose = "image"
    else:
        raise ConfigError(f"providers[{i}].purpose 必须是 chat 或 image")
    for field_name in ("connection_id", "display_name", "model_label"):
        if item.get(field_name) is not None and not isinstance(item[field_name], str):
            raise ConfigError(f"providers[{i}].{field_name} 必须是文字")

    if i in untrusted_indices:
        name = str(item.get("name") or item.get("use") or "").strip()
        model = str(item.get("model") or "").strip()
        if not name or not model:
            raise ConfigError(f"providers[{i}] 缺少模型名称或标识")
        return ProviderConfig(
            name, "unconfigured", "", model, untrusted=True, purpose=purpose,
            connection_id=item.get("connection_id") or "", display_name=item.get("display_name") or "",
            model_label=item.get("model_label") or "",
        )

    sealed_key = config_secrets.sealed(item.get("api_key"))
    if config_path is not None:
        item = config_secrets.open_provider(config_path, item)
    elif sealed_key:
        raise ConfigError("读取受保护的凭据需要原配置路径。")

    preset, protocol, raw_name, model = _resolve_provider_identity(item, i, warnings)
    api_key, key_is_placeholder = _resolve_provider_api_key(
        item, i, preset=preset, sealed_key=sealed_key, warnings=warnings,
    )
    model_preset = resolve_model(preset.key, model) if preset is not None else None
    max_output_tokens = _parse_positive_int_field(item, "max_output_tokens", i)
    if max_output_tokens is None and model_preset is not None:
        max_output_tokens = model_preset.max_output_tokens
    context_window = _parse_positive_int_field(item, "context_window", i)
    if context_window is None and model_preset is not None:
        context_window = model_preset.context_window

    base_url, capabilities, thinking, strict_tools, prompt_cache, use_custom_protocol = (
        _resolve_provider_endpoint_and_options(
            item, i, preset=preset, protocol=protocol, raw_name=raw_name, model=model,
            api_key=api_key, key_is_placeholder=key_is_placeholder, warnings=warnings,
        )
    )
    return ProviderConfig(
        name=raw_name,
        protocol=protocol,  # type: ignore[arg-type]
        api_key=api_key,
        model=model,
        base_url=base_url,
        thinking=thinking,
        max_output_tokens=max_output_tokens,
        context_window=context_window,
        provider=preset.key if preset is not None else "",
        capabilities=capabilities,
        temperature=_optional_number(item, "temperature", i, low=0.0, high=2.0),
        top_p=_optional_number(item, "top_p", i, low=0.0, high=1.0),
        timeout=_optional_number(item, "timeout", i, low=0.0, high=86_400.0, low_exclusive=True),
        max_retries=_optional_int(item, "max_retries", i, minimum=0),
        headers=_string_map(item, "headers", i),
        params=_params_map(item, i),
        capabilities_explicit=item.get("capabilities") is not None,
        connection_id=str(item.get("connection_id", "") or "").strip(),
        display_name=str(item.get("display_name", "") or "").strip(),
        model_label=str(item.get("model_label", "") or "").strip(),
        summary_model=str(item.get("summary_model", "") or "").strip(),
        strict_tools=strict_tools,
        prompt_cache=prompt_cache,
        use_custom_protocol=use_custom_protocol,
        reasoning_efforts=_reasoning_efforts(item.get("reasoning_efforts"), i),
        reasoning_dialect=_reasoning_dialect(item.get("reasoning_dialect"), i, protocol),
        reasoning_effort_map=_reasoning_effort_map(item.get("reasoning_effort_map"), i),
        purpose=purpose,
    )


def _config_from_mapping(
    data: Any,
    *,
    untrusted_indices: set[int] | frozenset[int] = frozenset(),
    config_path: Path | None = None,
) -> Config:
    if not isinstance(data, dict) or "providers" not in data:
        raise ConfigError("配置缺少顶层 providers 列表")

    raw_list = data["providers"]
    if not isinstance(raw_list, list) or not raw_list:
        raise ConfigError("providers 列表不能为空")

    warnings: list[str] = []
    providers = [
        _parse_provider_entry(
            item, i, untrusted_indices=untrusted_indices, config_path=config_path, warnings=warnings,
        )
        for i, item in enumerate(raw_list)
    ]
    background = data.get("enableSubAgentBackground")
    if background is not None and not isinstance(background, bool):
        raise ConfigError("enableSubAgentBackground 必须是 true 或 false")
    features = data.get("features", {})
    if not isinstance(features, dict) or not isinstance(features.get("coordinatorMode", False), bool):
        raise ConfigError("features.coordinatorMode 必须是 true 或 false")
    return Config(
        providers=providers,
        image_providers=list(providers),
        enable_subagent_background=background,
        coordinator_mode=features.get("coordinatorMode", False),
        warnings=tuple(warnings),
    )
