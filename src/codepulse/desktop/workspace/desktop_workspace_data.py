"""Bounded filesystem reads for the embedded workspace (run off the GUI thread)."""
from __future__ import annotations

from dataclasses import dataclass
import difflib
import json
import re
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


PREVIEW_LINES = 4000
PATCH_LIMIT = 32 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ChangeRow:
    """One immutable change. Existing preview consumers unpack the four display fields."""
    name: str
    added: int
    removed: int
    preview: str
    status: str
    patch: str
    baseline: str = ''
    stamp: tuple | None = None
    original_path: str = ''
    backup: str | None = None

    def __getitem__(self, index):
        return (self.name, self.added, self.removed, self.preview)[index]

    def __iter__(self):
        return iter((self.name, self.added, self.removed, self.preview))

    def __len__(self):
        return 4


def _preview(text):
    lines = text.removesuffix('\n').split('\n', PREVIEW_LINES)
    if len(lines) > PREVIEW_LINES:
        lines = lines[:PREVIEW_LINES - 1] + ['… 仅截断预览，复制和导出包含完整补丁']
    return '\n'.join(lines)


def _patch_path(path):
    if any(c in path for c in '"\\\t\r\n'):
        return json.dumps(path, ensure_ascii=False)
    return path


def _lines(text):
    # Only LF delimits Git patch lines. Keep CR bytes and a missing final LF.
    if not text:
        return []
    parts = text.split('\n')
    return [line + '\n' for line in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def read_change_text(path):
    """Read exact UTF-8 content. Callers decide whether a missing path is expected."""
    if path is None:
        return None
    with win_long_path(path).open('rb') as stream:
        raw = stream.read(TEXT_LIMIT + 1)
    if len(raw) > TEXT_LIMIT or b'\0' in raw or raw.count(b'\n') > 30_000:
        raise ValueError("无法完整预览大文件或二进制文件")
    return raw.decode('utf-8')


def text_change(name, before, after, *, baseline='', stamp=None, backup=None, executable=False):
    """None means absent. An empty string represents a real, zero-byte file."""
    name = Path(name).as_posix()
    status = 'A' if before is None else 'D' if after is None else 'M'
    left, right = _patch_path('a/' + name), _patch_path('b/' + name)
    header = f'diff --git {left} {right}\n'
    if status == 'A':
        header += 'new file mode ' + ('100755\n' if executable else '100644\n')
    elif status == 'D':
        header += 'deleted file mode 100644\n'
    old, new = _lines(before), _lines(after)
    diff = list(difflib.unified_diff(old, new, fromfile=left if before is not None else '/dev/null',
                                     tofile=right if after is not None else '/dev/null'))
    added = sum(line.startswith('+') for line in diff[2:])
    removed = sum(line.startswith('-') for line in diff[2:])
    body = ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                   for line in diff)
    patch = header + body if diff or status != 'M' else ''
    display = body or (f'--- {left if before is not None else "/dev/null"}\n'
                       f'+++ {right if after is not None else "/dev/null"}')
    if (old != new and len(old) == len(new)
            and all(a.removesuffix('\n').removesuffix('\r') == b.removesuffix('\n').removesuffix('\r')
                    for a, b in zip(old, new))):
        display = '仅换行符或文件末尾换行发生变化\n' + display
    return ChangeRow(name, added, removed, _preview(display), status, patch, baseline, stamp, backup=backup)


def _checkpoint_baseline(checkpoint):
    if checkpoint.stat().st_size > 32_000_000:
        raise ValueError("检查点索引过大，请从本轮变更卡查看变更")
    data = json.loads(checkpoint.read_text(encoding='utf-8'))
    snapshots = data.get('snapshots', [])
    first = snapshots[0] if snapshots else {}
    backups = first.get('backups', {}) if snapshots else data.get('tracked', {})
    if not isinstance(backups, dict):
        raise ValueError("检查点格式无效")
    label = str(first.get('label') or '').strip()
    baseline = '最早保留的检查点' if snapshots else '当前保留的文件备份'
    if label:
        baseline += f'「{label}」'
    return backups, baseline


