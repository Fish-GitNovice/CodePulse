"""标准库 Glob/Grep：有界搜索，不扫描依赖或版本控制目录。"""
from __future__ import annotations

import asyncio
import codecs
import fnmatch
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
from contextlib import nullcontext
from collections import Counter, deque
from collections.abc import Generator, Iterator, Iterable
from typing import Any
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import islice
from time import monotonic
from pathlib import Path

from ..secret_guard import redact_with_notice
from ..safe_paths import assert_no_reparse_chain, check_hardlink_safety, verify_opened_handle
from ..permission.rule import secret_file_name
from .base import BaseTool, MAX_CONTENT, MAX_RESULTS, Result, schema
from .search_cache import FileListCache, file_lists
from ..permission.sandbox import PathSandbox
from ..git_safety import git_executable, inspection_environment

IGNORED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".codepulse",
                ".pytest_cache", ".ruff_cache", ".mypy_cache", ".tox", ".next",
                ".gradle", ".turbo", ".nuxt", ".svelte-kit", ".parcel-cache", ".sass-cache"}
MAX_SCAN_FILES = 10000
MAX_PATH_LIST_BYTES = 4 * 1024 * 1024
SCAN_SECONDS = 8.0
MAX_SCAN_DIRECTORIES = 2048
_RG_FILE_THRESHOLD = 500
_MATCH_PATH_RE = re.compile(r'^((?:[A-Za-z]:)?[^:\n]+):\d+:')


@dataclass
class ScanBudget:
    deadline: float = field(default_factory=lambda: monotonic() + SCAN_SECONDS)
    reasons: set[str] = field(default_factory=set)
    skipped: int = 0
    workspace: Path | None = None
    local_ignores: bool = False
    scope_unavailable: bool = False

    def available(self) -> bool:
        if monotonic() >= self.deadline:
            self.reasons.add('扫描时间预算')
            return False
        return True

    def annotate(self, result: Result) -> Result:
        if self.skipped:
            self.reasons.add(f'{self.skipped} 个无法访问的目录或文件')
        if self.reasons:
            result.truncated = True
            if result.content.startswith('未找到匹配') and (self.scope_unavailable or '扫描时间预算' in self.reasons):
                result.content = '搜索未完成，无法判断文件是否存在。请稍后重试一次，保留原搜索范围，勿猜路径。'
                result.is_error = True
                result.code = 'search_incomplete'
            advice = ('搜索范围未确认。' if result.code == 'search_incomplete' else
                      '以上仅为已扫描部分。请优先查找已知项目/附件目录，或指定更小的 path 继续，勿重复扫描同一大目录。')
            result.content += '\n[truncated: ' + '、'.join(sorted(self.reasons)) + '；' + advice + ']'
        elif result.content.startswith('未找到匹配'):
            result.content += '\n请调整文件名/关键词，或换到已知项目、附件所在目录继续查找；本次未命中不代表其他目录也不存在。'
        if self.local_ignores and (result.truncated or result.content.startswith('未找到匹配')):
            result.content += '\n[工作区根被上层 Git 忽略，搜索范围以当前工作区及其内部的忽略规则为准。]'
        return result


@lru_cache(maxsize=128)
def _brace_choices(pattern: str) -> tuple[str, ...]:
    """One bounded group per segment, without recursive expansion."""
    if pattern.count('{') != 1 or pattern.count('}') != 1 or '[' in pattern:
        return ()
    prefix, _, rest = pattern.partition('{')
    group, _, suffix = rest.partition('}')
    choices = group.split(',')
    if '}' in prefix or not 2 <= len(choices) <= 16 or not all(choices):
        return ()
    return tuple(prefix + choice + suffix for choice in choices)


def _match_segment(name: str, pattern: str) -> bool:
    if fnmatch.fnmatch(name, pattern):
        return True
    return ('{' in pattern and len(pattern) <= 512
            and any(fnmatch.fnmatch(name, choice) for choice in _brace_choices(pattern)))


def _recursive_basename(pattern: object) -> str | None:
    """Identify **/name patterns that need no relative path traversal."""
    if isinstance(pattern, str) and pattern.startswith("**/"):
        tail = pattern[3:]
        if tail and "/" not in tail and "\\" not in tail:
            return tail
    return None


def matches(path: str, pattern: str) -> bool:
    """按路径段匹配，* 不跨目录，** 可匹配零个或多个目录。

    与 permission/matcher.match_path 是两套**有意的**相近实现：这里允许
    `a/**` 命中 `a` 本身、并容忍 `./` 前缀；权限匹配不带这些宽容。语义改动
    必须两边一起评估，避免搜索口径与权限口径漂移。
    """
    parts = path.replace("\\", "/").split("/")
    patterns: list[str] = []
    for segment in pattern.replace("\\", "/").removeprefix("./").split("/"):
        if segment == "**" and patterns and patterns[-1] == "**":
            continue
        patterns.append(segment)
    memo: dict[tuple[int, int], bool] = {}

    def match(i: int, j: int) -> bool:
        state = (i, j)
        cached = memo.get(state)
        if cached is not None:
            return cached
        if j == len(patterns):
            matched = i == len(parts)
        elif patterns[j] == "**":
            matched = match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        else:
            matched = i < len(parts) and _match_segment(parts[i], patterns[j]) and match(i + 1, j + 1)
        memo[state] = matched
        return matched
    return match(0, 0)


def display_path(file: Path, base: Path | None) -> str:
    """结果路径尽量给成相对当前工作目录的形式。

    绝对路径前缀在 100 条结果里要重复上百次（每次 30~60 字符），且模型
    拿到后往往要再去掉前缀才能比对；相对路径更省 token，也能直接回传给
    read/edit 等按项目根解析的工具。目录外的命中（additionalDirectories）
    保持绝对路径，保证仍然可用。
    """
    if base is not None:
        try:
            return file.relative_to(base).as_posix()
        except ValueError:
            pass
    return str(file)


