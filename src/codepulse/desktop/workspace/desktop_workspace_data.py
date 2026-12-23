"""Bounded filesystem reads for the embedded workspace (run off the GUI thread)."""
from __future__ import annotations

import difflib
import os
from pathlib import Path
import threading

from PySide6.QtCore import QObject, QRunnable, Signal
from PySide6.QtGui import QImageReader
from shiboken6 import isValid
from codepulse.documents.document_text import DOCUMENT_SUFFIXES, read_document
from codepulse.mutations import win_long_path
from codepulse.tool.search import IGNORED_DIRS
from codepulse.tool.search_cache import FileListCache

TEXT_LIMIT = 2_000_000
SEARCH_LIMIT = 500
IMAGE_LIMIT = 40_000_000
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico"}
# 视频产物（生成视频 / ComfyUI 输出）要跟图片一样有自己的图标，别落回"问号纸页"。
VIDEO_SUFFIXES = {".mp4", ".webm", ".mkv", ".mov", ".m4v"}
# 真能内嵌播放的那几种（和图标判据分开：.mov/.m4v 只是长得像视频）。
INLINE_VIDEO_SUFFIXES = {".mp4", ".webm", ".mkv"}
SEARCH_SKIP = IGNORED_DIRS
_WORKSPACE_FILE_CACHE = FileListCache(ttl=2.0)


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
        stat = win_long_path(path).stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def read_preview(path, cancelled):
    path = Path(path)
    io_path = win_long_path(path)
    size = io_path.stat().st_size
    if not io_path.is_file():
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
    with io_path.open("rb") as stream:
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


def _walk_workspace_files(root: Path, cancelled, state: dict[str, bool]):
    pending, visited = [root], 0
    while pending and visited < 50_000:
        if cancelled.is_set():
            state["aborted"] = True
            return
        directory = pending.pop()
        try:
            with os.scandir(win_long_path(directory)) as entries:
                for entry in entries:
                    if cancelled.is_set():
                        state["aborted"] = True
                        return
                    visited += 1
                    if visited >= 50_000:
                        state["truncated"] = True
                        break
                    if entry.is_symlink():
                        continue
                    path = directory / entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in SEARCH_SKIP:
                            pending.append(path)
                    elif entry.is_file(follow_symlinks=False):
                        yield path
        except OSError:
            continue
    if pending:
        state["truncated"] = True


def search_files(root, query, cancelled):
    """Search relative paths using bounded FileListCache without following symlinks."""
    root = Path(root).resolve()
    state = {"aborted": False, "truncated": False}
    found = []
    # 只在完整扫描未截断时写入缓存（FileListCache 依靠 _Stamp 保证 mtime 一致性）；
    # 若本次中途取消则不返回残留结果。
    for path, _from_cache in _WORKSPACE_FILE_CACHE.stream(
        root,
        lambda r: _walk_workspace_files(r, cancelled, state),
        ignored=SEARCH_SKIP,
        limit=50_000,
        should_store=lambda: not (state["aborted"] or cancelled.is_set()),
    ):
        if cancelled.is_set() or state["aborted"]:
            return [], False
        try:
            rel = path.relative_to(root).as_posix().casefold()
        except ValueError:
            continue
        if query in rel:
            found.append(path)
            if len(found) >= SEARCH_LIMIT:
                state["truncated"] = True
                break
    return sorted(found, key=lambda p: p.as_posix().casefold()), state["truncated"]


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
    io_checkpoint = win_long_path(checkpoint)
    if not io_checkpoint.exists():
        return [], 0
    if io_checkpoint.stat().st_size > 32_000_000:
        raise ValueError("检查点索引过大，请从本轮变更卡查看变更")
    stamp = file_stamp(checkpoint)
    if cache is not None and cache.get("index_stamp") == stamp:
        backups = cache["backups"]
    else:
        data = json.loads(io_checkpoint.read_text(encoding="utf-8"))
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
                io_source = win_long_path(source)
                if io_source.stat().st_size > TEXT_LIMIT:
                    raise ValueError("备份过大")
                before = io_source.read_text(encoding="utf-8")
            after = ""
            io_path = win_long_path(path)
            if io_path.exists():
                if io_path.stat().st_size > TEXT_LIMIT:
                    raise ValueError("文件过大")
                after = io_path.read_text(encoding="utf-8")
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


