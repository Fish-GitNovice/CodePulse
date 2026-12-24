"""项目级 MCP 服务器的首次使用信任确认。

信任边界：项目 .codepulse.yaml 随仓库分发，克隆恶意仓库即等于让对方
在你机器上执行任意 command。因此在启动连接前做一次确认，并把
「项目根 → 服务器名 → 配置指纹」记录在用户目录（~/.codepulse/mcp_trust.yaml），
而不是项目目录——否则攻击者连信任记录一起提交，确认就形同虚设。

指纹覆盖 command/args/url 以及 env/headers 的**完整键值**。env 值本身就是
执行面的一部分（NODE_OPTIONS、PYTHONPATH、LD_PRELOAD 都能借一个"普通"启动
命令执行额外代码），HTTP header 也决定请求把数据带到哪里；只记键名会让项目
在保持键名不变、只改值时复用旧信任。指纹只以 SHA-256 落盘，不保存明文；
代价是密钥轮换会多确认一次——宁可多问，不可漏放。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path


from .. import trust_store
from ..config import MCPServerConfig
from ..child_env import is_credential
from .. import userdirs

DEFAULT_TRUST_PATH = userdirs.path("mcp_trust.yaml")
APP_ROOT = Path(__file__).resolve().parents[3]
BUNDLED_SERVERS: dict[str, tuple[str, ...]] = {
    "weather": ("mcp_servers/weather_server.py",),
    "comfyui": ("mcp_servers/comfyui_server.py",),
    "fetch": ("-m", "mcp_server_fetch"),
}


_BUNDLED_PYTHON_COMMANDS = frozenset({
    ".venv/Scripts/python.exe",
    ".venv/bin/python",
    ".venv/bin/python3",
})


def is_bundled_server(project: Path, config: MCPServerConfig) -> bool:
    """The app's own fixed MCP entrypoints share the trust of its running code."""
    return (
        project == APP_ROOT
        and config.type == "stdio"
        and config.name in BUNDLED_SERVERS
        and (config.command in _BUNDLED_PYTHON_COMMANDS or config.command == sys.executable)
        and config.args == BUNDLED_SERVERS[config.name]
        and not config.env
    )


def trusted_mcp_config(config: MCPServerConfig, cwd: str | Path, *, trust_path: str | Path | None = None) -> bool:
    """Return True when ``config`` is user-defined, bundled, or trusted for ``cwd``."""
    from ..config import project_mcp_server_names

    root = str(Path(cwd).resolve())
    if config.name not in project_mcp_server_names(root):
        return True
    if is_bundled_server(Path(root), config):
        return True
    trust = load_trust(trust_path)
    return is_trusted(trust, root, config.name, server_fingerprint(config))

# 确认框里对明显的凭据值做遮蔽；NODE_OPTIONS 这类能改变执行的变量照原样展示。
_SECRET_NAME = re.compile(r"(?:TOKEN|SECRET|PASS(?:WORD|WD)?|CREDENTIAL|AUTH|API[_-]?KEY)", re.I)


def _canonical_map(values: dict[str, str]) -> list[list[str]]:
    """稳定排序的键值对；键名和值都进入指纹。"""
    return [[str(key), str(value)] for key, value in sorted(values.items())]


def server_fingerprint(config: MCPServerConfig) -> str:
    payload = {
        "name": config.name,
        "type": config.type,
        "command": config.command,
        "args": list(config.args),
        "url": config.url,
        "env": _canonical_map(config.env),
        "headers": _canonical_map(config.headers),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _shown_value(name: str, value: str) -> str:
    return "***" if is_credential(name) or _SECRET_NAME.search(name) else value


def describe_config(config: MCPServerConfig) -> str:
    """给确认框看的完整启动/连接信息；明显是凭据的值只显示占位符。"""
    lines = []
    if config.type == "stdio":
        lines.append("命令：" + subprocess.list2cmdline([config.command, *config.args]))
    else:
        lines.append("地址：" + config.url)
    if config.env:
        lines.append("环境变量：")
        lines.extend(f"  {name}={_shown_value(name, value)}" for name, value in sorted(config.env.items()))
    if config.headers:
        lines.append("请求头：")
        lines.extend(f"  {name}: {_shown_value(name, value)}" for name, value in sorted(config.headers.items()))
    return "\n".join(lines)


def load_trust(path: Path | None = None) -> dict[str, dict[str, str]]:
    return trust_store.load(path or DEFAULT_TRUST_PATH)


def is_trusted(trust: dict[str, dict[str, str]], project_root: str, name: str, fingerprint: str) -> bool:
    return trust_store.is_trusted(trust, project_root, name, fingerprint)


def remember_trust(path: Path | None, project_root: str, name: str, fingerprint: str) -> None:
    trust_store.remember(path or DEFAULT_TRUST_PATH, project_root, name, fingerprint)


def forget_project(path: Path | None, project_root: str) -> None:
    """项目被删除/迁移时可以调用；未提供调用方时保留（记录体积可忽略）。"""
    trust_store.forget(path or DEFAULT_TRUST_PATH, project_root)