def _root_prefix_pair(root: Path) -> tuple[str, str]:
    root_str = str(root)
    if "/" in root_str and os.sep != "/":
        root_str = root_str.replace("/", os.sep)
    root_str = root_str.rstrip(os.sep) if len(root_str) > 3 else root_str
    root_norm = os.path.normcase(root_str)
    prefix = root_norm if root_norm.endswith(os.sep) else root_norm + os.sep
    return root_str, prefix


def _clean_relative_str(root_str: str, root_prefix: str, candidate_str: str, *, require_file: bool) -> str | None:
    """Pure-string fast path for `_clean_relative`: returns relative OS path if clean, else None.

    Avoids constructing ~10 pathlib.Path objects per file while keeping the exact
    same security invariants: strict prefix under `root`, no `.`/`..`/drive segments,
    no Windows reparse points on any intermediate directory or target, and optional
    regular-file check in the same `os.lstat` syscall.
    """
    cand_clean = candidate_str.replace("/", os.sep) if ("/" in candidate_str and os.sep != "/") else candidate_str
    cand_norm = os.path.normcase(cand_clean)
    if not cand_norm.startswith(root_prefix):
        return None
    rel_os = cand_clean[len(root_prefix):]
    if not rel_os or rel_os.startswith(os.sep) or ":" in rel_os:
        return None
    parts = rel_os.split(os.sep)
    if any(part in ("", ".", "..") for part in parts):
        return None
    # The file list can be reused, but a previous directory check cannot.
    dir_path = root_str
    for part in parts[:-1]:
        dir_path = os.path.join(dir_path, part)
        try:
            dir_st = os.lstat(dir_path)
        except OSError:
            return None
        if (not stat.S_ISDIR(dir_st.st_mode)
                or getattr(dir_st, "st_file_attributes", 0) & _REPARSE_ATTRIBUTE):
            return None
    try:
        # 末段若是链接（symlink/junction），也交给慢路 resolve 判边界。
        st = os.lstat(cand_clean)
        attrs = getattr(st, "st_file_attributes", None)
        if (attrs & _REPARSE_ATTRIBUTE) if attrs is not None else stat.S_ISLNK(st.st_mode):
            return None
        if require_file and not stat.S_ISREG(st.st_mode):
            return None
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            return None
        return rel_os
    except OSError:
        return None


def iter_files(root: Path, *, budget: ScanBudget | None = None) -> Iterator[Path]:
    """可检索文件的统一入口：沙箱内 + 不在凭据文件名单上。

    grep 在独立子进程里逐文件读内容，权限层只能看到"搜了个目录"，挡不住
    它翻出 `.env`；所以凭据文件必须在枚举端整文件排除（与 read 的 deny
    同一套名单，见 permission.rule.secret_file_name）。
    """
    try:
        resolved_root_str: str | None = str(root.resolve(strict=False))
    except (OSError, RuntimeError):
        resolved_root_str = None
    link_sandbox = PathSandbox(root if root.is_dir() else root.parent)
    for candidate, rel_os in _iter_paths_checked(root, budget=budget):
        cand_str = str(candidate)
        if secret_file_name(cand_str) is not None:
            continue
        if rel_os is not None and resolved_root_str is not None:
            resolved_str = os.path.join(resolved_root_str, rel_os)
        else:
            try:
                resolved_str = str(candidate.resolve(strict=False))
            except (OSError, RuntimeError):
                continue
        if secret_file_name(resolved_str) is None:
            if check_hardlink_safety(Path(resolved_str), link_sandbox, tool="search") is not None:
                continue
            yield candidate


@lru_cache(maxsize=4)
def _workspace_lists(workspace: Path) -> FileListCache:
    """A listing relative to one ignored workspace is invalid for all other roots."""
    return FileListCache(capacity=2)


def _iter_paths_checked(root: Path, *, budget: ScanBudget | None = None) -> Iterator[tuple[Path, str | None]]:
    if root.is_file():
        yield root, None
        return
    if not root.is_dir():
        raise FileNotFoundError(f"搜索路径不存在：{root}")
    sandbox = PathSandbox(root)
    root_str, root_prefix = _root_prefix_pair(root)
    # A parent repository's cached empty listing must not shadow an explicitly
    # opened workspace. Never publish this scope into the shared cache.
    listings = file_lists
    if budget is not None:
        budget.local_ignores = _ignored_workspace(root, budget)
        if budget.scope_unavailable:
            budget.reasons.add('工作区忽略规则检查未完成')
            return
        if budget.local_ignores and budget.workspace:
            listings = _workspace_lists(Path(budget.workspace).resolve())
    # 带 budget 的调用（Glob/Grep 每次都传）同样走缓存：清单命中就省掉一次
    # git ls-files 子进程（每次工具调用 0.1–0.5s）。budget 只是时间上限——
    # loader 提前收工时 reasons 非空，FileListCache 据此不缓存部分清单
    # （2026-11-19 性能审计：此前带 budget 永远绕开缓存）。
    for candidate, from_cache in listings.stream(
            root, lambda r: _iter_files_uncached(r, budget=budget),
            ignored=IGNORED_DIRS, limit=MAX_SCAN_FILES, budget=budget):
        if not from_cache:
            yield candidate, _clean_relative_str(root_str, root_prefix, str(candidate), require_file=False)
            continue
        # A cached name is never authority to access a path: links, deletions
        # and file contents can change even while the listing remains valid.
        # 快路（_clean_relative_str）与慢路（sandbox.contains 的全路径 resolve）
        # 同语义，一次 lstat 同时确认无重解析点且是普通文件。
        rel_os = _clean_relative_str(root_str, root_prefix, str(candidate), require_file=True)
        if rel_os is not None:
            yield candidate, rel_os
        elif sandbox.contains(candidate) and candidate.is_file():
            yield candidate, None