def _parse_git_diff_sections(raw_patch: str) -> tuple[list[tuple[str, int, int, str]], int]:
    """Split `git diff` output into normalized `(path, added, removed, patch)` rows."""
    import re
    from codepulse.git_runtime import is_internal_path

    if not raw_patch.strip():
        return [], 0
    rows: list[tuple[str, int, int, str]] = []
    omitted = 0
    sections = re.split(r'(?=^diff --git )', raw_patch, flags=re.MULTILINE)
    for section in sections:
        text = section.strip('\n')
        if not text:
            continue
        lines = text.splitlines()
        if not lines or not lines[0].startswith('diff --git '):
            continue
        b_match = re.match(r'^diff --git a/.+? b/(.+)$', lines[0])
        rel_path = b_match.group(1) if b_match else ''
        for line in lines[1:8]:
            if line.startswith('+++ b/'):
                rel_path = line[6:]
                break
            if line.startswith('rename to '):
                rel_path = line[10:]
                break
        if not rel_path or is_internal_path(rel_path):
            continue
        if any(line.startswith(('GIT binary patch', 'Binary files ')) for line in lines[1:10]):
            omitted += 1
            continue
        hunk_start = next((idx for idx, line in enumerate(lines) if line.startswith('@@ ')), None)
        if hunk_start is None:
            continue
        body_lines = lines[hunk_start:]
        added = sum(1 for line in body_lines if line.startswith('+') and not line.startswith('+++ '))
        removed = sum(1 for line in body_lines if line.startswith('-') and not line.startswith('--- '))
        header = [f'--- a/{rel_path}', f'+++ b/{rel_path}']
        patch = '\n'.join(header + body_lines[:3998])
        rows.append((rel_path, added, removed, patch))
    return rows, omitted


def find_git_root(project) -> Path | None:
    """Locate the enclosing Git repository root if *project* resides inside one."""
    if not project:
        return None
    try:
        current = Path(project).resolve()
    except OSError:
        return None
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / '.git').exists():
            return candidate
    return None


def git_uncommitted_changes(project, cancelled, *, include_menu=False):
    """Collect staged, unstaged, and untracked Git workspace changes against HEAD."""
    import asyncio
    from codepulse.git_runtime import GitError, GitRepository, _decode
    from codepulse.permission.sandbox import PathSandbox

    root = Path(project).resolve()
    enclosing_repo = find_git_root(root)
    sandbox_root = enclosing_repo if (enclosing_repo is not None and root.is_relative_to(enclosing_repo)) else root

    async def collect():
        empty = ([], 0, {'root': str(root), 'is_repo': False}) if include_menu else ([], 0)
        if cancelled.is_set():
            return empty
        service = GitRepository(root, PathSandbox(sandbox_root))
        try:
            repo = await service.root('.')
        except GitError:
            return empty
        if cancelled.is_set():
            return empty
        state = await service.status(repo)
        if cancelled.is_set():
            return empty
        sub_prefix = ''
        path_scope: tuple[str, ...] = ()
        if root != repo and root.is_relative_to(repo):
            rel = root.relative_to(repo).as_posix()
            sub_prefix = f'{rel}/'
            path_scope = ('--', rel)
        has_head = bool(state.get('head'))
        diff_args = (
            ['diff', 'HEAD', '--no-ext-diff', '--no-textconv', '--no-color', *path_scope]
            if has_head else
            ['diff', '--cached', '--no-ext-diff', '--no-textconv', '--no-color', *path_scope]
        )
        rows, omitted = [], 0
        # Untracked files are read below. Git's diff would be empty.
        if state['staged_count'] or state['unstaged_count'] or state['conflict_count']:
            res = await service.call(repo, *diff_args, limit=2 * 1024 * 1024)
            if cancelled.is_set():
                return empty
            rows, omitted = _parse_git_diff_sections(_decode(res.stdout))
            if res.stdout_truncated:
                omitted += 1
        omitted += int(state.get('omitted_files') or 0)
        if sub_prefix:
            trimmed = []
            for row_name, added, removed, patch in rows:
                local_name = row_name[len(sub_prefix):] if row_name.startswith(sub_prefix) else row_name
                trimmed.append((local_name, added, removed, patch))
            rows = trimmed
        seen = {row[0] for row in rows}
        for entry in state.get('files', []):
            if cancelled.is_set():
                return empty
            raw_name = str(entry.get('path') or '')
            if sub_prefix:
                if not raw_name.startswith(sub_prefix):
                    continue
                name = raw_name[len(sub_prefix):]
            else:
                name = raw_name
            if not name or name in seen:
                continue
            is_untracked = entry.get('index') == '?'
            is_unborn_unstaged = not has_head and entry.get('worktree') != '.'
            if not (is_untracked or is_unborn_unstaged):
                continue
            target = (repo / raw_name).resolve()
            io_target = win_long_path(target)
            if not target.is_relative_to(repo) or not io_target.is_file():
                continue
            try:
                if io_target.stat().st_size > TEXT_LIMIT:
                    omitted += 1
                    continue
                content = io_target.read_text(encoding='utf-8')
                if '\0' in content or content.count('\n') > 30_000:
                    omitted += 1
                    continue
            except (OSError, UnicodeError):
                omitted += 1
                continue
            if content == '':
                patch_text = f'--- a/{name}\n+++ b/{name}'
                added = 0
            else:
                lines = content.splitlines()
                added = len(lines)
                header = [f'--- a/{name}', f'+++ b/{name}', f'@@ -0,0 +1,{added} @@']
                patch_text = '\n'.join(header + ['+' + line for line in lines[:3997]])
            rows.append((name, added, 0, patch_text))
            seen.add(name)
        rows.sort(key=lambda item: item[0].casefold())
        if include_menu:
            if cancelled.is_set():
                return empty
            try:
                menu = await service.inspect_commit_actions(snapshot=(repo, state))
            except GitError:
                # A failed remote lookup must not discard the working tree diff.
                menu = {'is_repo': True, 'branch': state.get('branch', '')}
            return rows, omitted, {**menu, 'root': str(root)}
        return rows, omitted

    return asyncio.run(collect())


