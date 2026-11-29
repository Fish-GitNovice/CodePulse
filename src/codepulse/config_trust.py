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
import tempfile
from pathlib import Path
from typing import Any

import yaml

from . import userdirs

DEFAULT_FILENAME = "config_trust.yaml"
ROUTING_SECTIONS = frozenset({"providers", "image_generation", "video_generation"})
TrustRecord = str | dict[str, str]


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
        }
    video = data.get("video_generation")
    if isinstance(video, dict):
        payload["video_generation"] = {"base_url": video.get("base_url")}
    return payload


def fingerprint(data: Any, section: str | None = None) -> str:
    payload = routing_payload(data)
    if section is not None:
        if section not in ROUTING_SECTIONS:
            raise ValueError("未知路由配置区域")
        payload = {section: payload.get(section)}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_trust(path: str | Path | None = None) -> dict[str, TrustRecord]:
    target = Path(path) if path is not None else default_path()
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(root): value if isinstance(value, str) else {
        section: digest for section, digest in value.items()
        if section in ROUTING_SECTIONS and isinstance(digest, str)
    } for root, value in data.items() if isinstance(value, (str, dict))}


def is_trusted(trust: dict[str, TrustRecord], project_root: str | Path, value: str) -> bool:
    return trust.get(str(Path(project_root).resolve())) == value


def trusted_sections(trust, project_root, data) -> set[str]:
    record = trust.get(str(Path(project_root).resolve()))
    if isinstance(record, str):
        return set(ROUTING_SECTIONS) if record == fingerprint(data) else set()
    if not isinstance(record, dict):
        return set()
    return {section for section in ROUTING_SECTIONS
            if record.get(section) == fingerprint(data, section)}


def remember_sections(path, project_root, before, after, sections) -> None:
    """局部保存只确认指定区域；仅迁移仍匹配保存前快照的旧授权。"""
    sections = set(sections)
    if not sections <= ROUTING_SECTIONS:
        raise ValueError("未知路由配置区域")
    target = Path(path) if path is not None else default_path()
    trust = load_trust(target)
    approved = trusted_sections(trust, project_root, before)
    record = {section: fingerprint(before, section) for section in approved}
    record.update({section: fingerprint(after, section) for section in sections})
    trust[str(Path(project_root).resolve())] = record
    _write_trust(target, trust)


def remember_trust(path: str | Path | None, project_root: str | Path, value: str) -> None:
    target = Path(path) if path is not None else default_path()
    trust = load_trust(target)
    trust[str(Path(project_root).resolve())] = value
    _write_trust(target, trust)


def _write_trust(target, trust) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix="config-trust-", suffix=".tmp",
                                         delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(yaml.safe_dump(trust, allow_unicode=True, sort_keys=True))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def forget_project(path: str | Path | None, project_root: str | Path) -> None:
    target = Path(path) if path is not None else default_path()
    trust = load_trust(target)
    if trust.pop(str(Path(project_root).resolve()), None) is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                             prefix="config-trust-", suffix=".tmp",
                                             delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(yaml.safe_dump(trust, allow_unicode=True, sort_keys=True))
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def sanitize(data: Any, *, approved=()) -> tuple[Any, list[str]]:
    """Drop untrusted routing fields and return a human-readable field list.

    The input mapping is copied; callers keep using their parsed snapshot.
    """
    if not isinstance(data, dict):
        return data, []
    result = copy.deepcopy(data)
    dropped: list[str] = []
    rows = result.get("providers") if "providers" not in approved else None
    if isinstance(rows, list):
        for index, item in enumerate(rows):
            if not isinstance(item, dict):
                continue
            if "base_url" in item:
                item.pop("base_url", None)
                dropped.append(f"providers[{index}].base_url")
            if "headers" in item:
                item.pop("headers", None)
                dropped.append(f"providers[{index}].headers")
    image = result.get("image_generation") if "image_generation" not in approved else None
    if isinstance(image, dict):
        if "base_url" in image:
            image.pop("base_url", None)
            dropped.append("image_generation.base_url")
        comfyui = image.get("comfyui")
        if isinstance(comfyui, dict) and "base_url" in comfyui:
            comfyui.pop("base_url", None)
            dropped.append("image_generation.comfyui.base_url")
    video = result.get("video_generation") if "video_generation" not in approved else None
    if isinstance(video, dict) and "base_url" in video:
        video.pop("base_url", None)
        dropped.append("video_generation.base_url")
    return result, dropped