# FILE_ATTRIBUTE_REPARSE_POINT：symlink 与 junction 都带它。Path.is_symlink 只
# 认前者，Windows 的 junction 会漏——沙箱边界判定必须两者都挡。
_REPARSE_ATTRIBUTE = 0x400


def _clean_relative_impl(root: Path, candidate: Path, *, require_file: bool) -> bool:
    root_str, root_prefix = _root_prefix_pair(root)
    return _clean_relative_str(root_str, root_prefix, str(candidate), require_file=require_file) is not None


def _clean_relative(root: Path, candidate: Path) -> bool:
    """candidate 是 root 下的真实相对路径（无 `..`、无链接目录成分）。

    root 由调用方验证过在沙箱内，git/scandir 枚举出的相对名再逐级确认中间
    目录不是链接，即可免去逐文件 `Path.resolve`（Windows 上每次 0.1–0.3 ms，
    是 Glob/Grep 每次调用 1–3 秒纯解析开销的主要来源）。任何拿不准的形状
    （链接成分、越界、无法 lstat）都返回 False，让调用方落回完整的沙箱
    contains 判定——快路必须与慢路同语义，只是把"多数文件没有链接"变成
    便宜的开场检查。
    """
    return _clean_relative_impl(root, candidate, require_file=False)


def _may_be_git_worktree(root: Path) -> bool:
    """Avoid launching Git for ordinary folders, including on a cold search."""
    if "GIT_DIR" in os.environ or "GIT_WORK_TREE" in os.environ:
        return True
    try:
        resolved = root.resolve()
        for parent in (resolved, *resolved.parents):
            try:
                (parent / ".git").stat()  # directory or linked worktree marker
            except FileNotFoundError:
                continue
            return True
    except (OSError, RuntimeError):
        return True  # Leave ambiguous paths to Git.
    return False


