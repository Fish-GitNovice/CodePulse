"""标准库 Glob/Grep：有界搜索，不扫描依赖或版本控制目录。"""
from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .base import BaseTool, MAX_CONTENT, MAX_RESULTS, Result, schema
from ..hook.executor import _spawn_protected
from ..permission.sandbox import PathSandbox

IGNORED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__"}
MAX_SCAN_FILES = 10000


def matches(path: str, pattern: str) -> bool:
    """按路径段匹配，* 不跨目录，** 可匹配零个或多个目录。"""
    parts = path.replace("\\", "/").split("/")
    patterns = pattern.replace("\\", "/").removeprefix("./").split("/")
    def match(i: int, j: int) -> bool:
        if j == len(patterns):
            return i == len(parts)
        if patterns[j] == "**":
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return i < len(parts) and fnmatch.fnmatch(parts[i], patterns[j]) and match(i + 1, j + 1)
    return match(0, 0)


def iter_files(root: Path):
    if root.is_file():
        yield root
        return
    if not root.is_dir():
        raise FileNotFoundError(f"搜索路径不存在：{root}")
    def fail(error):
        raise error
    sandbox = PathSandbox(root)
    for directory, dirs, files in os.walk(root, onerror=fail, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in IGNORED_DIRS and sandbox.contains(Path(directory) / name))
        for name in sorted(files):
            candidate = Path(directory) / name
            if sandbox.contains(candidate):
                yield candidate


class Glob(BaseTool):
    name = "glob"
    read_only = True
    description = "按 glob 模式查找文件（如 **/*.py）。默认从工作目录搜索，最多返回 100 项；跳过 .git、.venv、node_modules 等依赖目录。"
    parameters = schema(["pattern"], pattern="相对于搜索根目录的 glob 模式", path="可选搜索目录，默认为当前工作目录")

    async def _execute(self, args: dict[str, Any]) -> Result:
        root = self.path(args.get("path", "."))
        results = []
        clipped = False
        for count, file in enumerate(iter_files(root), 1):
            relative = file.relative_to(root).as_posix() if root.is_dir() else file.name
            if matches(relative, args["pattern"]):
                if len(results) == MAX_RESULTS:
                    clipped = True
                    break
                results.append(str(file))
            if count >= MAX_SCAN_FILES:
                clipped = True
                break
            if count % 64 == 0:
                await asyncio.sleep(0)
        results.sort()
        return Result(("\n".join(results) or "未找到匹配文件") + ("\n[truncated: 文件数量或扫描上限]" if clipped else ""))


class Grep(BaseTool):
    name = "grep"
    read_only = True
    description = "用 Python 正则表达式搜索 UTF-8 文本内容，返回 文件:行号:内容。可选 path 范围、glob 文件过滤。最多 100 条，每文件扫描前 256 KiB；跳过二进制与依赖目录。"
    parameters = schema(["pattern"], pattern="Python 正则表达式", path="可选文件或目录，默认工作目录", glob="可选文件名过滤，如 **/*.py")

    async def _execute(self, args: dict[str, Any]) -> Result:
        # 正则在独立进程执行，灾难性回溯也能被 Registry 的超时终止。
        # 走 _spawn_protected：超时取消落在"进程已建、await 未返回"的窗口内时
        # 同样能回收 worker（bash / skill_tool 已是同样处理）。
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        proc = await _spawn_protected(asyncio.create_subprocess_exec(
            sys.executable, "-m", "codepulse.tool._grep_worker",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, **options,
        ))
        payload = {**args, "path": str(self.path(args.get("path", ".")))}
        try:
            stdout, stderr = await proc.communicate(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        if proc.returncode:
            return Result(f"搜索进程失败：{stderr.decode('utf-8', errors='replace')[:1000]}", True, "search_error")
        return Result(**json.loads(stdout.decode("utf-8")))


def grep_sync(args: dict[str, Any]) -> Result:
    """仅由有超时保护的独立进程调用。"""
    try:
        try:
            expression = re.compile(args["pattern"])
        except re.error as exc:
            return Result(f"正则表达式错误：{exc}", True, "invalid_regex")
        if len(args["pattern"]) > 1000:
            return Result("正则表达式超过 1000 字符上限", True, "size_limit")
        root = Path(args["path"])
        results = []
        clipped = False
        for count, file in enumerate(iter_files(root), 1):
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
                                results.append(f"{file}:{line_number}:{line[:2000]}")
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
