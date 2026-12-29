"""Skill 目录保留内置名称。其他同名技能按项目、用户、插件的顺序优先。"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List as _List, Protocol

from .parser import parse_skill_dir, warn
from .types import Skill, SkillSource

BUILTIN_DIR = Path(__file__).parent / "builtin"
# 系统工具不受 allowedTools 白名单约束（LoadSkill 还要靠它实现嵌套），
# 因此依赖检查时视为永远可引用。
SYSTEM_TOOL_NAMES = {"load_skill", "install_skill"}


class ToolLookup(Protocol):
    """Catalog 不依赖 tool 包：任何提供 get(name) 的注册中心都能做依赖检查。"""

    def get(self, name: str) -> Any: ...


@dataclass(frozen=True)
class ValidationIssue:
    skill_name: str
    tool_name: str


class Catalog:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._by_name: dict[str, Skill] = {}
        # 信任门上下文：由 load_catalog_with_pending 填写。带上下文的 reload()
        # 会重走信任拆分，未确认的项目级 Skill 只出现在 pending——2026-11-17
        # 审计 H-5：旧的 reload() 全量替换，install_skill 一次就把项目里从未
        # 确认的 Skill（含可执行 tool.json）放进可用清单，/skill allow 形同虚设。
        self.trust_path: Path | None = None
        self.work_dir: Path | None = None
        self.user_dir: Path | None = None
        self.pending: list[Skill] = []

    @classmethod
    def load(
        cls,
        work_dir: str | Path,
        *,
        user_dir: Path | None = None,
        trust_path: str | Path | None = None,
        allow_untrusted: bool = False,
    ) -> "Catalog":
        """Build a catalog from builtin, user, and project directories (fail-closed by default)."""
        from . import trust as skill_trust

        catalog = cls()
        if not allow_untrusted:
            catalog.trust_path = Path(trust_path) if trust_path is not None else skill_trust.DEFAULT_TRUST_PATH
        catalog.reload(work_dir, user_dir=user_dir, allow_untrusted=allow_untrusted)
        return catalog

    def register(self, skill: Skill) -> None:
        with self._lock:
            self._by_name[skill.meta.name] = skill

    def remove(self, name: str) -> None:
        with self._lock:
            self._by_name.pop(name, None)

    def get(self, name: str) -> Skill | None:
        with self._lock:
            return self._by_name.get(name)

    def list(self) -> _List[Skill]:
        with self._lock:
            return [self._by_name[name] for name in sorted(self._by_name)]

    def names(self) -> _List[str]:
        with self._lock:
            return sorted(self._by_name)

    def to_prompt_items(self) -> _List[tuple[str, str]]:
        """第一阶段注入用：只有名字和一句话描述，正文按需加载。"""
        return [(skill.meta.name, skill.meta.description) for skill in self.list()]

    def to_prompt_records(self) -> _List[dict[str, str]]:
        return [{'name': skill.meta.name, 'description': skill.meta.description,
                 'source': str(skill.source), 'path': str(Path(skill.source_dir) / 'SKILL.md')}
                for skill in self.list()]

    def replace_all(self, skills: _List[Skill]) -> None:
        """Reload 的原子替换：构造好新集合后一次性换掉内部状态。"""
        with self._lock:
            self._by_name = {skill.meta.name: skill for skill in skills}

    def reload(
        self,
        work_dir: str | Path,
        *,
        user_dir: Path | None = None,
        allow_untrusted: bool = False,
    ) -> None:
        """重扫三层目录；默认 fail-closed，未确认的项目级或远端可执行 Skill 停留在 pending。

        install_skill 与宿主共用同一个 catalog 对象，安装后靠这里刷新清单。
        先在本地完成信任过滤再原子替换，避免并发读者在窗口期看到未受信任的 Skill。
        """
        from . import trust as skill_trust

        scanned = scan_skills(work_dir, user_dir=user_dir)
        self.work_dir = Path(work_dir)
        if user_dir is not None:
            self.user_dir = user_dir
        if self.trust_path is None:
            if allow_untrusted:
                self.replace_all(scanned)
                self.pending = []
                return
            self.trust_path = skill_trust.DEFAULT_TRUST_PATH
        root = str(Path(self.work_dir).resolve())
        kept: list[Skill] = []
        pending: list[Skill] = []
        trust = skill_trust.load_trust(self.trust_path)
        for skill in scanned:
            approved = skill_trust.approved_skill(skill, trust, root, self.trust_path)
            if approved is None:
                pending.append(skill)
            else:
                kept.append(approved)
        self.replace_all(kept)
        self.pending = pending

    def validate_tools(self, registry: ToolLookup) -> _List[ValidationIssue]:
        """fail-fast 依赖检查：allowed_tools 引用的工具必须已注册。"""
        issues: list[ValidationIssue] = []
        with self._lock:
            skills = list(self._by_name.values())
        for skill in skills:
            for tool_name in skill.meta.allowed_tools:
                if tool_name in SYSTEM_TOOL_NAMES:
                    continue
                if registry.get(tool_name) is None:
                    issues.append(ValidationIssue(skill.meta.name, tool_name))
        return issues


def scan_skills(work_dir: str | Path, *, user_dir: Path | None = None,
                include_plugins: bool | None = None) -> list[Skill]:
    """按内置 → 已启用插件 → 用户级 → 项目级顺序扫描；单个目录解析失败跳过不阻断。"""
    skills: list[Skill] = []
    seen: dict[str, int] = {}
    _load_dir_into(skills, seen, BUILTIN_DIR, SkillSource.BUILTIN)
    if include_plugins is None:
        include_plugins = user_dir is None
    if include_plugins:
        from codepulse.plugins.store import PluginStore
        for plugin_skills_dir, approval in PluginStore().approved_components("skills"):
            loaded: list[Skill] = []
            _load_dir_into(loaded, {}, plugin_skills_dir, SkillSource.PLUGIN)
            if not approval.current():
                continue
            for skill in loaded:
                skill.plugin_approval = approval
                for spec in skill.tool_specs:
                    spec.plugin_approval = approval
            _merge_skills(skills, seen, loaded)
    from .. import userdirs
    for root, source in (
        (user_dir if user_dir is not None else userdirs.path("skills"), SkillSource.USER),
        (Path(work_dir) / ".codepulse" / "skills", SkillSource.PROJECT),
    ):
        _load_dir_into(skills, seen, root, source)
    return skills


_DIR_SKILLS_LOCK = threading.RLock()
_DIR_SKILLS_CACHE: dict[tuple[str, str, int], tuple[tuple[Any, ...], list[Skill]]] = {}


def _dir_skills_stamp(base: Path) -> tuple[Any, ...] | None:
    try:
        dir_st = base.stat()
    except OSError:
        return None
    if not base.is_dir():
        return None
    children = []
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        try:
            est = entry.stat().st_mtime_ns
            skill_md = entry / "SKILL.md"
            md_mt = skill_md.stat().st_mtime_ns if skill_md.is_file() else 0
            tool_json = entry / "tool.json"
            tj_mt = tool_json.stat().st_mtime_ns if tool_json.is_file() else 0
            children.append((entry.name, est, md_mt, tj_mt))
        except OSError:
            children.append((entry.name, 0, 0, 0))
    return (dir_st.st_mtime_ns, tuple(children))


def _load_dir_into(skills: list[Skill], seen: dict[str, int], base_dir: str | Path, source: SkillSource) -> None:
    base = Path(base_dir)
    stamp = _dir_skills_stamp(base)
    if stamp is None:
        return
    try:
        key = (str(base.resolve()), source.value, id(parse_skill_dir))
    except OSError:
        return
    with _DIR_SKILLS_LOCK:
        # Plugin approval covers the exact bytes. A timestamp can survive an update.
        cached = None if source is SkillSource.PLUGIN else _DIR_SKILLS_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            parsed = cached[1]
        else:
            parsed = None
    if parsed is None:
        parsed = []
        for candidate in sorted(base.iterdir()):
            if not candidate.is_dir():
                continue
            try:
                parsed.append(parse_skill_dir(candidate, source))
            except (OSError, UnicodeError, ValueError) as exc:
                warn(f"跳过 {candidate}：{exc}")
                continue
        if source is not SkillSource.PLUGIN:
            with _DIR_SKILLS_LOCK:
                _DIR_SKILLS_CACHE[key] = (stamp, parsed)
                while len(_DIR_SKILLS_CACHE) > 64:
                    _DIR_SKILLS_CACHE.pop(next(iter(_DIR_SKILLS_CACHE)))
    _merge_skills(skills, seen, parsed)


def _merge_skills(skills: list[Skill], seen: dict[str, int], parsed: list[Skill]) -> None:
    for skill in parsed:
        position = seen.get(skill.meta.name)
        if position is not None:
            if skills[position].source is SkillSource.BUILTIN:
                continue
            skills[position] = skill  # 同名覆盖：保留原位置，来源换成更高优先级
        else:
            seen[skill.meta.name] = len(skills)
            skills.append(skill)


def load_catalog(
    work_dir: str | Path,
    *,
    user_dir: Path | None = None,
    trust_path: str | Path | None = None,
    allow_untrusted: bool = False,
) -> Catalog:
    return Catalog.load(work_dir, user_dir=user_dir, trust_path=trust_path, allow_untrusted=allow_untrusted)


def load_catalog_with_pending(
    work_dir: str | Path, *, user_dir: Path | None = None, trust_path: str | Path | None = None
) -> tuple["Catalog", list[Skill]]:
    """扫描并按项目信任库拆分：未确认的项目级 Skill 不进目录，与待确认清单一并返回。

    与 hooks 信任门同构（见 hook/trust.py）：`.codepulse/skills` 随仓库分发，
    正文会注入对话、tool.json 是外部可执行脚本，确认前一律停用；信任记录
    只落在用户目录。内置与用户级 Skill 不经过信任门。

    返回的 catalog 带着信任上下文：之后任何一次 `reload()`（install_skill
    之后的清单刷新）都会重走同一套拆分，未确认的 Skill 只会回到 pending。
    """
    from . import trust as skill_trust

    catalog = Catalog()
    catalog.trust_path = Path(trust_path) if trust_path is not None else skill_trust.DEFAULT_TRUST_PATH
    catalog.reload(work_dir, user_dir=user_dir)
    return catalog, catalog.pending
