"""Fingerprint directly referenced local files without reading arbitrary paths."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .safe_paths import plain_child

MAX_SCRIPT_BYTES = 16 * 1024 * 1024


def script_hashes(base: Path, root: Path, tokens: list[str], *, strict: bool) -> dict[str, str]:
    hashes: dict[str, str] = {}
    remaining = MAX_SCRIPT_BYTES
    for token in tokens:
        if not token or token.startswith("-") or token in hashes or "://" in token:
            continue
        if token.replace("\\", "/").startswith("//"):
            # Even resolving a UNC path may initiate a network connection.
            if strict:
                raise ValueError("项目脚本不允许网络共享路径")
            continue
        path = Path(token)
        if path.drive and not path.is_absolute():
            continue
        if os.name == "nt" and any(char in token for char in '<>"|?*'):
            continue
        # Check the lexical boundary first. A command can refer to an external
        # interpreter, which is not a project asset and must not be opened here.
        candidate = Path(os.path.normpath(base / path))
        if not candidate.is_relative_to(root):
            continue
        try:
            target = plain_child(root, candidate.relative_to(root))
            if not target.is_file():
                continue
            size = target.stat().st_size
            if size > remaining:
                raise ValueError("项目脚本超过 16 MiB 校验上限")
            digest = hashlib.sha256()
            with target.open("rb") as stream:
                while chunk := stream.read(min(remaining + 1, 128 * 1024)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("项目脚本超过 16 MiB 校验上限")
                    digest.update(chunk)
            hashes[token] = digest.hexdigest()
        except (OSError, RuntimeError, ValueError) as exc:
            if strict:
                raise ValueError("无法安全校验项目脚本") from exc
            # Discovery must remain usable, but the execution check must fail.
            hashes[token] = "unverified"
    return hashes
