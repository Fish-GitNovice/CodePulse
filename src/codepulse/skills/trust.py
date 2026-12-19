"""项目级 Skill 的首次使用信任确认。

信任边界与 hooks / MCP 完全一致：`.codepulse/skills/` 随仓库分发，SKILL.md
是会注入对话的外部文本，tool.json 声明的专属工具是外部可执行脚本——克隆恶意
仓库就等于让对方往会话里塞任意指令、在你机器上跑任意命令。因此项目级 Skill
必须先获得一次确认才会进目录，并把「项目根 → Skill 名 → 配置指纹」记录在
**用户目录**（~/.codepulse/skill_trust.yaml）——不能记在项目里，否则攻击者
连信任记录一起提交，确认就形同虚设。

指纹覆盖 SKILL.md 正文、frontmatter 的 mode 与 allowedTools、以及每个
tool.json 工具的命令与参数约束；任何一处改动都会改变指纹、触发重新确认。
指纹取的是启动扫描时的缓存正文：会话内热加载的正文改动要到下次启动重扫
才会重新触发确认，与 hooks「重载时重验」的粒度一致。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from .. import trust_store, userdirs
from .types import Skill

DEFAULT_TRUST_PATH = userdirs.path("skill_trust.yaml")


def _script_hashes(base_dir: Path, command: list[str]) -> dict[str, str]:
    """Hash local helper script files referenced in a Skill tool command."""
    hashes: dict[str, str] = {}
    root = base_dir.resolve()
    # Project skills live at <project>/.codepulse/skills/<name>; also hash relative
    # scripts located elsewhere inside <project> so `../../../scripts/tool.py` cannot evade tampering checks.
    project_boundary = root
    if root.parent.name.lower() == "skills" and root.parent.parent.name.lower() == ".codepulse":
        project_boundary = root.parent.parent.parent.resolve()
    for token in command:
        if not token or token.startswith("-"):
            continue
        candidate = Path(token)
        target = candidate if candidate.is_absolute() else (root / candidate)
        try:
            resolved = target.resolve()
            if resolved.is_file() and (resolved.is_relative_to(root) or resolved.is_relative_to(project_boundary)):
                hashes[token] = hashlib.sha256(resolved.read_bytes()).hexdigest()
        except OSError:
            continue
    return hashes


def skill_fingerprint(skill: Skill, *, body: str | None = None) -> str:
    """计算项目级 Skill 的信任指纹。

    ``body`` 用于"磁盘现值"复核：信任批准时指纹取扫描快照，而 load_skill
    激活时会热读最新正文——把现值传进来重新计算，正文在批准后被改动过
    （git pull / 切分支 / 手改）就会得到不同指纹，激活被拒绝（2026-11-17
    审计 H-6）。默认取快照，保持批准路径的行为不变。
    """
    payload = {
        "name": skill.meta.name,
        "mode": skill.meta.mode,
        "allowed_tools": sorted(skill.meta.allowed_tools),
        "body": skill.prompt_body if body is None else body,
        "tools": [
            {
                "name": spec.name,
                "command": list(spec.command),
                "description": spec.description,
                "input_schema": spec.input_schema,
                "scripts": _script_hashes(spec.base_dir, list(spec.command)),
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
    from .types import SkillSource

    if skill.source is not SkillSource.PROJECT or trust_path is None or work_dir is None:
        return
    trust = load_trust(Path(trust_path))
    fingerprint = skill_fingerprint(skill, body=body)
    root = str(Path(work_dir).resolve())
    if not is_trusted(trust, root, skill.meta.name, fingerprint):
        raise ValueError(
            f"Skill {skill.meta.name} 的正文在确认后被改动过（指纹不一致），"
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
