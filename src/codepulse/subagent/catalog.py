"""Agent 角色目录：多来源加载 + 同名覆盖。

加载顺序 builtin → user → project，后加载的优先级更高，因此同名定义自然被
高优先级覆盖（项目级 > 用户级 > 内置级）。插件级恒为空，只保留枚举位。

**项目级定义要过信任门**（见 `trust.py`）：`.codepulse/agents/*.md` 随仓库分发，
正文就是子 Agent 的 system prompt，未确认前不进目录，只挂在 `Catalog.pending`
上供 `/agents allow` 确认。项目定义也不得覆盖内置同名角色——即使确认过，
"两个 Explore" 也让用户无法分辨自己点的是哪一个。

用户级定义不过信任门：那是用户自己机器上的文件，与 `~/.codepulse/permissions.yaml`
同级信任。单个文件解析失败只 stderr 警告并跳过，不影响其它定义，也不阻断启动。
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
        # 项目级未确认的定义：不进目录，但要让 `/agents allow` 看得到。
        self.pending: list[Definition] = []
        # 确认入口需要知道"记到哪个信任库、属于哪个项目"。
        self.trust_path: Path | None = None
        self.project_root: str = ""

    def add_all(self, definitions: list[Definition], source: Source) -> None:
        with self._lock:
            bucket = self._by_source.setdefault(source, [])
            for definition in definitions:
                lowered = definition.name.strip().lower()
                for existing in [key for key in self._defs if key.strip().lower() == lowered]:
                    if existing != definition.name:
                        del self._defs[existing]
                self._defs[definition.name] = definition
                bucket.append(definition)

    def resolve(self, name: str) -> Definition | None:
        if not name:
            return None
        with self._lock:
            direct = self._defs.get(name)
            if direct is None:
                lowered = name.strip().lower()
                direct = next((d for key, d in self._defs.items() if key.lower() == lowered), None)
        if direct is not None and direct.plugin_approval is not None and not direct.plugin_approval.current():
            return None
        return direct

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


def load_catalog(root: str | Path, *, user_dir: str | Path | None = None,
                 trust_path: str | Path | None = None) -> Catalog:
    """按 builtin → user → project 顺序加载；任何一层缺失都正常。

    项目级定义过信任门，未确认的只挂在 `catalog.pending` 上。这是唯一的安全
    默认：调用方不传 `trust_path` 时用的是 `~/.codepulse/agent_trust.yaml`，
    而不是"跳过确认"。
    """
    return load_catalog_with_pending(root, user_dir=user_dir, trust_path=trust_path)[0]


def load_catalog_with_pending(root: str | Path, *, user_dir: str | Path | None = None,
                              trust_path: str | Path | None = None,
                              include_plugins: bool | None = None) -> tuple[Catalog, list[Definition]]:
    """加载并拆分：未确认的项目级角色不进目录，与待确认清单一并返回。

    与 `skills/catalog.load_catalog_with_pending` 同构，区别是多一条硬规则：
    项目定义与内置角色同名时**直接丢弃**，既不进目录也不进待确认清单——
    允许它进清单就等于允许用户"确认"一次角色替换。
    """
    from . import trust as agent_trust

    catalog = Catalog()
    root_path = Path(root).resolve()
    builtin = builtin_definitions()
    catalog.add_all(builtin, Source.BUILTIN)
    builtin_names = {definition.name.lower() for definition in builtin}

    if include_plugins is None:
        include_plugins = user_dir is None
    if include_plugins:
        from codepulse.plugins.store import PluginStore
        for plugin_agents_dir, approval in PluginStore().approved_components("agents"):
            plugin_defs = [
                d for d in _load_from_dir(plugin_agents_dir, Source.PLUGIN)
                if d.name.lower() not in builtin_names
            ]
            if plugin_defs and approval.current():
                for definition in plugin_defs:
                    definition.plugin_approval = approval
                catalog.add_all(plugin_defs, Source.PLUGIN)

    home = Path(user_dir).expanduser() if user_dir is not None else Path.home()
    catalog.add_all(_load_from_dir(home / AGENTS_DIR, Source.USER), Source.USER)

    project_defs = _load_from_dir(root_path / AGENTS_DIR, Source.PROJECT)
    trust = agent_trust.load_trust(trust_path)
    project_root = str(root_path)

    kept: list[Definition] = []
    pending: list[Definition] = []
    shadowed: list[Definition] = []
    for definition in project_defs:
        if definition.name.lower() in builtin_names:
            shadowed.append(definition)
        elif agent_trust.is_trusted(trust, project_root, definition.name,
                                    agent_trust.agent_fingerprint(definition)):
            kept.append(definition)
        else:
            pending.append(definition)

    catalog.add_all(kept, Source.PROJECT)
    catalog.add_all([], Source.PLUGIN)
    catalog.pending = pending
    catalog.trust_path = Path(trust_path) if trust_path is not None else None
    catalog.project_root = project_root

    if pending:
        agent_trust.warn_pending(pending)
    if shadowed:
        agent_trust.warn_shadowed(shadowed)
    return catalog, pending


def confirm_pending(catalog: Catalog, name: str) -> Definition | None:
    """把一条待确认的项目定义写进信任库并加入目录；找不到返回 None。

    指纹在这里重算一次，确认的就是"此刻磁盘上这份内容"；之后文件再改，
    下次启动指纹对不上会重新回到待确认状态。
    """
    from . import trust as agent_trust

    target = next((item for item in catalog.pending if item.name.lower() == name.strip().lower()), None)
    if target is None:
        return None
    agent_trust.remember_trust(catalog.trust_path, catalog.project_root, target.name,
                               agent_trust.agent_fingerprint(target))
    catalog.pending = [item for item in catalog.pending if item.name != target.name]
    catalog.add_all([target], Source.PROJECT)
    return catalog.resolve(target.name)


__all__ = ["AGENTS_DIR", "Catalog", "confirm_pending", "load_catalog", "load_catalog_with_pending"]
