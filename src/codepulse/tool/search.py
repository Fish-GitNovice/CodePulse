"""标准库 Glob/Grep：有界搜索，不扫描依赖或版本控制目录。"""
from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .base import BaseTool, MAX_CONTENT, MAX_RESULTS, Result, schema
from .search_cache import file_lists
from ..permission.sandbox import PathSandbox
from ..git_safety import inspection_environment

IGNORED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".codepulse",
                ".pytest_cache", ".ruff_cache", ".mypy_cache", ".tox", ".next"}
MAX_SCAN_FILES = 10000
MAX_PATH_LIST_BYTES = 4 * 1024 * 1024


def matches(path: str, pattern: str) -> bool:
    """按路径段匹配，* 不跨目录，** 可匹配零个或多个目录。

    与 permission/matcher.match_path 是两套**有意的**相近实现：这里允许
    `a/**` 命中 `a` 本身、并容忍 `./` 前缀；权限匹配不带这些宽容。语义改动
    必须两边一起评估，避免搜索口径与权限口径漂移。
    """
    parts = path.replace("\\", "/").split("/")
    patterns = pattern.replace("\\", "/").removeprefix("./").split("/")
    def match(i: int, j: int) -> bool:
        if j == len(patterns):
            return i == len(parts)
        if patterns[j] == "**":
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return i < len(parts) and fnmatch.fnmatch(parts[i], patterns[j]) and match(i + 1, j + 1)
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


def iter_files(root: Path):
    if root.is_file():
        yield root
        return
    if not root.is_dir():
        raise FileNotFoundError(f"搜索路径不存在：{root}")
    sandbox = PathSandbox(root)
    for candidate in file_lists.files(root, _iter_files_uncached, ignored=IGNORED_DIRS, limit=MAX_SCAN_FILES):
        # A cached name is never authority to access a path: links, deletions
        # and file contents can change even while the listing remains valid.
        if sandbox.contains(candidate) and candidate.is_file():
            yield candidate