def session_changes(project, session_id, cancelled, cache=None):
    """Compare tracked files with the earliest retained checkpoint, without loading messages."""
    if not session_id:
        return [], 0
    # Loading FileHistory also deserializes all checkpoint messages. Only its
    # backup envelope is needed here, so read the bounded checkpoint index.
    from codepulse.sessions import get_session_file_path

    directory = get_session_file_path(project, session_id).parent / "file-history"
    checkpoint = directory / "checkpoints.json"
    io_checkpoint = win_long_path(checkpoint)
    if not io_checkpoint.exists():
        return [], 0
    stamp = file_stamp(checkpoint)
    if cache is not None and cache.get("index_stamp") == stamp:
        backups, baseline = cache["backups"], cache["baseline"]
    else:
        backups, baseline = _checkpoint_baseline(io_checkpoint)
    root = Path(project).resolve()
    rows, omitted = [], 0
    previous = cache.get("files", {}) if cache is not None else {}
    updated = {}
    budget = PATCH_LIMIT
    for index, (name, backup) in enumerate(backups.items()):
        if cancelled.is_set():
            return [], 0
        if index >= 500 or budget <= 0:
            omitted += len(backups) - index
            break
        try:
            name = Path(name).as_posix()
            path = (root / name).resolve()
            if path != root / name:
                raise ValueError("不能跟随链接恢复文件")
            if not path.is_relative_to(root) or path.is_relative_to(root / ".codepulse" / "sessions"):
                raise ValueError("项目之外的路径")
            source = None
            if backup is not None:
                if not isinstance(backup, str) or not re.fullmatch(r"[0-9a-f]{64}\.bak", backup):
                    raise ValueError("备份名称无效")
                source = directory / backup
            fingerprint = (file_stamp(path), file_stamp(source) if source is not None else None, backup, baseline)
            old = previous.get(name)
            if old is not None and old[0] == fingerprint:
                updated[name] = old
                if old[1] is not None:
                    rows.append(old[1])
                    budget -= len(old[1].patch.encode("utf-8"))
                continue
            before = read_change_text(source)
            try:
                after = read_change_text(path)
            except FileNotFoundError:
                after = None
            if file_stamp(path) != fingerprint[0]:
                raise ValueError("文件读取期间已更改")
            if before == after:
                updated[name] = (fingerprint, None)
                continue
            if (before or '').count('\n') + (after or '').count('\n') > 30_000:
                raise ValueError("文本行数过多")
            row = text_change(name, before, after, baseline=baseline, stamp=fingerprint[0], backup=backup)
            budget -= len(row.patch.encode("utf-8"))
            rows.append(row)
            updated[name] = (fingerprint, row)
        except (OSError, UnicodeError, ValueError):
            omitted += 1
    if cache is not None and not cancelled.is_set():
        cache.update(index_stamp=stamp, backups=backups, files=updated, baseline=baseline)
    return rows, omitted


def _parse_git_diff_sections(raw: bytes, root: Path, head: str, *, truncated=False):
    """Pair Git's NUL-delimited raw records with patches from the same diff."""
    from codepulse.git_runtime import is_internal_path

    if not raw:
        return [], int(truncated)
    records, separator, patches = raw.partition(b'\0\0')
    if not separator:
        return [], 1
    fields = iter(records.split(b'\0'))
    changes = []
    try:
        for meta in fields:
            kind = meta.rsplit(b' ', 1)[-1][:1].decode('ascii')
            name = next(fields)
            original = b''
            if kind in ('R', 'C'):
                original, name = name, next(fields)
            changes.append((kind, name, original, meta))
    except (StopIteration, UnicodeError):
        return [], 1

    sections = re.split(rb'(?m)(?=^diff --git )', patches)[1:]
    if truncated and sections:
        sections.pop()  # A partial hunk must never be exported.
    if len(sections) > len(changes) or (not truncated and len(sections) != len(changes)):
        return [], max(1, len(changes))
    rows, omitted = [], len(changes) - len(sections)
    for (kind, name_bytes, original_bytes, meta), section in zip(changes, sections):
        try:
            name, original = name_bytes.decode(), original_bytes.decode()
            patch = section.decode()
        except UnicodeError:
            omitted += 1
            continue
        if is_internal_path(name) or is_internal_path(original):
            continue
        if (kind not in ('A', 'D', 'M', 'R', 'C') or b'160000' in meta.split()[:2]
                or meta.startswith(b':160000') or re.search(r'(?m)^(GIT binary patch|Binary files )', patch)):
            omitted += 1
            continue
        # A rename, empty file or mode change can have zero hunks.
        body = patch.partition('\n@@ ')[2]
        added = body.count('\n+')
        removed = body.count('\n-')
        display = patch[patch.index('\n--- ') + 1:] if '\n--- ' in patch else patch
        rows.append(ChangeRow(name, added, removed, _preview(display), kind, patch,
                              head, file_stamp(root / name), original))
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


