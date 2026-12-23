"""Boundary checks for directory trees copied from untrusted sources."""
from __future__ import annotations

from pathlib import Path
import stat


def is_link(path: Path) -> bool:
    """Treat all Windows reparse points, including junctions, as links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def plain_child(base: Path, relative: Path) -> Path:
    """Validate each component, including a dangling final link."""
    if relative.anchor or ".." in relative.parts or ":" in str(relative) or is_link(base):
        raise ValueError(f"不安全的目录或相对路径：{relative}")
    child = base
    for part in relative.parts:
        child /= part
        if is_link(child):
            raise ValueError(f"不允许符号链接或重解析点：{relative}")
    if not child.resolve().is_relative_to(base.resolve()):
        raise ValueError(f"路径越出目录：{relative}")
    return child
