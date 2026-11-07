"""Read-only, cancellable working-tree comparisons for the workbench worker."""
from pathlib import Path
import difflib
import subprocess

from codepulse.desktop.workspace.desktop_workspace_data import TEXT_LIMIT, file_stamp
from codepulse.git_safety import inspection_environment


def _git(root, *arguments):
    process = subprocess.run(
        ['git', '-C', str(root), *arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=inspection_environment(),
        timeout=8, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    return process.returncode, process.stdout


def working_tree_changes(project, cancelled, cache=None):
    if cancelled.is_set():
        return [], 0, ''
    root = Path(project).resolve()
    code, output = _git(root, 'rev-parse', '--show-toplevel')
    if code:
        return [], 0, '当前项目未使用 Git'
    repo = Path(output.decode('utf-8', 'replace').strip()).resolve()
    if cancelled.is_set():
        return [], 0, ''
    code, head = _git(repo, 'rev-parse', 'HEAD', '--abbrev-ref', 'HEAD')
    if not code:
        revision, branch = head.decode('utf-8', 'replace').splitlines()
        label = branch if branch != 'HEAD' else '分离的 HEAD'
    else:
        revision = ''
        _, branch = _git(repo, 'branch', '--show-current')
        label = branch.decode('utf-8', 'replace').strip() or '分离的 HEAD'
    if cancelled.is_set():
        return [], 0, label
    code, output = _git(repo, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--', str(root))
    if code:
        raise OSError('无法读取 Git 工作区状态')
    entries = iter(output.split(b'\0'))
    rows, omitted, updated = [], 0, {}
    previous = cache.get('files', {}) if cache is not None else {}
    for entry in entries:
        if cancelled.is_set():
            return [], 0, label
        if len(entry) < 4:
            continue
        status, raw = entry[:2].decode('ascii', 'replace'), entry[3:]
        name = raw.decode('utf-8', 'replace')
        original = next(entries, b'').decode('utf-8', 'replace') if 'R' in status or 'C' in status else name
        if len(rows) >= 200:
            omitted += 1
            continue
        path = (repo / name).resolve()
        if not path.is_relative_to(root) or '.codepulse/sessions/' in path.as_posix():
            continue
        key = path.relative_to(root).as_posix()
        stamp = (revision, status, original, file_stamp(path))
        if key in previous and previous[key][0] == stamp:
            row = previous[key][1]
            if row is not None:
                rows.append(row)
            updated[key] = previous[key]
            continue
        try:
            before = ''
            if revision and status != '??' and 'A' not in status:
                blob = revision + ':' + original
                size_code, size = _git(repo, 'cat-file', '-s', blob)
                if size_code or int(size) > TEXT_LIMIT:
                    raise ValueError('基线不可读或过大')
                show_code, source = _git(repo, 'show', blob)
                if show_code:
                    raise ValueError('无法读取基线')
                before = source.decode('utf-8')
            if path.exists() and (not path.is_file() or path.stat().st_size > TEXT_LIMIT):
                raise ValueError('文件不可读或过大')
            after = path.read_text(encoding='utf-8-sig') if path.exists() else ''
            if '\0' in before or '\0' in after or before.count('\n') + after.count('\n') > 30_000:
                raise ValueError('二进制或超长文件')
            diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(),
                                           fromfile='a/' + key, tofile='b/' + key, lineterm=''))
            if not diff and ('R' in status or 'C' in status):
                diff = ['rename from ' + original, 'rename to ' + name]
            if not diff and (status == '??' or 'A' in status or 'D' in status):
                diff = ['文件已删除：' + key if 'D' in status else '新增空文件：' + key]
            row = (key, sum(line.startswith('+') for line in diff[2:]),
                   sum(line.startswith('-') for line in diff[2:]), '\n'.join(diff[:4000])) if diff else None
            updated[key] = stamp, row
            if row:
                rows.append(row)
        except (OSError, UnicodeError, ValueError):
            omitted += 1
    if cache is not None and not cancelled.is_set():
        cache['files'] = updated
    return rows, omitted, label