def _ignored_workspace(root: Path, budget: ScanBudget) -> bool:
    if not budget.workspace or not budget.available():
        return False
    try:
        workspace = Path(budget.workspace).resolve()
        root = root.resolve()
        if not root.is_relative_to(workspace) or (workspace / ".git").exists():
            return False
        if not _may_be_git_worktree(workspace):
            return False
        # Never rebase an arbitrary ignored subdirectory or a nested repository.
        while root != workspace:
            if (root / ".git").exists():
                return False
            root = root.parent
        command = [git_executable(), "-C", str(workspace), "check-ignore", "-q", "--", "."]
        # A temporary Git timeout is not evidence of a non-ignored root.
        # Retry only within the existing scan budget, never cache this failure.
        for _ in range(2):
            if not budget.available():
                break
            try:
                check = subprocess.run(
                    command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=inspection_environment(), timeout=min(2., max(.01, budget.deadline - monotonic())),
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                return check.returncode == 0
            except subprocess.TimeoutExpired:
                continue
        budget.scope_unavailable = True
        return False
    except (OSError, RuntimeError):
        return False


def _iter_files_uncached(root: Path, *, budget: ScanBudget | None = None) -> Iterator[Path]:
    sandbox = PathSandbox(root)
    if budget is not None and not budget.available():
        return
    if not _may_be_git_worktree(root):
        yield from _walk_files(root, sandbox, budget)
        return
    # Git applies nested ignore files, negations and .git/info/exclude itself.
    # Spooling bounds Python memory and keeps directory traversal out of the UI.
    try:
        with tempfile.TemporaryFile() as output:
            git_exe = git_executable()
            options: dict[str, Any] = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            command = [git_exe, "-C", str(root)]
            env = inspection_environment()
            local = budget is not None and budget.local_ignores
            with tempfile.TemporaryDirectory() if local else nullcontext() as scratch:
                if scratch and budget and budget.workspace:
                    # The parent index could mask real files with coinciding names.
                    command += ["--work-tree=" + str(Path(budget.workspace).resolve()), "ls-files"]
                    env = {**env, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
                else:
                    command += ["ls-files", "--cached"]
                for attempt in range(2):
                    try:
                        result = subprocess.run([*command, "--others", "--exclude-standard", "-z", "--", "."],
                                                stdout=output, stderr=subprocess.DEVNULL,
                                                timeout=min(5, max(.01, budget.deadline - monotonic())) if budget else 5,
                                                env=env, **options)
                        break
                    except subprocess.TimeoutExpired:
                        if attempt or not local or not budget or not budget.available():
                            raise
                        # A killed process can leave a partial NUL-terminated list.
                        output.seek(0)
                        output.truncate()
            if result.returncode == 0:
                output.seek(0)
                raw = output.read(MAX_PATH_LIST_BYTES + 1)
                if len(raw) > MAX_PATH_LIST_BYTES:
                    if budget is None:
                        raise ValueError("Git 文件清单超过 4 MiB，请缩小搜索目录")
                    budget.reasons.add('文件清单大小上限')
                    raw = raw[:MAX_PATH_LIST_BYTES].rsplit(b"\0", 1)[0]
                seen = set()
                root_str, root_prefix = _root_prefix_pair(root)
                for item in raw.split(b"\0"):
                    if budget is not None and not budget.available():
                        return
                    if not item or item in seen:
                        continue
                    seen.add(item)
                    rel_text = os.fsdecode(item)
                    relative = Path(rel_text)
                    if any(part in IGNORED_DIRS for part in relative.parts):
                        continue
                    candidate = root / relative
                    if _clean_relative_str(root_str, root_prefix, str(candidate), require_file=True) is not None:
                        yield candidate
                    elif sandbox.contains(candidate) and candidate.is_file():
                        yield candidate
                return
    except (FileNotFoundError, subprocess.TimeoutExpired):
        if budget is not None and not budget.local_ignores:
            budget.reasons.add('git 文件枚举不可用，已回退目录遍历（未应用 .gitignore）')
    if budget is not None and budget.local_ignores:
        budget.scope_unavailable = True
        budget.reasons.add('无法安全枚举工作区内的 Git 忽略规则')
        return
    yield from _walk_files(root, sandbox, budget)


def _walk_files(root: Path, sandbox: PathSandbox, budget: ScanBudget | None) -> Iterator[Path]:
    if budget is not None:
        # Breadth first: inspect neighboring project folders before descending
        # through one huge subtree. No full cache/watch pass before first match.
        pending = deque([root])
        visited = 0
        while pending and budget.available():
            if visited >= MAX_SCAN_DIRECTORIES:
                budget.reasons.add('目录数量上限')
                return
            directory = pending.popleft()
            visited += 1
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if not budget.available():
                            return
                        entry_path = Path(entry.path)
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name not in IGNORED_DIRS and sandbox.contains(entry_path):
                                    if len(pending) + visited < MAX_SCAN_DIRECTORIES:
                                        pending.append(entry_path)
                                    else:
                                        budget.reasons.add('目录数量上限')
                            elif entry.is_file() and sandbox.contains(entry_path):
                                yield entry_path
                        except OSError:
                            budget.skipped += 1
            except OSError:
                budget.skipped += 1
        return
    def fail(error: OSError) -> None:
        raise error
    for walked_directory, dirs, files in os.walk(root, onerror=fail, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in IGNORED_DIRS and sandbox.contains(Path(walked_directory) / name))
        for name in sorted(files):
            candidate = Path(walked_directory) / name
            if sandbox.contains(candidate):
                yield candidate


class Glob(BaseTool):
    name = "find"
    read_only = True
    description = (
        "按 glob 查找文件（如 **/*.py，最多 100 项，相对工作目录）。"
        "设 repo_map=true 返回受字符预算控制的跨文件符号地图（按引用度与 focus 排序）。"
        "遵循 Git 忽略规则并跳过依赖缓存。"
    )
    parameters = schema(["pattern"], pattern="glob 模式（repo_map=true 时可传 **/* 或 src/**/*.py）", path="可选搜索目录，默认工作目录")
    parameters["properties"]["repo_map"] = {
        "type": "boolean",
        "description": "设为 true 返回跨文件符号地图（Repo Map）。",
    }
    parameters["properties"]["focus"] = {
        "type": "string",
        "description": "repo_map=true 时的关键词焦点（模块/符号名）。",
    }
    parameters["properties"]["max_chars"] = {
        "type": "integer",
        "minimum": 500,
        "maximum": 32000,
        "description": "repo_map=true 时的字符预算（500–32000，默认 12000）。",
    }

    async def _execute(self, args: dict[str, Any]) -> Result:
        root = self.path(args.get("path", "."))
        if args.get("repo_map"):
            return await asyncio.to_thread(
                self._repo_map,
                root,
                str(args["pattern"]),
                str(args.get("focus") or ""),
                int(args.get("max_chars") or 12000),
            )
        return await asyncio.to_thread(self._search, root, args["pattern"])

    def _repo_map(self, root: Path, pattern: str, focus: str, max_chars: int) -> Result:
        from .repo_map import build_repo_map

        budget = ScanBudget(workspace=self.cwd)
        directory = root.is_dir()
        if not directory and not root.is_file():
            return Result(f'搜索目录或文件不存在：{root}。请检查上级目录或换到已知项目/附件目录继续查找。', True, 'file_not_found')
        match_all = pattern in ("", "**/*")

        def matched_files() -> Iterator[tuple[Path, str]]:
            for count, file in enumerate(iter_files(root, budget=budget), 1):
                if not budget.available():
                    break
                relative = file.relative_to(root).as_posix() if directory else file.name
                if match_all or matches(relative, pattern):
                    yield file, display_path(file, self.cwd)
                if count >= MAX_SCAN_FILES:
                    budget.reasons.add('文件数量上限')
                    break

        return build_repo_map(matched_files(), focus=focus, max_chars=max_chars, budget=budget)

    def _search(self, root: Path, pattern: str) -> Result:
        results: list[str] = []
        clipped = False
        count = 0
        budget = ScanBudget(workspace=self.cwd)
        directory = root.is_dir()
        if not directory and not root.is_file():
            return Result(f'搜索目录或文件不存在：{root}。请检查上级目录或换到已知项目/附件目录继续查找。', True, 'file_not_found')
        for count, file in enumerate(iter_files(root, budget=budget), 1):
            relative = file.relative_to(root).as_posix() if directory else file.name
            if matches(relative, pattern):
                if len(results) == MAX_RESULTS:
                    clipped = True
                    break
                results.append(display_path(file, self.cwd))
            if count >= MAX_SCAN_FILES:
                clipped = True
                break
        results.sort()
        if clipped:
            budget.reasons.add('文件数量或结果上限')
        res = Result("\n".join(results) or "未找到匹配文件", truncated=clipped)
        res.raw_size = count if clipped else len(res.content)
        return budget.annotate(res)


_RG_CACHE: tuple[tuple[str, str], str | None] | None = None


def _rg_executable() -> str | None:
    """Return the native ripgrep executable path when available (cached by PATH)."""
    global _RG_CACHE
    key = (os.environ.get("PATH", ""), os.environ.get("PATHEXT", ""))
    cached = _RG_CACHE
    if cached is not None and cached[0] == key:
        exe = cached[1]
        if exe is None or os.path.isfile(exe):
            return exe
    from ..shell_runtime import which_without_cwd
    exe = which_without_cwd("rg")
    _RG_CACHE = (key, exe)
    return exe


def _top_dir_bucket(path_str: str, anchor: Path | None) -> str:
    """Collapse a file path into its top-level directory bucket relative to *anchor*."""
    cleaned = path_str.strip()
    if anchor is not None:
        try:
            cand = Path(cleaned)
            if cand.is_absolute():
                cleaned = cand.relative_to(anchor).as_posix()
        except (OSError, ValueError):
            pass
    norm = cleaned.replace("\\", "/").lstrip("./")
    if "/" not in norm:
        return "."
    return f"{norm.split('/', 1)[0]}/"


def _dir_distribution_hint(
    paths: Iterable[str],
    *,
    anchor: Path | None,
    label: str,
    advice: str,
) -> str:
    """Format a compact top-5 directory count hint for truncated searches."""
    counts = Counter(_top_dir_bucket(item, anchor) for item in paths if item)
    if not counts:
        return ""
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    summary = "、".join(f"{name} ({count})" for name, count in top)
    if len(counts) > len(top):
        summary += f" 等 {len(counts)} 个目录"
    return f"\n[truncated: 分布提示：{label} {summary}；{advice}]"


def _can_use_rg(args: dict[str, Any], root_is_dir: bool, file_count: int, budget: ScanBudget) -> bool:
    """Use native rg for large directory regex searches when available."""
    if not root_is_dir or args.get("symbols") or args.get("references"):
        return False
    if file_count < _RG_FILE_THRESHOLD and not budget.reasons:
        return False
    return _rg_executable() is not None


def _match_excerpt(line: str, start: int) -> str:
    """Bound rendered output, retaining context around a late match."""
    if len(line) <= 2000 or start < 1000:
        return line[:2000]
    offset = min(start - 100, len(line) - 1999)
    return "…" + line[offset:offset + 1999]


class _NativeFallback(Exception):
    """Run the existing isolated Python worker with the same candidates."""


def _rg_lines(executable: str, pattern: str, root: Path, paths: list[str],
              budget: ScanBudget, cancelled: threading.Event) -> Generator[bytes, None, None]:
    # Batch explicit filenames below the Windows command-line limit. Never
    # reinterpret a filtered list as a new recursive search starting at ".".
    options: dict[str, Any] = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    index = 0
    while index < len(paths) and budget.available() and not cancelled.is_set():
        cmd = [executable, "--json", "--no-config", "--encoding=none", "--", pattern]
        size = 0
        while index < len(paths):
            name = "./" + Path(paths[index]).relative_to(root).as_posix()
            cost = len(name.encode("utf-16-le")) // 2 + 4
            if size and size + cost > 24000:
                break
            cmd.append(name)
            size += cost
            index += 1
        proc = subprocess.Popen(cmd, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=inspection_environment(), **options)
        done = threading.Event()
        expired = threading.Event()

        def watchdog(process: subprocess.Popen[bytes] = proc, finished: threading.Event = done,
                     timed_out: threading.Event = expired) -> None:
            while not finished.wait(min(0.05, max(0, budget.deadline - monotonic()))):
                if cancelled.is_set() or monotonic() >= budget.deadline:
                    timed_out.set()
                    try:
                        process.kill()
                    except OSError:
                        pass
                    return

        watcher = threading.Thread(target=watchdog, name="search-deadline", daemon=True)
        watcher.start()
        try:
            assert proc.stdout is not None
            yield from proc.stdout
            try:
                code = proc.wait(timeout=max(.01, budget.deadline - monotonic()))
            except subprocess.TimeoutExpired:
                expired.set()
                code = -1
        finally:
            done.set()
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            if proc.stdout is not None:
                proc.stdout.close()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            watcher.join(timeout=.2)
        if expired.is_set():
            budget.reasons.add("搜索已取消" if cancelled.is_set() else "扫描时间预算")
            return
        if code not in (0, 1):
            raise _NativeFallback


def _grep_with_rg(
    args: dict[str, Any],
    root: Path,
    base: Path | None,
    budget: ScanBudget,
    files: list[str] | None = None,
    cancelled: threading.Event | None = None,
) -> Result | None:
    """Fast-path regex search using native ripgrep, returning None to fall back on unsupported syntax."""
    rg_exe = _rg_executable()
    if rg_exe is None:
        return None
    raw_pattern = str(args["pattern"])
    if len(raw_pattern) > 1000:
        return Result("正则表达式超过 1000 字符上限", True, "size_limit")
    try:
        re.compile(raw_pattern)
    except re.error as exc:
        return Result(f"正则表达式错误：{exc}", True, "invalid_regex")

    glob_pattern = args.get("glob")
    if files is None:
        files = [str(p) for p in iter_files(root, budget=budget)
                 if not glob_pattern or matches(p.relative_to(root).as_posix(), str(glob_pattern))]
    # rg silently omits oversized files and follows explicit file symlinks.
    # The isolated worker safely checks link/hardlink chains and handles bounded prefixes.
    import stat as _stat
    try:
        for filename in files:
            if not budget.available():
                return Result("未找到匹配内容", truncated=True)
            st = os.stat(filename, follow_symlinks=False)
            if _stat.S_ISLNK(st.st_mode) or st.st_size > MAX_CONTENT:
                return None
    except OSError:
        return None
    rg_byte_limit = 8 * 1024 * 1024
    lines = _rg_lines(rg_exe, raw_pattern, root, files, budget, cancelled or threading.Event())
    sandbox = PathSandbox(root)
    root_str, root_prefix = _root_prefix_pair(root)
    results: list[str] = []
    matched_paths: list[str] = []
    bad_encoding_files: list[str] = []
    seen_bad_files: set[str] = set()
    decode_errors = 0
    clipped = False
    read_bytes = 0
    try:
        for raw_bytes in lines:
            if not budget.available():
                clipped = True
                break
            read_bytes += len(raw_bytes)
            if read_bytes > rg_byte_limit:
                clipped = True
                break
            raw_line = raw_bytes.decode("utf-8", errors="replace")
            if not raw_line.strip():
                continue
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "match":
                continue
            data = event.get("data") or {}
            path_obj = data.get("path") or {}
            rel_raw = path_obj.get("text")
            if not isinstance(rel_raw, str) or not rel_raw:
                continue
            rel_clean = rel_raw.replace("\\", "/").removeprefix("./")
            if not rel_clean or (glob_pattern and not matches(rel_clean, str(glob_pattern))):
                continue
            if any(part in IGNORED_DIRS for part in rel_clean.split("/")[:-1]):
                continue
            rel_os = rel_clean.replace("/", os.sep)
            candidate_str = os.path.join(root_str, rel_os)
            clean_rel = _clean_relative_str(root_str, root_prefix, candidate_str, require_file=True)
            if clean_rel is not None:
                if secret_file_name(os.path.join(str(sandbox.root), clean_rel)) is not None:
                    continue
                candidate_path = root / clean_rel
            else:
                candidate_path = Path(candidate_str)
                if not (sandbox.contains(candidate_path) and candidate_path.is_file()):
                    continue
                try:
                    resolved = candidate_path.resolve(strict=False)
                except (OSError, RuntimeError):
                    continue
                if secret_file_name(str(resolved)) is not None:
                    continue

            shown_path = display_path(candidate_path, base)
            lines_obj = data.get("lines") or {}
            line_text = lines_obj.get("text")
            if not isinstance(line_text, str):
                if shown_path not in seen_bad_files:
                    seen_bad_files.add(shown_path)
                    decode_errors += 1
                    if len(bad_encoding_files) < 5:
                        bad_encoding_files.append(shown_path)
                continue
            stripped_line = line_text.rstrip("\r\n")
            if len(stripped_line) > 2000:
                clipped = True
            if len(results) == MAX_RESULTS:
                clipped = True
                break
            line_number = int(data.get("line_number") or 0)
            start = 0
            if len(stripped_line) > 2000 and data.get("submatches"):
                # ripgrep reports byte offsets, not Unicode character indices.
                byte_offset = data["submatches"][0]["start"]
                start = len(stripped_line.encode("utf-8")[:byte_offset].decode("utf-8", "ignore"))
            results.append(f"{shown_path}:{line_number}:{_match_excerpt(stripped_line, start)}")
            matched_paths.append(shown_path)
    except (OSError, ValueError, _NativeFallback):
        return None
    finally:
        lines.close()
    clipped = clipped or bool(budget.reasons)

    content = ("\n".join(results) or "未找到匹配内容") + ("\n[truncated: 搜索结果或扫描内容不完整]" if clipped else "")
    if clipped and matched_paths:
        content += _dir_distribution_hint(
            matched_paths,
            anchor=base or root,
            label="命中目录分布",
            advice="可用 path 或 glob 缩小范围",
        )
    if decode_errors:
        names = "、".join(bad_encoding_files) + (" 等" if decode_errors > len(bad_encoding_files) else "")
        content += f"\n[decode_error: 已跳过 {decode_errors} 个非合法 UTF-8 文件（{names}）；未对其进行文本匹配，请确认源文件编码。]"
    redacted = redact_with_notice(content)
    return Result(
        redacted,
        truncated=bool(clipped or decode_errors),
        raw_size=len(content),
        returned_size=len(redacted),
    )


class Grep(BaseTool):
    name = "search"
    read_only = True
    description = "用 Python 正则搜索文本，返回 相对路径:行号:内容。支持 path、glob、symbols=true（仅声明行）或 references=true（按 [def]/[import]/[ref] 排序）。最多 100 条，遵循忽略规则。"
    parameters = schema(["pattern"], pattern="Python 正则（references=true 可直接传符号名）", path="可选文件或目录", glob="可选文件名过滤，如 **/*.py")
    parameters["properties"]["symbols"] = {
        "type": "boolean",
        "description": "设为 true 时仅匹配类/函数/接口等符号定义行。",
    }
    parameters["properties"]["references"] = {
        "type": "boolean",
        "description": "设为 true 时按跨文件定义/导入/引用分类并优先返回定义处。",
    }

    async def _execute(self, args: dict[str, Any]) -> Result:
        from .search_worker import search_pool

        root = self.path(args.get("path", "."))
        budget = ScanBudget(workspace=self.cwd)
        if not root.exists():
            return Result(f'搜索目录或文件不存在：{root}。请检查上级目录或换到已知项目/附件目录继续查找。', True, 'file_not_found')
        glob_pattern = args.get("glob")
        match_all = glob_pattern in (None, "", "**/*")
        root_is_dir = root.is_dir()
        basename = None if match_all else _recursive_basename(glob_pattern)

        def collect() -> list[str]:
            paths = []
            for path in iter_files(root, budget=budget):
                if basename is not None and "\\" not in path.name:
                    if not _match_segment(path.name, basename):
                        continue
                elif not match_all:
                    rel = path.relative_to(root).as_posix() if root_is_dir else path.name
                    if not matches(rel, str(glob_pattern)):
                        continue
                paths.append(str(path))
                if len(paths) >= MAX_SCAN_FILES:
                    budget.reasons.add('文件数量上限')
                    break
            return paths
        pool = search_pool()
        warm_task = asyncio.create_task(asyncio.to_thread(pool.warm))
        try:
            try:
                files = await asyncio.to_thread(collect)
            except Exception as exc:
                return Result(f"{type(exc).__name__}: {exc}", True, "search_error")
            # Empty discovery needs no IPC for plain literals. Other patterns
            # still use the isolated compiler so malformed regexes stay errors.
            if not files and re.fullmatch(r"[\w -]{1,1000}", str(args["pattern"])):
                return budget.annotate(Result("未找到匹配内容"))
            if _can_use_rg(args, root_is_dir, len(files), budget):
                cancel = threading.Event()
                try:
                    rg_result = await asyncio.to_thread(_grep_with_rg, args, root, self.cwd, budget, files, cancel)
                except asyncio.CancelledError:
                    cancel.set()
                    raise
                if rg_result is not None:
                    # Native search already redacts matches in this process.
                    if rg_result.is_error:
                        rg_result.content = redact_with_notice(rg_result.content)
                    return budget.annotate(rg_result)
            await warm_task
            payload = {**args, "path": str(self.path(str(root))), "base": str(self.cwd)}
            result = budget.annotate(await pool.execute(payload, files))
            if budget.reasons and "分布提示：" not in result.content and files:
                result.content += _dir_distribution_hint(
                    files,
                    anchor=self.cwd or root,
                    label="已扫描目录分布",
                    advice="请用 path 指定更具体的子目录继续",
                )
        finally:
            if not warm_task.done():
                warm_task.cancel()
                await asyncio.gather(warm_task, return_exceptions=True)
        # 子进程里登记值脱敏必然失效（_registered 是本进程状态），所以结果
        # 回到父进程后再复检一遍：形态规则子进程已做过，这里兜住"配置里
        # 实际在用的那几把 key"——它们恰好是最不能漏的。此前手工拼接提示
        # 行时引用了未导入的 MASK，命中即 NameError——统一走 redact_with_notice。
        result.content = redact_with_notice(result.content)
        return result


def _required_prefix(pattern: str) -> str:
    """Conservative literal common to every hit, never a regex on whole files."""
    if "|" in pattern:
        return ""
    pattern = pattern.removeprefix("^")
    for i, char in enumerate(pattern):
        if char in r".^$*+?{}[]\|()":
            # In a?b, a*b and a{0,2}b the last literal is optional.
            return pattern[:max(0, i - 1)] if char in "*?{" else pattern[:i]
    return pattern


def grep_sync(args: dict[str, Any], files: Iterable[str] | None = None) -> Result:
    """仅由有超时保护的独立进程调用。"""
    try:
        raw_pattern = str(args["pattern"])
        if len(raw_pattern) > 1000:
            return Result("正则表达式超过 1000 字符上限", True, "size_limit")
        references_mode = bool(args.get("references"))
        if references_mode and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", raw_pattern):
            compiled_pattern = rf"\b{re.escape(raw_pattern)}\b"
        else:
            compiled_pattern = raw_pattern
        try:
            expression = re.compile(compiled_pattern)
        except re.error as exc:
            return Result(f"正则表达式错误：{exc}", True, "invalid_regex")
        root = Path(args["path"])
        # 结果路径的展示基准（当前工作目录）；直接调用 grep_sync 的测试与
        # 旧调用方不带该键，回退绝对路径。
        base = Path(args["base"]) if args.get("base") else None
        results: list[str] = []
        clipped = False
        skipped = 0
        decode_errors = 0
        bad_encoding_files: list[str] = []
        root_is_dir = root.is_dir()
        glob_pattern = args.get("glob")
        match_all = glob_pattern in (None, "", "**/*")
        basename = None if match_all else _recursive_basename(glob_pattern)
        required = _required_prefix(compiled_pattern)
        same_base = base is not None and root_is_dir and base == root
        if files is None:
            candidates_str: Iterator[tuple[str, str | None]] = ((str(p), None) for p in iter_files(root))
        else:
            sandbox = PathSandbox(root if root_is_dir else root.parent)
            resolved_root_str = str(sandbox.root)
            root_str, root_prefix = _root_prefix_pair(root)

            def _iter_passed_files() -> Iterator[tuple[str, str | None]]:
                for raw_path in files:
                    if secret_file_name(raw_path) is not None:
                        continue
                    if not root_is_dir:
                        candidate = Path(raw_path)
                        if candidate != root:
                            continue
                        if sandbox.contains(candidate) and candidate.is_file():
                            resolved_str = str(candidate.resolve(strict=False))
                            if secret_file_name(resolved_str) is None:
                                yield resolved_str, candidate.name
                        continue
                    rel_os = _clean_relative_str(root_str, root_prefix, raw_path, require_file=True)
                    if rel_os is not None:
                        resolved_str = os.path.join(resolved_root_str, rel_os)
                        if secret_file_name(resolved_str) is None:
                            yield resolved_str, (rel_os.replace("\\", "/") if "\\" in rel_os else rel_os)
                        continue
                    candidate = Path(raw_path)
                    if sandbox.contains(candidate) and candidate.is_file():
                        try:
                            resolved = candidate.resolve(strict=False)
                        except (OSError, RuntimeError):
                            continue
                        resolved_str = str(resolved)
                        if secret_file_name(resolved_str) is None:
                            yield resolved_str, None

            candidates_str = _iter_passed_files()
        utf8_decoder_factory = codecs.getincrementaldecoder("utf-8-sig")
        symbols_only = bool(args.get("symbols"))
        ref_buckets: dict[str, list[str]] = {"def": [], "import": [], "ref": []}
        if symbols_only or references_mode:
            from .symbols import symbol_definition_lines
        if references_mode:
            from .repo_map import classify_reference_line
        for count, (file_str, rel_posix) in enumerate(islice(candidates_str, MAX_SCAN_FILES + 1), 1):
            if count > MAX_SCAN_FILES:
                clipped = True
                break
            if match_all:
                matched_glob = True
            elif basename is not None and rel_posix is not None and "\\" not in rel_posix:
                matched_glob = _match_segment(rel_posix.rsplit("/", 1)[-1], basename)
            else:
                if rel_posix is None:
                    file_path = Path(file_str)
                    rel_posix = (file_path.relative_to(sandbox.root if files is not None else root).as_posix()
                                 if root_is_dir else file_path.name)
                matched_glob = matches(rel_posix, str(glob_pattern))
            if matched_glob:
                try:
                    file_path_obj = Path(file_str)
                    guard_sandbox = sandbox if files is not None else PathSandbox(root if root_is_dir else root.parent)
                    if check_hardlink_safety(file_path_obj, guard_sandbox, tool="search") is not None:
                        continue
                    assert_no_reparse_chain(file_path_obj, guard_sandbox)
                    if os.name != "nt" and hasattr(os, "O_NOFOLLOW"):
                        fd = os.open(file_str, os.O_RDONLY | os.O_NOFOLLOW)
                        try:
                            handle_ctx = os.fdopen(fd, "rb")
                        except Exception:
                            os.close(fd)
                            raise
                    else:
                        handle_ctx = open(file_str, "rb")
                    with handle_ctx as handle:
                        verify_opened_handle(handle, guard_sandbox, tool="search", check_secret=True)
                        data = handle.read(MAX_CONTENT + 1)
                    if b"\x00" not in data:
                        content_clipped = len(data) > MAX_CONTENT
                        clipped = clipped or content_clipped
                        try:
                            text = utf8_decoder_factory(errors="strict").decode(
                                data[:MAX_CONTENT], final=not content_clipped,
                            )
                        except UnicodeDecodeError:
                            decode_errors += 1
                            if len(bad_encoding_files) < 5:
                                shown = rel_posix if (same_base and rel_posix is not None) else display_path(Path(file_str), base)
                                bad_encoding_files.append(shown)
                            continue
                        # Mixed-size batches run in the reusable process. A C
                        # substring check avoids splitting and regex-scanning
                        # every line of negative files. Keep decoding and prefix
                        # limits above it so bad encodings and clips stay visible.
                        if required and required not in text:
                            continue
                        shown_path: str | None = rel_posix if (same_base and rel_posix is not None) else None
                        def_lines: set[int] | None = None
                        # Same physical line numbers as read(offset=...) and ripgrep.
                        physical = text.replace("\r\n", "\n").split("\n")
                        if not physical[-1]:
                            physical.pop()
                        for line_number, line in enumerate(physical, 1):
                            match = expression.search(line)
                            if match:
                                # A whole-file prefilter misses line anchors on interior lines.
                                if (symbols_only or references_mode) and def_lines is None:
                                    def_lines = symbol_definition_lines(Path(file_str), text)
                                if symbols_only and def_lines is not None and line_number not in def_lines:
                                    continue
                                clipped = clipped or len(line) > 2000
                                excerpt = _match_excerpt(line, match.start())
                                if len(results) == MAX_RESULTS and not references_mode:
                                    clipped = True
                                    break
                                if references_mode and sum(len(v) for v in ref_buckets.values()) >= MAX_RESULTS * 3:
                                    clipped = True
                                    break
                                if shown_path is None:
                                    shown_path = display_path(Path(file_str), base)
                                if references_mode:
                                    tag = classify_reference_line(
                                        line[:2000], is_def=(def_lines is not None and line_number in def_lines)
                                    )
                                    ref_buckets[tag].append(f"{shown_path}:{line_number}: [{tag}] {excerpt}")
                                else:
                                    results.append(f"{shown_path}:{line_number}:{excerpt}")
                        if ((not references_mode and len(results) >= MAX_RESULTS)
                                or (references_mode and sum(map(len, ref_buckets.values())) >= MAX_RESULTS * 3)):
                            clipped = True
                            break
                except OSError:
                    # A single removed/locked file is not a reason to abandon
                    # the remaining candidates. Keep partial evidence explicit.
                    skipped += 1
        if references_mode:
            combined = [*ref_buckets["def"], *ref_buckets["import"], *ref_buckets["ref"]]
            if len(combined) > MAX_RESULTS:
                clipped = True
            results = combined[:MAX_RESULTS]
        content = ("\n".join(results) or "未找到匹配内容") + ("\n[truncated: 搜索结果或扫描内容不完整]" if clipped else "")
        if clipped:
            matched_paths: list[str] = []
            for line in results:
                match = _MATCH_PATH_RE.match(line)
                if match:
                    matched_paths.append(match.group(1))
            if matched_paths:
                content += _dir_distribution_hint(
                    matched_paths,
                    anchor=base or root,
                    label="命中目录分布",
                    advice="可用 path 或 glob 缩小范围",
                )
            elif files is not None and not results:
                content += _dir_distribution_hint(
                    files,
                    anchor=base or root,
                    label="已扫描目录分布",
                    advice="请用 path 指定更具体的子目录继续",
                )
        if skipped:
            content += f'\n[truncated: 已跳过 {skipped} 个无法读取的文件；以上仅为可读部分，请换其他相关文件继续查找。]'
        if decode_errors:
            names = "、".join(bad_encoding_files) + (" 等" if decode_errors > len(bad_encoding_files) else "")
            content += f"\n[decode_error: 已跳过 {decode_errors} 个非合法 UTF-8 文件（{names}）；未对其进行文本匹配，请确认源文件编码。]"
        # 搜索是第三个内容出口：`read` 与 `run` 都脱敏了，这里不脱敏就等于
        # 用一句 `search("PASSWORD")` 绕开前两条。匹配行同样是文件原文。
        redacted = redact_with_notice(content)
        return Result(
            redacted,
            truncated=bool(clipped or skipped or decode_errors),
            raw_size=len(content),
            returned_size=len(redacted),
        )
    except Exception as exc:
        return Result(f"{type(exc).__name__}: {exc}", True, "search_error")
