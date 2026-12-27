"""At-rest configuration secrets. Only open fields after the routing trust gate.

The sealed value is portable across edits to non-routing settings, but not to
another configuration file or connection. The wrapping key lives in the
per-user CodePulse directory, never in the project.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

from . import userdirs
from .secret_guard import register_secret

_PREFIX = "cpvault:v1:"


def sealed(value: object) -> bool:
    return isinstance(value, str) and value.startswith(_PREFIX)


def _vault():
    from .account.crypto import AccountKeyring

    return AccountKeyring(userdirs.path("config-vault"))


def _metadata(path: Path, row: dict[str, Any], field: str, server: str = "") -> dict[str, str]:
    route = ("type", "command", "args", "url") if server else ("name", "use", "base_url", "protocol")
    binding = [os.path.normcase(str(Path(path).resolve())), server, [row.get(k) for k in route]]
    return {"purpose": "config-v1", "resource": json.dumps(binding, ensure_ascii=True), "field_path": field}


def _open(value: str, metadata: dict[str, str]) -> str:
    from .account.crypto import SEALED_MARK, SUITE
    from .config import ConfigError

    try:
        raw = json.loads(base64.b64decode(value[len(_PREFIX) :], validate=True))
        if not isinstance(raw, dict) or raw.get(SEALED_MARK) != SUITE:
            raise ValueError
        return _vault().unseal_text(raw, **metadata)
    except Exception:
        raise ConfigError("无法解锁配置凭据，请检查系统密钥库、配置位置和连接地址，或重新输入密钥。") from None


def _seal(value: str, metadata: dict[str, str]) -> str:
    from .config import ConfigError

    try:
        blob = _vault().seal_text(value, **metadata)
        result = _PREFIX + base64.b64encode(json.dumps(blob).encode()).decode("ascii")
        if _open(result, metadata) != value:
            raise ValueError
        return result
    except Exception:
        raise ConfigError("系统密钥库无法保存或回读凭据。未回退到明文，请使用环境变量引用。") from None


def _transform(path: Path, row: dict[str, Any], *, server: str = "", protect: bool) -> dict[str, Any]:
    from .config import _plaintext_secret_fields

    # Copy only modified maps. Never expand a vault entry in the raw YAML cache.
    result = dict(row)
    sample = {"mcp_servers": {server: row}} if server else {"providers": [row]}
    prefix = f"mcp_servers.{server}." if server else "providers[0]."
    sensitive = set(_plaintext_secret_fields(sample)) if protect else set()

    def transform(value: Any, field: str) -> Any:
        if not isinstance(value, str):
            return value
        if sealed(value):
            plain = _open(value, _metadata(path, row, field, server))
            if protect:
                return value
            register_secret(plain)
            return plain
        if protect and prefix + field in sensitive:
            return _seal(value, _metadata(path, row, field, server))
        return value

    def params(value: Any, field: str) -> Any:
        if isinstance(value, list):
            return [params(v, f"{field}[{i}]") for i, v in enumerate(value)]
        if isinstance(value, dict):
            if field.endswith(".extra_headers"):
                return {k: transform(v, f"{field}.{k}") for k, v in value.items()}
            return {k: params(v, f"{field}.{k}") for k, v in value.items()}
        return value

    if not server:
        if "api_key" in row:
            result["api_key"] = transform(row["api_key"], "api_key")
        if "params" in row:
            result["params"] = params(row["params"], "params")
    for section in ("headers", "env") if server else ("headers",):
        values = row.get(section)
        if isinstance(values, dict):
            result[section] = {k: transform(v, f"{section}.{k}") for k, v in values.items()}
    return result


def open_provider(path: Path, row: dict[str, Any]) -> dict[str, Any]:
    return _transform(path, row, protect=False)


def open_server(path: Path, name: str, row: dict[str, Any]) -> dict[str, Any]:
    return _transform(path, row, server=name, protect=False)


def protect_config(
    path: Path, data: dict[str, Any], *, skip: set[int] | None = None, providers: bool = True, servers: bool = True
) -> dict[str, Any]:
    result = dict(data)
    rows = data.get("providers")
    if providers and isinstance(rows, list):
        result["providers"] = [
            _transform(path, row, protect=True) if isinstance(row, dict) and not (skip and i in skip) else row
            for i, row in enumerate(rows)
        ]
    entries = data.get("mcp_servers")
    if servers and isinstance(entries, dict):
        result["mcp_servers"] = {
            name: _transform(path, row, server=name, protect=True)
            if isinstance(name, str) and name and isinstance(row, dict)
            else row
            for name, row in entries.items()
        }
    return result


def migrate(path: Path) -> bool:
    """Explicit, idempotent, locked migration. Never migrate as a side effect of reading."""
    import yaml
    from . import config, config_trust
    from .mutations import file_lock

    with file_lock(path):
        version = config.config_version(path)
        data = config._read_config_mapping(path)
        if not isinstance(data, dict):
            raise config.ConfigError("配置需要为键值映射。")
        secured = protect_config(path, data)
        if config._plaintext_secret_fields(secured):
            raise config.ConfigError("配置中还有未支持的敏感字段，请先改用环境变量引用。")
        if secured == data:
            return False
        if config._config_project_root(path, None) and config_trust.fingerprint(data) != config_trust.fingerprint(
            secured
        ):
            raise config.ConfigError("迁移会改变项目路由信任，请在模型设置中复核后保存。")
        if path.name == ".codepulse.yaml":
            config._guard_secret_write(path, secured, pattern=path.name)
        else:
            config._guard_secret_write(path, secured)
        if config.config_version(path) != version:
            raise config.ConfigChangedError("迁移期间配置已改变，请重试。")
        output = yaml.safe_dump(secured, allow_unicode=True, sort_keys=False)
        if yaml.safe_load(output) != secured:
            raise config.ConfigError("序列化校验未通过，未更改配置。")
        config._atomic_write_text(path, output)
        return True
