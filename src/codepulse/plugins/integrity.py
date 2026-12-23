"""Bind local plugin approval to the complete installed tree."""
from __future__ import annotations

import hashlib
from pathlib import Path
import stat
from urllib.parse import urlsplit

from codepulse.safe_paths import is_link
from .manifest import PluginManifestError

MAX_EXTRACTED_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2_000


def require_https(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or "\\" in url or any(c.isspace() for c in url)):
        raise ValueError("插件与市场地址必须是无凭据的 HTTPS URL")
    return url


def fingerprint(root: Path) -> str:
    """Hash names, types and bounded file contents in deterministic order."""
    if is_link(root) or not root.is_dir():
        raise PluginManifestError("插件目录无效或包含符号链接")
    digest = hashlib.sha256()
    todo = [root]
    count = size = 0
    while todo:
        directory = todo.pop()
        if is_link(directory):
            raise PluginManifestError("插件目录不允许符号链接或重解析点")
        for entry in sorted(directory.iterdir(), key=lambda p: p.name):
            count += 1
            if count > MAX_ARCHIVE_ENTRIES:
                raise PluginManifestError("插件目录条目超过上限")
            if is_link(entry):
                raise PluginManifestError(f"插件目录不允许符号链接或重解析点：{entry.name}")
            info = entry.lstat()
            name = entry.relative_to(root).as_posix().encode("utf-8")
            digest.update(len(name).to_bytes(4, "big") + name)
            if stat.S_ISDIR(info.st_mode):
                digest.update(b"D")
                todo.append(entry)
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PluginManifestError(f"插件只能包含独立的普通文件：{entry.name}")
            size += info.st_size
            if size > MAX_EXTRACTED_BYTES:
                raise PluginManifestError("插件内容超过大小上限")
            digest.update(b"F" + info.st_size.to_bytes(8, "big"))
            with entry.open("rb") as handle:
                remaining = info.st_size
                while remaining:
                    chunk = handle.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise PluginManifestError("校验期间插件文件发生变化")
                    digest.update(chunk)
                    remaining -= len(chunk)
                if handle.read(1):
                    raise PluginManifestError("校验期间插件文件发生变化")
    return digest.hexdigest()
