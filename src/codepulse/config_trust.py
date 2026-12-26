"""First-use trust for project-level routing in ``.codepulse/config.yaml``.

A project config travels with the repository.  Its ``base_url`` / ``headers``
(and the image/video endpoints) decide where API keys and prompts are sent, so
cloning an untrusted repository must not be enough to activate them.  We keep a
``project root -> routing fingerprint`` record in the *user* directory
(``~/.codepulse/config_trust.yaml``); project-local trust files would travel
with the repository and defeat the confirmation.

Only routing fields are fingerprinted.  Changing a model name or appearance
preference should not invalidate trust; changing an endpoint or a header must.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import yaml
from . import bounded_yaml
from .mutations import atomic_write, file_lock

from . import userdirs

DEFAULT_FILENAME = "config_trust.yaml"
ROUTING_SECTIONS = frozenset({"providers", "image_generation", "video_generation"})
TrustRecord = str | dict[str, str]
_ENV_REF_PATTERN = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)|%([A-Za-z_][A-Za-z0-9_]*)%"
)


def _env_refs(value: Any) -> list[str]:
    try:
        dumped = yaml.safe_dump(value, allow_unicode=True)
    except yaml.YAMLError:
        return []
    found = {
        next(g for g in groups if g)
        for groups in _ENV_REF_PATTERN.findall(dumped)
    }
    return sorted(found)


def default_path() -> Path:
    return userdirs.path(DEFAULT_FILENAME)


def routing_payload(data: Any) -> dict[str, Any]:
    """The subset that decides where data actually goes."""
    if not isinstance(data, dict):
        return {}
    providers = []
    rows = data.get("providers")
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict):
            continue
        headers = item.get("headers")
        providers.append({
            "name": item.get("name"),
            "use": item.get("use"),
            "protocol": item.get("protocol"),
            "base_url": item.get("base_url"),
            "headers": sorted((str(key), str(value))
                              for key, value in headers.items())
            if isinstance(headers, dict) else [],
            # 保留没有扩展参数的旧指纹。YAML 也能稳定表示非 JSON 标量。
            **({"params": yaml.safe_dump(item["params"], sort_keys=True)} if item.get("params") else {}),
            "env_refs": _env_refs(item),
        })
    payload: dict[str, Any] = {"providers": providers}
    image = data.get("image_generation")
    if isinstance(image, dict):
        comfyui = image.get("comfyui")
        payload["image_generation"] = {
            "provider": image.get("provider"),
            "base_url": image.get("base_url"),
            "backend": image.get("backend"),
            "comfyui_base_url": comfyui.get("base_url") if isinstance(comfyui, dict) else None,
            "env_refs": _env_refs(image),
        }
    video = data.get("video_generation")
    if isinstance(video, dict):
        payload["video_generation"] = {
            "base_url": video.get("base_url"),
            "env_refs": _env_refs(video),
        }
    return payload


def fingerprint(data: Any, section: str | None = None) -> str:
    payload = routing_payload(data)
    if section is not None:
        if section not in ROUTING_SECTIONS:
            raise ValueError("未知路由配置区域")
        payload = {section: payload.get(section)}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_PROVIDER_ENTRY_KEY_RE = re.compile(r"^(?:providers\[[0-9]+\]|provider:[0-9a-f]{16})$")


def _root_key(project_root: str | Path) -> str:
    return os.path.normcase(str(Path(project_root).resolve()))


def _lookup_record(trust: dict[str, TrustRecord], project_root: str | Path) -> TrustRecord | None:
    norm = _root_key(project_root)
    if norm in trust:
        return trust[norm]
    resolved = str(Path(project_root).resolve())
    if resolved in trust:
        return trust[resolved]
    for key, value in trust.items():
        try:
            if os.path.normcase(str(Path(key).resolve())) == norm or os.path.normcase(key) == norm:
                return value
        except (OSError, ValueError):
            if os.path.normcase(key) == norm:
                return value
    return None


def _drop_root_aliases(trust: dict[str, TrustRecord], project_root: str | Path) -> bool:
    norm = _root_key(project_root)
    removed = False
    for key in list(trust):
        try:
            same = os.path.normcase(str(Path(key).resolve())) == norm or os.path.normcase(key) == norm
        except (OSError, ValueError):
            same = os.path.normcase(key) == norm
        if same:
            trust.pop(key, None)
            removed = True
    return removed


def provider_entry_key(row: dict[str, Any]) -> str:
    """Stable logical key for one provider entry so reordering providers does not invalidate trust."""
    identity = {
        "name": row.get("name"),
        "use": row.get("use"),
        "protocol": row.get("protocol"),
        "base_url": row.get("base_url"),
    }
    digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return f"provider:{digest}"


def load_trust(path: str | Path | None = None, *, strict: bool = False) -> dict[str, TrustRecord]:
    target = Path(path) if path is not None else default_path()
    try:
        data = bounded_yaml.load(target)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        if strict:
            raise ValueError("路由信任记录不可读，已保留原文件") from exc
        return {}
    if not isinstance(data, dict) or any(
        not isinstance(root, str) or not isinstance(record, (str, dict))
        or (isinstance(record, dict) and any(
            not isinstance(key, str) or not isinstance(value, str)
            or (key not in ROUTING_SECTIONS and not _PROVIDER_ENTRY_KEY_RE.fullmatch(key))
            for key, value in record.items()
        ))
        for root, record in data.items()
    ):
        if strict:
            raise ValueError("路由信任记录损坏，已保留原文件")
        return {}
    return data


def is_trusted(trust: dict[str, TrustRecord], project_root: str | Path, value: str) -> bool:
    return _lookup_record(trust, project_root) == value


def trusted_sections(trust, project_root, data) -> set[str]:
    record = _lookup_record(trust, project_root)
    if isinstance(record, str):
        return set(ROUTING_SECTIONS) if record == fingerprint(data) else set()
    if not isinstance(record, dict):
        return set()
    return {section for section in ROUTING_SECTIONS
            if record.get(section) == fingerprint(data, section)}


def approved_provider_indices(trust, project_root, data) -> set[int]:
    """A reviewed connection can coexist with other, still-disabled project entries."""
    record = _lookup_record(trust, project_root)
    rows = data.get("providers") if isinstance(data, dict) else None
    if not isinstance(record, dict) or not isinstance(rows, list):
        return set()
    approved: set[int] = set()
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        expected = fingerprint({"providers": [row]}, "providers")
        logical_key = provider_entry_key(row)
        legacy_key = f"providers[{i}]"
        if record.get(logical_key) == expected or record.get(legacy_key) == expected:
            approved.add(i)
    return approved


def _trust_lock(target: Path):
    return file_lock(target)


def remember_sections(path, project_root, before, after, sections, *, pending_providers=()) -> None:
    """局部保存只确认指定区域；仅迁移仍匹配保存前快照的旧授权。"""
    sections = set(sections)
    if not sections <= ROUTING_SECTIONS:
        raise ValueError("未知路由配置区域")
    target = Path(path) if path is not None else default_path()
    with _trust_lock(target):
        trust = load_trust(target, strict=True)
        approved = trusted_sections(trust, project_root, before)
        record = {section: fingerprint(before, section) for section in approved}
        if "providers" not in sections:
            for i in approved_provider_indices(trust, project_root, before):
                row = before["providers"][i]
                record[provider_entry_key(row)] = fingerprint({"providers": [row]}, "providers")
        elif pending_providers:
            sections.discard("providers")
            record.pop("providers", None)
            for i, row in enumerate(after.get("providers", [])):
                if i not in pending_providers and isinstance(row, dict):
                    record[provider_entry_key(row)] = fingerprint({"providers": [row]}, "providers")
        record.update({section: fingerprint(after, section) for section in sections})
        _drop_root_aliases(trust, project_root)
        trust[_root_key(project_root)] = record
        _write_trust(target, trust)


def remember_trust(path: str | Path | None, project_root: str | Path, value: str) -> None:
    target = Path(path) if path is not None else default_path()
    with _trust_lock(target):
        trust = load_trust(target, strict=True)
        _drop_root_aliases(trust, project_root)
        trust[_root_key(project_root)] = value
        _write_trust(target, trust)


def _write_trust(target, trust) -> None:
    atomic_write(Path(target), bounded_yaml.dump(trust), mode=0o600)


def forget_project(path: str | Path | None, project_root: str | Path) -> None:
    target = Path(path) if path is not None else default_path()
    with _trust_lock(target):
        trust = load_trust(target, strict=True)
        if _drop_root_aliases(trust, project_root):
            _write_trust(target, trust)


def sanitize(data: Any, *, approved=(), approved_providers=()) -> tuple[Any, list[str]]:
    """Drop untrusted routing fields and return a human-readable field list.

    The input mapping is copied; callers keep using their parsed snapshot.
    """
    if not isinstance(data, dict):
        return data, []
    result = copy.deepcopy(data)
    dropped: list[str] = []

    def strip(block, prefix, keys):
        if isinstance(block, dict):
            for key in keys:
                if key in block:
                    block.pop(key)
                    dropped.append(f"{prefix}.{key}")

    rows = result.get("providers") if "providers" not in approved else None
    if isinstance(rows, list):
        for index, item in enumerate(rows):
            if not isinstance(item, dict) or index in approved_providers:
                continue
            if not item.get("name") and isinstance(item.get("use"), str):
                item["name"] = item["use"]
            strip(item, f"providers[{index}]", ("base_url", "headers", "params", "use", "protocol", "api_key"))
    image = result.get("image_generation") if "image_generation" not in approved else None
    if isinstance(image, dict):
        strip(image, "image_generation", ("base_url", "provider", "backend", "api_key"))
        strip(image.get("comfyui"), "image_generation.comfyui", ("base_url", "auth_user", "auth_password"))
    video = result.get("video_generation") if "video_generation" not in approved else None
    strip(video, "video_generation", ("base_url", "auth_user", "auth_password"))
    return result, dropped
