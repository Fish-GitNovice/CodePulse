"""项目级 Skill 的首次使用信任确认。

信任边界与 hooks / MCP 完全一致：`.codepulse/skills/` 随仓库分发，SKILL.md
是会注入对话的外部文本，tool.json 声明的专属工具是外部可执行脚本——克隆恶意
仓库就等于让对方往会话里塞任意指令、在你机器上跑任意命令。因此项目级 Skill
必须先获得一次确认才会进目录，并把「项目根 → Skill 名 → 配置指纹」记录在
**用户目录**（~/.codepulse/skill_trust.yaml）——不能记在项目里，否则攻击者
连信任记录一起提交，确认就形同虚设。

指纹覆盖 SKILL.md 正文、frontmatter 的 mode 与 allowedTools、以及每个
tool.json 工具的命令与参数约束；任何一处改动都会改变指纹、触发重新确认。
激活时复核正文。专属工具运行前还要从磁盘重读技能定义，复核脚本和当前授权。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import sys
from pathlib import Path

from .. import trust_store, userdirs
from ..project_scripts import script_hashes
from .types import Skill, SkillSource, ToolSpec

DEFAULT_TRUST_PATH = userdirs.path("skill_trust.yaml")
REMOTE_USER_TRUST_KEY = "__remote_user__"


def requires_trust(skill: Skill) -> bool:
    """Project skills and all remote-installed user skills require explicit approval."""
    return skill.source is SkillSource.PROJECT or (
        skill.source is SkillSource.USER and bool(getattr(skill, "is_remote_installed", False))
    )


@dataclass(frozen=True)
class ProjectSkillApproval:
    project_root: str
    path: Path
    name: str
    digest: str
    boundary_dir: Path | None = None
    skill_source: str = "project"

    def current(self, spec: ToolSpec) -> bool:
        from ..safe_paths import plain_child
        from .parser import parse_skill_dir

        try:
            if not is_trusted(load_trust(self.path), self.project_root, self.name, self.digest):
                return False
            root = self.boundary_dir if self.boundary_dir is not None else Path(self.project_root)
            directory = plain_child(root, Path(spec.base_dir).relative_to(root))
            plain_child(directory, Path("SKILL.md"))
            plain_child(directory, Path("tool.json"))
            live = parse_skill_dir(directory, SkillSource(self.skill_source), use_cache=False)
            return spec in live.tool_specs and skill_fingerprint(live, strict=True) == self.digest
        except (OSError, ValueError, RuntimeError):
            return False


def trust_key_for(skill: Skill, work_dir: str | Path | None) -> str:
    """Return the trust-store scope key for a project skill or remote-installed user skill."""
    if skill.source is SkillSource.USER and bool(getattr(skill, "is_remote_installed", False)):
        return REMOTE_USER_TRUST_KEY
    if work_dir is None:
        raise ValueError("缺少项目路径，无法确定 Skill 信任作用域")
    return str(Path(work_dir).resolve())


def approved_skill(skill: Skill, trust: dict[str, dict[str, str]], root: str, path: Path) -> Skill | None:
    if not requires_trust(skill):
        return skill
    is_remote_user = skill.source is SkillSource.USER
    trust_key = trust_key_for(skill, root)
    digest = skill_fingerprint(skill)
    if not is_trusted(trust, trust_key, skill.meta.name, digest):
        return None
    # The directory cache is shared across sessions and trust stores.
    approval = ProjectSkillApproval(
        trust_key,
        path.absolute(),
        skill.meta.name,
        digest,
        boundary_dir=Path(skill.source_dir).resolve().parent if is_remote_user else None,
        skill_source=skill.source.value,
    )
    return replace(skill, tool_specs=[replace(spec, project_approval=approval) for spec in skill.tool_specs])


def _script_hashes(base_dir: Path, command: list[str], *, strict: bool = False) -> dict[str, str]:
    """Hash local helper script files referenced in a Skill tool command."""
    root = base_dir.resolve()
    # Project skills live at <project>/.codepulse/skills/<name>; also hash relative
    # scripts located elsewhere inside <project> so `../../../scripts/tool.py` cannot evade tampering checks.
    project_boundary = root
    if root.parent.name.lower() == "skills" and root.parent.parent.name.lower() == ".codepulse":
        project_boundary = root.parent.parent.parent.resolve()
    return script_hashes(root, project_boundary, command, strict=strict)


def skill_fingerprint(skill: Skill, *, body: str | None = None, strict: bool = False) -> str:
    """计算项目级 Skill 的信任指纹。

    ``body`` 用于"磁盘现值"复核：信任批准时指纹取扫描快照，而 load_skill
    激活时会热读最新正文——把现值传进来重新计算，正文在批准后被改动过
    （git pull / 切分支 / 手改）就会得到不同指纹，激活被拒绝（2026-11-17
    审计 H-6）。默认取快照，保持批准路径的行为不变。
    """
    payload = {
        "meta": {**asdict(skill.meta), "allowed_tools": sorted(skill.meta.allowed_tools)},
        "body": skill.prompt_body if body is None else body,
        "tools": [
            {
                "name": spec.name,
                "command": list(spec.command),
                "description": spec.description,
                "input_schema": spec.input_schema,
                "scripts": _script_hashes(spec.base_dir, list(spec.command), strict=strict),
            }
            for spec in skill.tool_specs
        ],
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_trust(path: Path | None = None) -> dict[str, dict[str, str]]:
    return trust_store.load(path or DEFAULT_TRUST_PATH)


def is_trusted(trust: dict[str, dict[str, str]], project_root: str, name: str, fingerprint: str) -> bool:
    return trust_store.is_trusted(trust, project_root, name, fingerprint)


def verify_project_body(skill: Skill, body: str, *, trust_path: str | Path | None, work_dir: str | Path | None) -> None:
    """复核磁盘现行正文与已批准指纹；未信任或已被改动时抛 ValueError。"""
    if skill.source is SkillSource.PLUGIN:
        if skill.plugin_approval is None or not skill.plugin_approval.current() or body != skill.prompt_body:
            raise ValueError("插件已停用或发生变化，请重新加载并确认后再使用技能")
        return
    if not requires_trust(skill):
        return
    if skill.source is SkillSource.PROJECT and work_dir is None:
        raise ValueError(f"缺少项目路径，无法核验项目 Skill {skill.meta.name} 的信任状态")
    resolved_trust = Path(trust_path) if trust_path is not None else DEFAULT_TRUST_PATH
    trust = load_trust(resolved_trust)
    fingerprint = skill_fingerprint(skill, body=body, strict=True)
    root = trust_key_for(skill, work_dir)
    if not is_trusted(trust, root, skill.meta.name, fingerprint):
        raise ValueError(
            f"Skill {skill.meta.name} 的内容或配置在确认后被改动过（指纹不一致），"
            "已拒绝执行；确认新内容请运行 /skill allow " + skill.meta.name
        )


def remember_trust(path: Path | None, project_root: str, name: str, fingerprint: str) -> None:
    trust_store.remember(path or DEFAULT_TRUST_PATH, project_root, name, fingerprint)


def forget_project(path: Path | None, project_root: str) -> None:
    """项目被删除/迁移时可以调用；未提供调用方时保留（记录体积可忽略）。"""
    trust_store.forget(path or DEFAULT_TRUST_PATH, project_root)


def warn_pending(pending: list[Skill]) -> None:
    """把被信任门挡下的 Skill 打到 stderr；启动扫描的宿主共用。"""
    for skill in pending:
        _warn(f'skill "{skill.meta.name}" 来自项目配置且尚未确认，已停用；'
              "确认后才会注册（/skill allow 查看）")


def _warn(message: str) -> None:
    print(f"[skills] warning: {message}", file=sys.stderr)