async def _git_diff_rows(service, repo, root, head, paths):
    """Read patch and machine-readable identity in one request, scoped to the selected paths."""
    from codepulse.git_runtime import GitError

    args = ['diff', head, '--raw', '-z', '--patch', '--find-renames',
            '--no-ext-diff', '--no-textconv', '--no-color', '--no-relative',
            '--src-prefix=a/', '--dst-prefix=b/', '--submodule=short']
    if root != repo:
        args.append('--relative=' + root.relative_to(repo).as_posix() + '/')
    res = await service.call(repo, *args, '--', *paths, limit=PATCH_LIMIT)
    if res.timed_out or res.exit_code != 0:
        raise GitError('git_error', '无法读取 Git 文件变更，请刷新重试')
    return _parse_git_diff_sections(res.stdout, root, head, truncated=res.stdout_truncated)


def _working_addition(root, name, head):
    target = root / name
    if target.resolve() != target or not target.is_relative_to(root):
        raise ValueError('路径超出工作区')
    io_target = win_long_path(target)
    stamp = file_stamp(target)
    if not io_target.is_file() or stamp is None or stamp[1] > TEXT_LIMIT:
        raise ValueError('无法完整读取新增文件')
    content = read_change_text(target)
    if file_stamp(target) != stamp:
        raise ValueError('文件读取期间已更改')
    return text_change(name, None, content, baseline=head, stamp=stamp,
                       executable=os.name != 'nt' and bool(io_target.stat().st_mode & 0o111))


def git_uncommitted_changes(project, cancelled, *, include_menu=False):
    """Collect staged, unstaged, and untracked Git workspace changes against HEAD."""
    import asyncio
    from codepulse.git_runtime import GitError, GitRepository, is_internal_path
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
            path_scope = (rel,)
        head = state.get('head', '')
        rows, omitted = [], 0
        if head and (state['staged_count'] or state['unstaged_count'] or state['conflict_count']):
            rows, omitted = await _git_diff_rows(service, repo, root, head, path_scope)
            if cancelled.is_set():
                return empty
        omitted += int(state.get('omitted_files') or 0)
        seen = {row.name for row in rows}
        budget = PATCH_LIMIT - sum(len(row.patch.encode()) for row in rows)
        for entry in state.get('files', []):
            if cancelled.is_set():
                return empty
            raw_name = str(entry.get('path') or '')
            if not raw_name.startswith(sub_prefix):
                continue
            name = raw_name[len(sub_prefix):]
            if not name or name in seen or is_internal_path(name):
                continue
            # Without HEAD every working file is new, including files edited
            # after staging. Reading --cached here would display an older copy.
            if head and entry.get('index') != '?':
                continue
            if budget <= 0:
                omitted += 1
                continue
            try:
                row = _working_addition(root, name, head)
            except (OSError, ValueError):
                omitted += 1
                continue
            budget -= len(row.patch.encode())
            rows.append(row)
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


