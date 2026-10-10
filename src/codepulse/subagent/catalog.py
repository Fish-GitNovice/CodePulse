"""Agent 角色目录：多来源加载 + 同名覆盖。

加载顺序 builtin → user → project，后加载的优先级更高，因此同名定义自然被
高优先级覆盖（项目级 > 用户级 > 内置级）。插件级恒为空，只保留枚举位。

单个文件解析失败只 stderr 警告并跳过，不影响其它定义，也不阻断启动。
"""

from __future__ import annotations

import threading
from pathlib import Path

from .definition import Definition, Source
from .embed import builtin_definitions, fork_definition
from .parser import parse_file, warn

AGENTS_DIR = ".codepulse/agents"


class Catalog:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._defs: dict[str, Definition] = {}
        self._by_source: dict[Source, list[Definition]] = {}

    def add_all(self, definitions: list[Definition], source: Source) -> None:
        with self._lock:
            bucket = self._by_source.setdefault(source, [])
            for definition in definitions:
                self._defs[definition.name] = definition
                bucket.append(definition)

    def resolve(self, name: str) -> Definition | None:
        if not name:
            return None
        with self._lock:
            direct = self._defs.get(name)
            if direct is not None:
                return direct
            # 角色名大小写不敏感：定义里写 Explore，模型可能给 explore。
            lowered = name.strip().lower()
            for key, definition in self._defs.items():
                if key.lower() == lowered:
                    return definition
        return None

    def list(self) -> list[Definition]:
        with self._lock:
            return sorted(self._defs.values(), key=lambda item: item.name.lower())

    def list_by_source(self, source: Source) -> list[Definition]:
        with self._lock:
            return list(self._by_source.get(source, []))

    def names(self) -> list[str]:
        return [definition.name for definition in self.list()]

    def fork_definition(self) -> Definition:
        return fork_definition()


def _load_from_dir(directory: Path, source: Source) -> list[Definition]:
    if not directory.is_dir():
        return []
    definitions: list[Definition] = []
    for path in sorted(directory.glob("*.md")):
        try:
            definitions.append(parse_file(path, source))
        except (OSError, ValueError) as exc:
            warn(f"skip {path}: {exc}")
    return definitions


def load_catalog(root: str | Path, *, user_dir: str | Path | None = None) -> Catalog:
    """按 builtin → user → project 顺序加载；任何一层缺失都正常。"""
    catalog = Catalog()
    catalog.add_all(builtin_definitions(), Source.BUILTIN)
    home = Path(user_dir).expanduser() if user_dir is not None else Path.home()
    catalog.add_all(_load_from_dir(home / AGENTS_DIR, Source.USER), Source.USER)
    catalog.add_all(_load_from_dir(Path(root).resolve() / AGENTS_DIR, Source.PROJECT), Source.PROJECT)
    catalog.add_all([], Source.PLUGIN)
    return catalog


__all__ = ["AGENTS_DIR", "Catalog", "load_catalog"]
