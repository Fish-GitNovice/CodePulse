"""Load instruction layers; includes cannot escape their owning root."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

MAX_INCLUDE_DEPTH = 5
MAX_INSTRUCTION_BYTES = 1_000_000


@dataclass(frozen=True)
class InstructionSource:
    path: Path
    boundary: Path
    scope: str


def discover_instructions(work_dir: str | Path, *, user_dir: str | Path | None = None) -> list[InstructionSource]:
    root = Path(work_dir).resolve()
    user = Path(user_dir or Path.home() / ".codepulse").resolve()
    sources = [InstructionSource(root / "CODEPULSE.md", root, "project"),
               InstructionSource(root / ".codepulse" / "CODEPULSE.md", root, "project-local"),
               InstructionSource(user / "CODEPULSE.md", user, "user")]
    return [source for source in sources if source.path.is_file()]


def load_instructions(work_dir: str | Path, *, user_dir: str | Path | None = None, max_depth: int = MAX_INCLUDE_DEPTH) -> str:
    remaining = MAX_INSTRUCTION_BYTES

    def expand(path: Path, boundary: Path, depth: int, visited: set[Path]) -> str:
        nonlocal remaining
        try:
            path = path.resolve()
            if not path.is_relative_to(boundary):
                return f"<!-- @include 路径超出允许范围，已跳过: {path} -->"
            if path in visited:
                return f"<!-- @include 检测到环路，已跳过: {path} -->"
            if remaining <= 0:
                return f"<!-- 指令内容超过大小上限，已跳过: {path} -->"
            with path.open("rb") as handle:
                data = handle.read(remaining + 1)
            if len(data) > remaining:
                return f"<!-- 指令内容超过大小上限，已跳过: {path} -->"
            remaining -= len(data)
            if b"\x00" in data[:512]:
                return f"<!-- @include 二进制文件，已跳过: {path} -->"
            content = data.decode("utf-8-sig")
        except (OSError, UnicodeError, ValueError, RuntimeError):
            return ""
        visited = visited | {path}
        result: list[str] = []
        fence: str | None = None
        for line in content.splitlines():
            stripped = line.strip()
            marker = re.match(r"^(`{3,}|~{3,})", stripped)
            if marker:
                run = marker.group(1)
                if fence is None:
                    fence = run
                elif run[0] == fence[0] and len(run) >= len(fence):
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
    for source in discover_instructions(work_dir, user_dir=user_dir):
        content = expand(source.path, source.boundary, 1, set())
        if content.strip():
            parts.append(f"<!-- instruction source: {source.path} ({source.scope}) -->\n{content}")
    return "\n\n---\n\n".join(parts)
