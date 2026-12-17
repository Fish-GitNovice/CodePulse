"""Load instruction layers; includes cannot escape their owning root."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from ..permission.rule import secret_file_name
from ..prompt.budget import INSTRUCTION_BYTES, bounded_text
from ..secret_guard import redact
from ..userdirs import home as user_home

MAX_INCLUDE_DEPTH = 5
MAX_INSTRUCTION_BYTES = INSTRUCTION_BYTES
MAX_SOURCE_BYTES = 8_000


@dataclass(frozen=True)
class InstructionSource:
    path: Path
    boundary: Path
    scope: str


def discover_instructions(work_dir: str | Path, *, user_dir: str | Path | None = None,
                          target_path: str | Path | None = None, scoped_only: bool = False) -> list[InstructionSource]:
    root = Path(work_dir).resolve()
    user = Path(user_dir or user_home()).resolve()
    sources = [] if scoped_only else [InstructionSource(root / "CODEPULSE.md", root, "project"),
               InstructionSource(root / "AGENTS.md", root, "project"),
               InstructionSource(root / ".codepulse" / "CODEPULSE.md", root, "project-local"),
               InstructionSource(root / ".codepulse" / "AGENTS.md", root, "project-local"),
               InstructionSource(user / "CODEPULSE.md", user, "user"),
               InstructionSource(user / "AGENTS.md", user, "user")]
    if target_path is not None:
        target = Path(target_path)
        target = (target if target.is_absolute() else root / target).resolve()
        directory = target if target.is_dir() else target.parent
        if directory.is_relative_to(root):
            directories = []
            while directory != root:
                directories.append(directory)
                directory = directory.parent
            for directory in reversed(directories):
                sources.extend(InstructionSource(directory / name, root, 'directory:' + str(directory))
                               for name in ('CODEPULSE.md', 'AGENTS.md'))
    return [source for source in sources if source.path.is_file()]


def load_instructions(work_dir: str | Path, *, user_dir: str | Path | None = None,
                      max_depth: int = MAX_INCLUDE_DEPTH, target_path: str | Path | None = None,
                      scoped_only: bool = False, budget_bytes: int = MAX_INSTRUCTION_BYTES,
                      strict: bool = False) -> str:
    remaining = budget_bytes

    def expand(path: Path, boundary: Path, depth: int, visited: set[Path]) -> str:
        nonlocal remaining
        try:
            path = path.resolve()
            if not path.is_relative_to(boundary):
                return f"<!-- @include 路径超出允许范围，已跳过: {path} -->"
            if depth > 1 and secret_file_name(str(path)):
                return f"<!-- @include 凭据文件已跳过: {path.name} -->"
            if path in visited:
                return f"<!-- @include 检测到环路，已跳过: {path} -->"
            if remaining <= 0:
                return f"<!-- 指令内容超过大小上限，已跳过: {path} -->"
            limit = min(remaining, MAX_SOURCE_BYTES)
            with path.open("rb") as handle:
                data = handle.read(limit + 1)
            truncated = len(data) > limit
            data = data[:limit]
            remaining -= len(data)
            if b"\x00" in data[:512]:
                return f"<!-- @include 二进制文件，已跳过: {path} -->"
            import codecs
            decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="strict")
            content = decoder.decode(data, final=not truncated)
            if truncated:
                content += f'\n[指令截断：{path} 超过注入预算，修改前必须分段读取完整适用规范。]'
        except (OSError, UnicodeError, ValueError, RuntimeError):
            if strict:
                raise
            return ""
        visited = visited | {path}
        result: list[str] = []
        fence: str | None = None
        for line in content.splitlines():
            stripped = line.strip()
            marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
            if marker:
                run, rest = marker.group(1), marker.group(2)
                if fence is None:
                    # CommonMark 4.5：反引号开围栏的 info string 不能再包含反引号，避免把单行 ```code``` 误判成围栏。
                    if run[0] == "`" and "`" in rest:
                        pass
                    else:
                        fence = run
                        result.append(line)
                        continue
                elif run[0] == fence[0] and len(run) >= len(fence) and not rest.strip():
                    fence = None
                    result.append(line)
                    continue
            match = re.fullmatch(r"@include\s+(.+)|@(\.?[./\\].+)", stripped) if fence is None else None
            if match is None:
                result.append(line)
                continue
            target = match.group(1) or match.group(2)
            if depth >= max_depth:
                result.extend([line, f"<!-- @include 超过最大嵌套深度，已跳过: {target.strip()} -->"])
                continue
            result.append(expand(path.parent / target.strip().strip('"'), boundary, depth + 1, visited))
        return "\n".join(result)

    parts = []
    for source in discover_instructions(work_dir, user_dir=user_dir, target_path=target_path, scoped_only=scoped_only):
        content = expand(source.path, source.boundary, 1, set())
        if content.strip():
            parts.append(f"<!-- instruction source: {source.path} ({source.scope}) -->\n{content}")
    joined, _ = redact("\n\n---\n\n".join(parts))
    return bounded_text(joined, budget_bytes, '项目指令')
