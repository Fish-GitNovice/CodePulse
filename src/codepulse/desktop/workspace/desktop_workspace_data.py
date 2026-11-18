"""Bounded filesystem reads for the embedded workspace (run off the GUI thread)."""
from __future__ import annotations

import difflib
import os
from pathlib import Path
import threading

from PySide6.QtCore import QObject, QRunnable, Signal
from PySide6.QtGui import QImageReader
from shiboken6 import isValid
from codepulse.document_text import DOCUMENT_SUFFIXES, read_document

TEXT_LIMIT = 2_000_000
SEARCH_LIMIT = 500
IMAGE_LIMIT = 40_000_000
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico"}
# 视频产物（生成视频 / ComfyUI 输出）要跟图片一样有自己的图标，别落回"问号纸页"。
VIDEO_SUFFIXES = {".mp4", ".webm", ".mkv", ".mov", ".m4v"}
# 真能内嵌播放的那几种（和图标判据分开：.mov/.m4v 只是长得像视频）。
INLINE_VIDEO_SUFFIXES = {".mp4", ".webm", ".mkv"}
SEARCH_SKIP = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}


class JobSignals(QObject):
    completed = Signal(object)


class WorkspaceJob(QRunnable):
    def __init__(self, kind, ticket, function):
        super().__init__()
        self.kind, self.ticket, self.function = kind, ticket, function
        self.signals = JobSignals()
        self.cancelled = threading.Event()

    def run(self):
        try:
            result, error = (None if self.cancelled.is_set() else self.function(self.cancelled)), ""
        except Exception as exc:
            result, error = None, str(exc)
        # A window/application can destroy the signal QObject while this
        # worker finishes. Preserve normal/cancelled completion for live owners.
        if isValid(self.signals):
            try:
                self.signals.completed.emit((self.kind, self.ticket, result, error))
            except RuntimeError:
                if isValid(self.signals):
                    raise


def file_stamp(path):
    try:
        stat = Path(path).stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def read_preview(path, cancelled):
    path = Path(path)
    size = path.stat().st_size
    if not path.is_file():
        raise ValueError("请选择普通文件")
    if path.suffix.lower() in INLINE_VIDEO_SUFFIXES:
        return {"kind": "video", "path": path, "size": size}
    if path.suffix.lower() in IMAGE_SUFFIXES:
        if size > 40_000_000:
            raise ValueError("图片超过 40 MB，无法预览")
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        dimensions = reader.size()
        if dimensions.width() * dimensions.height() > IMAGE_LIMIT:
            raise ValueError("图片尺寸超过 4000 万像素，无法预览")
        image = reader.read()
        if image.isNull():
            raise ValueError("无法读取图片：" + reader.errorString())
        return {"kind": "image", "image": image, "size": size, "path": path}
    if path.suffix.lower() in {'.docx', '.pdf'}:
        from codepulse.desktop.workspace.desktop_document_preview import read_paginated_preview
        return read_paginated_preview(path, cancelled)
    if path.suffix.lower() in DOCUMENT_SUFFIXES:
        document = read_document(path, cancelled)
        return {"kind": "text", "text": document.text, "size": size, "path": path,
                "truncated": document.truncated, "extracted_document": True}
    with path.open("rb") as stream:
        raw = stream.read(TEXT_LIMIT + 1)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw[:TEXT_LIMIT].decode("utf-16", errors="replace")
    else:
        if b"\0" in raw:
            raise ValueError("此文件是二进制文件，暂不支持预览")
        try:
            text = raw[:TEXT_LIMIT].decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw[:TEXT_LIMIT].decode("gb18030", errors="replace")
    return {"kind": "text", "text": text, "size": size, "path": path,
            "truncated": len(raw) > TEXT_LIMIT}