def _iter_files_uncached(root: Path):
    sandbox = PathSandbox(root)
    # Git applies nested ignore files, negations and .git/info/exclude itself.
    # Spooling bounds Python memory and keeps directory traversal out of the UI.
    try:
        with tempfile.TemporaryFile() as output:
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            result = subprocess.run(["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "."],
                                    stdout=output, stderr=subprocess.DEVNULL, timeout=5,
                                    env=inspection_environment(), **options)
            if result.returncode == 0:
                output.seek(0)
                raw = output.read(MAX_PATH_LIST_BYTES + 1)
                if len(raw) > MAX_PATH_LIST_BYTES:
                    raise ValueError("Git 文件清单超过 4 MiB，请缩小搜索目录")
                seen = set()
                for item in raw.split(b"\0"):
                    if not item or item in seen:
                        continue
                    seen.add(item)
                    relative = Path(os.fsdecode(item))
                    candidate = root / relative
                    if not any(part in IGNORED_DIRS for part in relative.parts) and sandbox.contains(candidate) and candidate.is_file():
                        yield candidate
                return
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass  # Plain directories and machines without Git retain bounded walking.
    def fail(error):
        raise error
    for directory, dirs, files in os.walk(root, onerror=fail, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in IGNORED_DIRS and sandbox.contains(Path(directory) / name))
        for name in sorted(files):
            candidate = Path(directory) / name
            if sandbox.contains(candidate):
                yield candidate


class Glob(BaseTool):
    name = "find"
    read_only = True
    description = "按 glob 模式查找文件（如 **/*.py），最多返回 100 项，路径相对当前工作目录。Git 项目遵循忽略规则；跳过依赖、缓存和 CodePulse 运行目录。"
    parameters = schema(["pattern"], pattern="相对于搜索根目录的 glob 模式", path="可选搜索目录，默认为当前工作目录")

    async def _execute(self, args: dict[str, Any]) -> Result:
        root = self.path(args.get("path", "."))
        return await asyncio.to_thread(self._search, root, args["pattern"])

    def _search(self, root, pattern):
        results = []
        clipped = False
        for count, file in enumerate(iter_files(root), 1):
            relative = file.relative_to(root).as_posix() if root.is_dir() else file.name
            if matches(relative, pattern):
                if len(results) == MAX_RESULTS:
                    clipped = True
                    break
                results.append(display_path(file, self.cwd))
            if count >= MAX_SCAN_FILES:
                clipped = True
                break
        results.sort()
        return Result(("\n".join(results) or "未找到匹配文件") + ("\n[truncated: 文件数量或扫描上限]" if clipped else ""))


class Grep(BaseTool):
    name = "search"
    read_only = True
    description = "用 Python 正则搜索文本，返回 相对路径:行号:内容。可选 path、glob 过滤。最多 100 条，每文件扫描前 256 KiB；Git 项目遵循忽略规则，跳过二进制、依赖和运行目录。"
    parameters = schema(["pattern"], pattern="Python 正则表达式", path="可选文件或目录，默认工作目录", glob="可选文件名过滤，如 **/*.py")

    async def _execute(self, args: dict[str, Any]) -> Result:
        from .search_worker import search_pool

        root = self.path(args.get("path", "."))
        try:
            files = await asyncio.to_thread(lambda: [str(path) for path in iter_files(root)])
        except Exception as exc:
            return Result(f"{type(exc).__name__}: {exc}", True, "search_error")
        payload = {**args, "path": str(self.path(str(root))), "base": str(self.cwd)}
        return await search_pool().execute(payload, files)


def grep_sync(args: dict[str, Any], files=None) -> Result:
    """仅由有超时保护的独立进程调用。"""
    try:
        try:
            expression = re.compile(args["pattern"])
        except re.error as exc:
            return Result(f"正则表达式错误：{exc}", True, "invalid_regex")
        if len(args["pattern"]) > 1000:
            return Result("正则表达式超过 1000 字符上限", True, "size_limit")
        root = Path(args["path"])
        # 结果路径的展示基准（当前工作目录）；直接调用 grep_sync 的测试与
        # 旧调用方不带该键，回退绝对路径。
        base = Path(args["base"]) if args.get("base") else None
        results = []
        clipped = False
        if files is None:
            candidates = iter_files(root)
        else:
            sandbox = PathSandbox(root if root.is_dir() else root.parent)
            candidates = (Path(path) for path in files
                          if sandbox.contains(path) and Path(path).is_file()
                          and (root.is_dir() or Path(path) == root))
        for count, file in enumerate(candidates, 1):
            relative = file.relative_to(root).as_posix() if root.is_dir() else file.name
            if matches(relative, args.get("glob", "**/*")):
                def read():
                    with file.open("rb") as handle:
                        return handle.read(MAX_CONTENT + 1)
                try:
                    data = read()
                    if b"\x00" not in data:
                        clipped = clipped or len(data) > MAX_CONTENT
                        text = data[:MAX_CONTENT].decode("utf-8-sig", errors="replace")
                        for line_number, line in enumerate(text.splitlines(), 1):
                            if len(line) > 2000:
                                clipped = True
                            if expression.search(line[:2000]):
                                if len(results) == MAX_RESULTS:
                                    clipped = True
                                    break
                                results.append(f"{display_path(file, base)}:{line_number}:{line[:2000]}")
                        if len(results) == MAX_RESULTS:
                            clipped = True
                            break
                except OSError as exc:
                    return Result(f"读取搜索文件失败：{file}: {exc}", True, "read_error")
            if count >= MAX_SCAN_FILES:
                clipped = True
                break
        return Result(("\n".join(results) or "未找到匹配内容") + ("\n[truncated: 搜索结果或扫描内容不完整]" if clipped else ""))
    except Exception as exc:
        return Result(f"{type(exc).__name__}: {exc}", True, "search_error")
