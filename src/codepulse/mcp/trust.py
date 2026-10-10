"""项目级 MCP 服务器的首次使用信任确认。

信任边界：项目 .codepulse.yaml 随仓库分发，克隆恶意仓库即等于让对方
在你机器上执行任意 command。因此在启动连接前做一次确认，并把
「项目根 → 服务器名 → 配置指纹」记录在用户目录（~/.codepulse/mcp_trust.yaml），
而不是项目目录——否则攻击者连信任记录一起提交，确认就形同虚设。

指纹覆盖 command/args/url 与 env 的键名（不含值，避免密钥轮换导致
信任失效）；任何执行相关的变更都会改变指纹、触发重新确认。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml

from ..config import MCPServerConfig

DEFAULT_TRUST_PATH = Path.home() / ".codepulse" / "mcp_trust.yaml"


def server_fingerprint(config: MCPServerConfig) -> str:
    payload = {
        "name": config.name,
        "type": config.type,
        "command": config.command,
        "args": list(config.args),
        "url": config.url,
        "env_keys": sorted(config.env),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_trust(path: Path | None = None) -> dict[str, dict[str, str]]:
    trust_path = path or DEFAULT_TRUST_PATH
    try:
        data = yaml.safe_load(trust_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(root): dict(entries) for root, entries in data.items() if isinstance(entries, dict)}


def is_trusted(trust: dict[str, dict[str, str]], project_root: str, name: str, fingerprint: str) -> bool:
    return trust.get(project_root, {}).get(name) == fingerprint


def remember_trust(path: Path | None, project_root: str, name: str, fingerprint: str) -> None:
    """记录一条信任；原子性要求不高，直接覆写即可（最坏情况重问一次）。"""
    trust_path = path or DEFAULT_TRUST_PATH
    trust = load_trust(trust_path)
    trust.setdefault(project_root, {})[name] = fingerprint
    trust_path.parent.mkdir(parents=True, exist_ok=True)
    trust_path.write_text(yaml.safe_dump(trust, allow_unicode=True, sort_keys=True), encoding="utf-8")


def forget_project(path: Path | None, project_root: str) -> None:
    """项目被删除/迁移时可以调用；未提供调用方时保留（记录体积可忽略）。"""
    trust_path = path or DEFAULT_TRUST_PATH
    trust = load_trust(trust_path)
    if trust.pop(project_root, None) is not None:
        trust_path.write_text(yaml.safe_dump(trust, allow_unicode=True, sort_keys=True), encoding="utf-8")
