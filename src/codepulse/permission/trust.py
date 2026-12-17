"""User-owned approvals; repository files cannot carry their own trust."""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path
import tempfile
from typing import Any

import yaml
from filelock import FileLock

from .. import userdirs

DEFAULT_TRUST_PATH = userdirs.path("permission_trust.yaml")


def config_fingerprint(path: Path, raw: bytes) -> str:
    identity = os.path.normcase(str(path.resolve())).encode("utf-8")
    return hashlib.sha256(identity+b"\0"+raw).hexdigest()


def entry_key(kind: str, value: object) -> str:
    return hashlib.sha256(json.dumps([kind, value], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def directory_key(path: Path) -> str:
    return entry_key("directory", os.path.normcase(str(path.resolve())))


class PolicyTrust:
    def __init__(self, cwd: Path, user_dir: Path | str | None = None):
        self.root = os.path.normcase(str(cwd.resolve()))
        self.path = Path(user_dir) / "permission_trust.yaml" if user_dir is not None else DEFAULT_TRUST_PATH

    def _load(self, *, strict: bool = False) -> dict[str, Any]:
        try:
            data = yaml.safe_load(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("权限信任记录格式无效")
            return data
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError, yaml.YAMLError, ValueError) as exc:
            if strict:
                raise ValueError("无法读取权限信任记录，已保留原文件") from exc
            return {}

    def approvals(self) -> dict[str, Any]:
        root = self._load().get(self.root, {})
        return root if isinstance(root, dict) else {}

    def _file_lock(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.path) + ".lock", thread_local=False)

    def remember(self, scope: str, *, fingerprint: str | None = None, entries: Iterable[str] = ()) -> None:
        with self._file_lock():
            data = self._load(strict=True)
            root = data.setdefault(self.root, {})
            if not isinstance(root, dict):
                raise ValueError("权限信任记录格式无效")
            record = root.setdefault(scope, {})
            if not isinstance(record, dict):
                raise ValueError("权限信任记录格式无效")
            if fingerprint is not None:
                record["fingerprint"] = fingerprint
            approved = record.get("entries", [])
            if not isinstance(approved, list):
                raise ValueError("权限信任记录格式无效")
            record["entries"] = sorted(set(item for item in approved if isinstance(item, str)) | set(entries))
            self._write(data)

    def revoke(self, scope: str) -> None:
        with self._file_lock():
            data = self._load(strict=True)
            root = data.get(self.root, {})
            if isinstance(root, dict):
                root.pop(scope, None)
            self._write(data)

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix="permission-trust-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(yaml.safe_dump(data, allow_unicode=True, sort_keys=True))
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