def restore_change_file(project, session_id, rel_path: str, *, scope: str = 'session') -> str:
    """Restore a single modified/added/deleted file back to its baseline."""
    import asyncio
    import json
    import re
    from codepulse.git_runtime import GitError, GitRepository
    from codepulse.permission.sandbox import PathSandbox
    from codepulse.sessions import get_session_file_path

    root = Path(project).resolve()
    norm = str(rel_path).replace('\\', '/').lstrip('/')
    target = (root / norm).resolve()
    if not target.is_relative_to(root) or target.is_relative_to(root / '.codepulse'):
        raise ValueError('无法撤销受保护路径的更改')

    if scope == 'git':
        enclosing_repo = find_git_root(root)
        sandbox_root = enclosing_repo if (enclosing_repo is not None and root.is_relative_to(enclosing_repo)) else root

        async def restore_git():
            service = GitRepository(root, PathSandbox(sandbox_root))
            repo = await service.root('.')
            repo_rel = target.relative_to(repo).as_posix() if target.is_relative_to(repo) else norm
            state = await service.status(repo)
            entry = next((item for item in state.get('files', []) if item.get('path') == repo_rel), None)
            if entry is not None and entry.get('index') == '?':
                io_target = win_long_path(target)
                if io_target.is_file() or io_target.is_symlink():
                    io_target.unlink()
                return f'已移除未跟踪文件 {norm}'
            if state.get('head'):
                res = await service.call(
                    repo, 'restore', '--source=HEAD', '--staged', '--worktree', '--', repo_rel, read_only=False,
                )
            else:
                res = await service.call(repo, 'rm', '--cached', '-f', '--', repo_rel, read_only=False)
                io_target = win_long_path(target)
                if io_target.is_file():
                    io_target.unlink()
            if res.exit_code != 0:
                detail = (res.stderr or res.stdout or b'').decode('utf-8', 'replace').strip()
                raise GitError('git_error', detail or f'撤销 {norm} 失败')
            return f'已撤销 {norm} 的 Git 更改'

        return asyncio.run(restore_git())

    if not session_id:
        raise ValueError('当前会话没有可恢复的检查点')
    import hashlib
    from codepulse.artifacts import find_foreign_file_owner
    from codepulse.mutations import atomic_write_bytes, file_lock
    from codepulse.tool.base import MAX_EDIT_BYTES

    directory = get_session_file_path(project, session_id).parent / 'file-history'
    checkpoint = directory / 'checkpoints.json'
    io_checkpoint = win_long_path(checkpoint)
    if not io_checkpoint.exists():
        raise ValueError('当前会话没有可恢复的检查点')
    data = json.loads(io_checkpoint.read_text(encoding='utf-8'))
    snapshots = data.get('snapshots', [])
    backups = snapshots[0].get('backups', {}) if snapshots else data.get('tracked', {})
    backup_found = False
    backup = None
    if isinstance(backups, dict):
        if norm in backups:
            backup_found, backup = True, backups[norm]
        else:
            for key, value in backups.items():
                if isinstance(key, str) and key.replace('\\', '/').lstrip('/') == norm:
                    backup_found, backup = True, value
                    break
    if not backup_found:
        raise ValueError(f'{norm} 没有可恢复的会话检查点')
    with file_lock(target):
        io_target = win_long_path(target)
        if io_target.exists():
            foreign = find_foreign_file_owner(root, target, session_id)
            if foreign is not None:
                owner = str(foreign.get('session_id') or '')
                raise ValueError(f'{norm} 已被其他会话（{owner}）修改或交付，已阻止撤销以避免误删新内容')
        if backup is None:
            if io_target.is_file() or io_target.is_symlink():
                io_target.unlink()
            return f'已删除会话中新建的 {norm}'
        if not isinstance(backup, str) or not re.fullmatch(r'[0-9a-f]{64}\.bak', backup):
            raise ValueError('检查点备份文件无效')
        source = (directory / backup).resolve()
        io_source = win_long_path(source)
        if not source.is_relative_to(directory.resolve()) or not io_source.is_file():
            raise ValueError('检查点备份文件已丢失')
        with io_source.open('rb') as handle:
            content = handle.read(MAX_EDIT_BYTES + 1)
        if len(content) > MAX_EDIT_BYTES or hashlib.sha256(content).hexdigest() + '.bak' != backup:
            raise ValueError('检查点备份文件校验失败')
        atomic_write_bytes(target, content)
    return f'已将 {norm} 恢复到会话初始状态'
