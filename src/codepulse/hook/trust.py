"""项目级 hooks 的首次使用信任确认。

信任边界与 MCP 完全相同：`.codepulse/hooks.yaml` 随仓库分发，克隆恶意仓库
就等于让对方在你机器上跑任意 shell 命令、向任意地址发数据，甚至把任意
prompt / 子 Agent 任务塞进你的会话。因此项目级规则里的 shell / http /
prompt / subagent 动作都必须先获得一次确认才会激活，并把「项目根 → 规则名 →
配置指纹」记录在**用户目录**（~/.codepulse/hook_trust.yaml）——不能记在项目
里，否则攻击者连信任记录一起提交，确认就形同虚设。

指纹覆盖动作的全部执行相关内容（shell 的命令、http 的 url/method/headers/
body、prompt 的正文、subagent 的代理名与任务文本）以及规则名与事件类型；
任何一处改动都会改变指纹、触发重新确认。
"""

from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path

from .rule import ACTION_HTTP, ACTION_PROMPT, ACTION_SHELL, ACTION_SUBAGENT, Rule
from .. import trust_store, userdirs
from ..project_scripts import script_hashes

DEFAULT_TRUST_PATH = userdirs.path("hook_trust.yaml")

# 四类动作都会产生用户可见、可被仓库控制的效果：shell 落进程、http 出网络、
# prompt 注入会话、subagent 启动带工具的代理。全部纳入信任门。
GATED_ACTIONS = frozenset({ACTION_SHELL, ACTION_HTTP, ACTION_PROMPT, ACTION_SUBAGENT})


def needs_trust(rule: Rule) -> bool:
    return rule.action.type in GATED_ACTIONS


def _hook_script_hashes(rule: Rule, *, strict: bool = False) -> dict[str, str]:
    """Hash local project script files referenced by a shell hook command."""
    if rule.action.shell is None or not rule.source:
        return {}
    source_path = Path(rule.source)
    if source_path.name != "hooks.yaml" or source_path.parent.name != ".codepulse":
        return {}
    project_root = source_path.parent.parent.resolve()
    try:
        tokens = shlex.split(rule.action.shell.command, posix=False)
    except ValueError:
        return {}
    return script_hashes(project_root, project_root, [token.strip('"\'') for token in tokens], strict=strict)


def rule_fingerprint(rule: Rule, *, strict: bool = False) -> str:
    # 触发条件与行为开关也在指纹内（2026-11-17 审计 P2-1）：改 `if:` 扩大触发面、
    # 加 `reject: true` 让 stdout 变成回灌模型的否决原因、调大 timeout、
    # 换 header 值（换数据去向），任何一处都必须重新确认。
    condition = rule.condition
    payload: dict = {
        "name": rule.name,
        "event": str(rule.event),
        "type": rule.action.type,
        "condition": None if condition is None else {
            "mode": condition.mode,
            # matcher 用 str() 归一化：四种实现（=exact / ~regex / !not / glob）
            # 的 __str__ 都还原成规则串写法，指纹与 YAML 写法解耦。
            "atoms": [[atom.field, str(atom.matcher)] for atom in condition.atoms],
        },
        "only_once": rule.only_once,
        "is_async": rule.is_async,
        "timeout": rule.timeout,
        "reject": rule.reject,
    }
    if rule.action.shell is not None:
        payload["command"] = rule.action.shell.command
        scripts = _hook_script_hashes(rule, strict=strict)
        if scripts:
            payload["scripts"] = scripts
    if rule.action.http is not None:
        http = rule.action.http
        # header 键值对都纳入指纹：键决定写什么头，值经常是静态 token，
        # 改动它等于换了数据去向（代价是轮换密钥要重新确认一次，
        # 宁可多问不可漏放）。
        payload.update({
            "url": http.url,
            "method": http.method,
            "headers": sorted(http.headers),
            "body": http.body,
        })
    if rule.action.prompt is not None:
        payload["text"] = rule.action.prompt.text
    if rule.action.subagent is not None:
        payload.update({
            "agent_name": rule.action.subagent.agent_name,
            "prompt": rule.action.subagent.prompt,
        })
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_trust(path: Path | None = None) -> dict[str, dict[str, str]]:
    return trust_store.load(path or DEFAULT_TRUST_PATH)


def is_trusted(trust: dict[str, dict[str, str]], project_root: str, name: str, fingerprint: str) -> bool:
    return trust_store.is_trusted(trust, project_root, name, fingerprint)


def project_approval_current(rule: Rule) -> bool:
    if rule.project_approval is None:
        return True
    root, path, expected = rule.project_approval
    current = load_trust(Path(path) if path is not None else None)
    return is_trusted(current, root, rule.name, expected) and rule_fingerprint(rule, strict=True) == expected


def remember_trust(path: Path | None, project_root: str, name: str, fingerprint: str) -> None:
    trust_store.remember(path or DEFAULT_TRUST_PATH, project_root, name, fingerprint)


def forget_project(path: Path | None, project_root: str) -> None:
    """项目被删除/迁移时可以调用；未提供调用方时保留（记录体积可忽略）。"""
    trust_store.forget(path or DEFAULT_TRUST_PATH, project_root)
