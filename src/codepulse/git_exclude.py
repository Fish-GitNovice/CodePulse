"""Git-side protection for machine-local CodePulse files.

``.codepulse/config.yaml`` can contain API keys.  A project's own
``.gitignore`` is repository-controlled and may be missing (or deliberately
negated), so before writing secrets we add ``.codepulse/`` to the *local*
``.git/info/exclude`` and verify Git actually ignores the file.  Tracked files
cannot be protected by any ignore rule: callers must refuse to write plaintext
secrets into them instead of pretending the write is safe.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from .git_safety import git_executable, inspection_environment

PATTERN = ".codepulse/"
GIT_TIMEOUT = 15.0


def _run(root: str | Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    env = inspection_environment()
    try:
        return subprocess.run(
            [git_executable(), "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT,
            env=env,
            stdin=subprocess.DEVNULL,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def repo_root(path: str | Path) -> Path | None:
    candidate = Path(path)
    if candidate.is_file():
        candidate = candidate.parent
    while not candidate.exists() and candidate.parent != candidate:
        candidate = candidate.parent
    # 纯文件系统向上找 .git：非仓库路径直接短路（0 次 git 子进程）；
    # 普通仓库的 .git 是目录，直接得到仓库根，仅 worktree/submodule (.git 文件) 才回退 git。
    probe = candidate
    found_git: Path | None = None
    while True:
        marker = probe / ".git"
        if marker.exists():
            found_git = marker
            break
        if probe.parent == probe:
            break
        probe = probe.parent
    if found_git is None:
        return None
    if found_git.is_dir():
        try:
            return probe.resolve()
        except OSError:
            return None
    result = _run(candidate, "rev-parse", "--show-toplevel")
    if result is None or result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return Path(result.stdout.strip()).resolve()
    except OSError:
        return None


def relative_path(root: str | Path, path: str | Path) -> str | None:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except (OSError, ValueError):
        return None


def is_tracked(root: str | Path, path: str | Path) -> bool:
    relative = relative_path(root, path)
    if not relative:
        return False
    result = _run(root, "ls-files", "--error-unmatch", "--", relative)
    return result is not None and result.returncode == 0


def _exclude_path(root: Path) -> Path | None:
    git_dir = root / ".git"
    if git_dir.is_symlink():
        return None
    if git_dir.is_dir():
        target = git_dir / "info" / "exclude"
        if target.parent.is_symlink() or target.is_symlink():
            return None
        return target
    result = _run(root, "rev-parse", "--git-path", "info/exclude")
    if result is None or result.returncode != 0 or not result.stdout.strip():
        return None
    target = Path(result.stdout.strip())
    if not target.is_absolute():
        target = root / target
    common = _run(root, "rev-parse", "--git-common-dir")
    if common is None or common.returncode != 0 or not common.stdout.strip():
        return None
    common_dir = Path(common.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = root / common_dir
    try:
        common_resolved = common_dir.resolve()
        target_resolved = target.resolve(strict=False)
    except OSError:
        return None
    if not target_resolved.is_relative_to(common_resolved):
        return None
    if target.is_symlink() or target.parent.is_symlink():
        return None
    return target


def _has_pattern(text: str, pattern: str = PATTERN) -> bool:
    """exclude 文件里是否已有等价于 ``pattern`` 的行。

    目录模式的尾斜杠可有可无（``.codepulse`` 与 ``.codepulse/`` 等价）；
    其余模式按整行精确比较，避免把 ``.codepulse.yaml`` 误判成已被
    ``.codepulse/`` 规则覆盖——那条规则只匹配目录。
    """
    wanted = pattern.rstrip("/")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        candidate = stripped.rstrip("/")
        if wanted == ".codepulse" and candidate == ".codepulse":
            return True
        if pattern.endswith("/") and candidate == wanted:
            return True
        if not pattern.endswith("/") and stripped == pattern:
            return True
    return False


def ensure_ignored(path: str | Path, pattern: str = PATTERN, *,
                   root: Path | None = None, tracked: bool | None = None) -> bool:
    """Ensure ``path`` is ignored by Git; return False when that is impossible.

    Outside a Git repository there is nothing to protect, so the call reports
    success.  Inside one, a tracked target is never considered protected even
    after writing the exclude rule.
    """
    target = Path(path)
    if root is None:
        root = repo_root(target.parent if target.suffix else target)
    if root is None:
        return True
    if tracked is None:
        tracked = is_tracked(root, target)
    if tracked:
        return False
    exclude = _exclude_path(root)
    if exclude is None:
        return False
    try:
        text = exclude.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except (OSError, UnicodeError):
        return False
    if not _has_pattern(text, pattern):
        try:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a", encoding="utf-8", newline="\n") as stream:
                if text and not text.endswith("\n"):
                    stream.write("\n")
                if not pattern.endswith("/"):
                    stream.write(pattern + "\n")
                else:
                    stream.write(pattern.rstrip("/") + "/\n")
        except OSError:
            return False
    relative = relative_path(root, target)
    if relative is None:
        return True
    result = _run(root, "check-ignore", "-q", "--", relative)
    return result is not None and result.returncode == 0