def restore_change_file(project, session_id, rel_path: str, *, scope: str = 'session',
                        expected: ChangeRow | None = None) -> str:
    """Restore a single modified/added/deleted file back to its baseline."""
    import asyncio
    from codepulse.git_runtime import GitError, GitRepository
    from codepulse.mutations import atomic_write_bytes, file_lock
    from codepulse.permission.sandbox import PathSandbox
    from codepulse.sessions import get_session_file_path

    root = Path(project).resolve()

    def safe_target(name):
        path = root / name
        if (not name or Path(name).is_absolute() or path == root or path.resolve() != path
                or not path.is_relative_to(root) or path.is_relative_to(root / '.codepulse')
                or path.is_relative_to(root / '.git') or path.is_symlink()):
            raise ValueError('无法撤销受保护路径的更改')
        return path

    norm = Path(rel_path).as_posix()
    target = safe_target(norm)
    stale = '文件或基线已变更，请刷新后重新确认撤销'

    def verify_target():
        safe_target(norm)
        if expected is not None and (expected.name != norm or expected.stamp != file_stamp(target)):
            raise ValueError(stale)

    if scope == 'git':
        sandbox_root = find_git_root(root) or root

        async def restore_git():
            service = GitRepository(root, PathSandbox(sandbox_root))
            repo = await service.root('.')
            repo_rel = target.relative_to(repo).as_posix()
            state = await service.status(repo)
            entry = next((item for item in state['files'] if item['path'] == repo_rel), None)
            head = state.get('head', '')
            if entry is None or (expected is not None and expected.baseline != head):
                raise ValueError(stale)
            verify_target()
            io_target = win_long_path(target)
            stamp = file_stamp(target)
            if expected is not None and (not head or entry['index'] == '?'):
                if expected != _working_addition(root, norm, head):
                    raise ValueError(stale)
            if entry['index'] == '?':
                if not io_target.is_file() or (expected is not None and expected.status != 'A'):
                    raise ValueError(stale)
                io_target.unlink()
                return f'已移除未跟踪文件 {norm}'
            if head:
                paths = [repo_rel]
                original = entry.get('original_path') if entry['index'] == 'R' else None
                if expected is not None and expected.status == 'R':
                    original = safe_target(expected.original_path).relative_to(repo).as_posix()
                if original:
                    old = safe_target((repo / original).relative_to(root).as_posix())
                    if old.exists():
                        raise ValueError('重命名前的路径已被占用，已停止撤销')
                    paths.append(original)
                if expected is not None:
                    current, omitted = await _git_diff_rows(service, repo, root, head, paths)
                    if omitted or current != [expected]:
                        raise ValueError(stale)
                res = await service.call(
                    repo, 'restore', '--source=' + head, '--staged', '--worktree', '--', *paths, read_only=False,
                )
            else:
                res = await service.call(repo, 'rm', '--cached', '-f', '--', repo_rel, read_only=False)
            if res.timed_out or res.exit_code != 0:
                detail = (res.stderr or res.stdout or b'').decode('utf-8', 'replace').strip()
                raise GitError('git_error', detail or f'撤销 {norm} 失败')
            if not head:
                verify_target()
                if file_stamp(target) != stamp:
                    raise ValueError(stale)
                if io_target.is_file():
                    io_target.unlink()
            return f'已撤销 {norm} 的 Git 更改'

        with file_lock(target):
            verify_target()
            return asyncio.run(restore_git())

    if not session_id:
        raise ValueError('当前会话没有可恢复的检查点')
    import hashlib
    from codepulse.artifacts import find_foreign_file_owner
    from codepulse.tool.base import MAX_EDIT_BYTES

    directory = get_session_file_path(project, session_id).parent / 'file-history'
    checkpoint = directory / 'checkpoints.json'
    io_checkpoint = win_long_path(checkpoint)
    if not io_checkpoint.exists():
        raise ValueError('当前会话没有可恢复的检查点')
    with file_lock(target):
        verify_target()
        backups, baseline = _checkpoint_baseline(io_checkpoint)
        found = False
        backup = None
        for key, candidate in backups.items():
            if Path(key).as_posix() == norm:
                backup = candidate
                found = True
                break
        if not found:
            raise ValueError(f'{norm} 没有可恢复的会话检查点')
        if expected is not None and (expected.backup != backup or expected.baseline != baseline):
            raise ValueError(stale)
        io_target = win_long_path(target)
        if io_target.exists():
            foreign = find_foreign_file_owner(root, target, session_id)
            if foreign is not None:
                owner = str(foreign.get('session_id') or '')
                raise ValueError(f'{norm} 已被其他会话（{owner}）修改或交付，已阻止撤销以避免误删新内容')
        if expected is not None:
            # Metadata alone misses same-size edits with a restored timestamp.
            current = read_change_text(target) if io_target.exists() else None
            prior = read_change_text(directory / backup) if backup is not None else None
            if text_change(norm, prior, current).patch != expected.patch:
                raise ValueError(stale)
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
    return f'已将 {norm} 恢复到{baseline}'
