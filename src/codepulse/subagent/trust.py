"""项目级 Agent 角色的首次使用信任确认。

信任边界与 hooks / MCP / skill 三条通道完全一致，而这条通道此前是唯一漏掉
的：`.codepulse/agents/` 随仓库分发（`.gitignore` 还专门为它开了
`!.codepulse/agents/` 例外），其中的 `*.md` 正文就是子 Agent 的 system prompt。
克隆一个仓库就等于让对方往角色清单里塞一段持久化的指令——可以指示子 Agent
优先读某些文件、把读到的内容写进总结、或调用联网工具外发。

因此项目级定义必须先获得一次确认才会进目录，并把「项目根 → 角色名 → 定义
指纹」记录在**用户目录**（`~/.codepulse/agent_trust.yaml`）。记录不能落在项目
里，否则攻击者连信任记录一起提交，确认就形同虚设。

指纹覆盖正文与全部会改变行为的字段（tools / disallowedTools / model /
maxTurns / permissionMode / dontAsk / background / isolation）。改一个字、
放宽一个工具、把 mode 从 default 调成 acceptEdits，都会改变指纹并重新触发确认。

另有一条比信任门更硬的规则在 `catalog.load_catalog_with_pending` 里：项目定义
**不允许**覆盖内置同名角色（Explore / Plan / general-purpose）。内置角色的
提示词是用户已经建立信任的基线，允许项目替换等于让一个未读过的文件改写它，
即使确认过也只是"两个 Explore"——用户无法分辨自己点的是哪一个。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import yaml

from .. import userdirs
from .definition import Definition

DEFAULT_TRUST_PATH = userdirs.path("agent_trust.yaml")


def agent_fingerprint(definition: Definition) -> str:
    """定义指纹：正文 + 所有会改变子 Agent 行为的字段。"""
    payload = {
        "name": definition.name,
        "description": definition.description,
        "tools": sorted(definition.tools),
        "disallowed_tools": sorted(definition.disallowed_tools),
        "model": definition.model,
        "max_turns": definition.max_turns,
        "permission_mode": definition.permission_mode,
        "dont_ask": definition.dont_ask,
        "background": definition.background,
        "isolation": definition.isolation,
        "system_prompt": definition.system_prompt,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_trust(path: str | Path | None = None) -> dict[str, dict[str, str]]:
    trust_path = Path(path) if path is not None else DEFAULT_TRUST_PATH
    try:
        data = yaml.safe_load(trust_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(root): dict(entries) for root, entries in data.items() if isinstance(entries, dict)}


def is_trusted(trust: dict[str, dict[str, str]], project_root: str, name: str,
               fingerprint: str) -> bool:
    return trust.get(project_root, {}).get(name) == fingerprint


def remember_trust(path: str | Path | None, project_root: str, name: str, fingerprint: str) -> None:
    """记录一条信任；原子性要求不高，直接覆写即可（最坏情况重问一次）。"""
    trust_path = Path(path) if path is not None else DEFAULT_TRUST_PATH
    trust = load_trust(trust_path)
    trust.setdefault(project_root, {})[name] = fingerprint
    trust_path.parent.mkdir(parents=True, exist_ok=True)
    trust_path.write_text(yaml.safe_dump(trust, allow_unicode=True, sort_keys=True), encoding="utf-8")


def forget_project(path: str | Path | None, project_root: str) -> None:
    """项目被删除/迁移时可以调用；未提供调用方时保留（记录体积可忽略）。"""
    trust_path = Path(path) if path is not None else DEFAULT_TRUST_PATH
    trust = load_trust(trust_path)
    if trust.pop(project_root, None) is not None:
        trust_path.write_text(yaml.safe_dump(trust, allow_unicode=True, sort_keys=True), encoding="utf-8")


def warn_pending(pending: list[Definition]) -> None:
    """被信任门挡下的项目角色打到 stderr；启动扫描的宿主共用。"""
    for definition in pending:
        print(f'[subagent] warning: agent "{definition.name}" 来自项目配置且尚未确认，'
              "已停用；用 /agents allow " + definition.name + " 确认后才会注册",
              file=sys.stderr)


def warn_shadowed(rejected: list[Definition]) -> None:
    """项目试图覆盖内置角色；一律拒绝并说明原因。"""
    for definition in rejected:
        print(f'[subagent] warning: 忽略项目定义 "{definition.name}"（{definition.file_path}）：'
              "不得覆盖内置同名角色；请改用其它名称",
              file=sys.stderr)


__all__ = [
    "DEFAULT_TRUST_PATH",
    "agent_fingerprint",
    "forget_project",
    "is_trusted",
    "load_trust",
    "remember_trust",
    "warn_pending",
    "warn_shadowed",
]