def search_files(root, query, cancelled):
    """Search relative paths without following symlinks or walking dependency caches."""
    root = Path(root)
    found, pending, visited = [], [root], 0
    while pending and len(found) < SEARCH_LIMIT and visited < 50_000:
        if cancelled.is_set():
            return [], False
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if cancelled.is_set():
                        return [], False
                    visited += 1
                    if visited >= 50_000:
                        break
                    if entry.is_symlink():
                        continue
                    path = Path(entry.path)
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in SEARCH_SKIP:
                            pending.append(path)
                    elif entry.is_file(follow_symlinks=False) and query in path.relative_to(root).as_posix().casefold():
                        found.append(path)
                        if len(found) >= SEARCH_LIMIT:
                            break
        except OSError:
            continue
    return sorted(found, key=lambda p: p.as_posix().casefold()), bool(pending) or len(found) >= SEARCH_LIMIT or visited >= 50_000


def session_changes(project, session_id, cancelled, cache=None):
    """Compare tracked files with the earliest retained checkpoint, without loading messages."""
    if not session_id:
        return [], 0
    # Loading FileHistory also deserializes all checkpoint messages. Only its
    # backup envelope is needed here, so read the bounded checkpoint index.
    import json
    import re
    from codepulse.sessions import get_session_file_path

    directory = get_session_file_path(project, session_id).parent / "file-history"
    checkpoint = directory / "checkpoints.json"
    if not checkpoint.exists():
        return [], 0
    if checkpoint.stat().st_size > 32_000_000:
        raise ValueError("检查点索引过大，请从本轮变更卡查看变更")
    stamp = file_stamp(checkpoint)
    if cache is not None and cache.get("index_stamp") == stamp:
        backups = cache["backups"]
    else:
        data = json.loads(checkpoint.read_text(encoding="utf-8"))
        snapshots = data.get("snapshots", [])
        backups = snapshots[0].get("backups", {}) if snapshots else data.get("tracked", {})
    if not isinstance(backups, dict):
        raise ValueError("检查点格式无效")
    root = Path(project).resolve()
    rows, omitted = [], 0
    previous = cache.get("files", {}) if cache is not None else {}
    updated = {}
    for index, (name, backup) in enumerate(backups.items()):
        if cancelled.is_set():
            return [], 0
        if index >= 500:
            omitted += len(backups) - index
            break
        try:
            path = (root / name).resolve()
            if not path.is_relative_to(root) or path.is_relative_to(root / ".codepulse" / "sessions"):
                raise ValueError("项目之外的路径")
            source = None
            if backup is not None:
                if not isinstance(backup, str) or not re.fullmatch(r"[0-9a-f]{64}\.bak", backup):
                    raise ValueError("备份名称无效")
                source = directory / backup
            fingerprint = (file_stamp(path), file_stamp(source) if source is not None else None, backup)
            old = previous.get(name)
            if old is not None and old[0] == fingerprint:
                updated[name] = old
                if old[1] is not None:
                    rows.append(old[1])
                continue
            before = ""
            if source is not None:
                if source.stat().st_size > TEXT_LIMIT:
                    raise ValueError("备份过大")
                before = source.read_text(encoding="utf-8")
            after = ""
            if path.exists():
                if path.stat().st_size > TEXT_LIMIT:
                    raise ValueError("文件过大")
                after = path.read_text(encoding="utf-8")
            if "\0" in before or "\0" in after:
                raise ValueError("二进制文件")
            if before == after:
                updated[name] = (fingerprint, None)
                continue
            # Bound line count as well as bytes: difflib on huge files can be slow.
            if before.count("\n") + after.count("\n") > 30_000:
                raise ValueError("文本行数过多")
            diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(),
                                            fromfile="a/" + name, tofile="b/" + name, lineterm=""))
            added = sum(line.startswith("+") for line in diff[2:])
            removed = sum(line.startswith("-") for line in diff[2:])
            row = (name, added, removed, "\n".join(diff[:4000]))
            rows.append(row)
            updated[name] = (fingerprint, row)
        except (OSError, UnicodeError, ValueError):
            omitted += 1
    if cache is not None and not cancelled.is_set():
        cache.update(index_stamp=stamp, backups=backups, files=updated)
    return rows, omitted
