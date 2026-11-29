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
import os
import re
import subprocess
import tempfile
from pathlib import Path

import yaml

from ..config import MCPServerConfig
from ..mutations import file_lock
from .. import userdirs

DEFAULT_TRUST_PATH = userdirs.path("mcp_trust.yaml")
APP_ROOT = Path(__file__).resolve().parents[3]
BUNDLED_SERVERS: dict[str, tuple[str, ...]] = {
    "weather": ("mcp_servers/weather_server.py",),
    "fetch": ("-m", "mcp_server_fetch"),
}


def is_bundled_server(project: Path, config: MCPServerConfig) -> bool:
    """The app's own fixed MCP entrypoints share the trust of its running code."""
    return (
        project == APP_ROOT
        and config.type == "stdio"
        and config.name in BUNDLED_SERVERS
        and config.command == ".venv/Scripts/python.exe"
        and config.args == BUNDLED_SERVERS[config.name]
        and not config.env
    )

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
    return "***" if _SECRET_NAME.search(name) else value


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


def _write_trust_atomic(trust_path: Path, trust: dict[str, dict[str, str]]) -> None:
    trust_path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(trust, allow_unicode=True, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mcp_trust_", suffix=".tmp", dir=trust_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, trust_path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def remember_trust(path: Path | None, project_root: str, name: str, fingerprint: str) -> None:
    """记录一条信任：加文件锁并原子替换写入，避免并发丢数据或半截文件。"""
    trust_path = path or DEFAULT_TRUST_PATH
    trust_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(trust_path):
        trust = load_trust(trust_path)
        trust.setdefault(project_root, {})[name] = fingerprint
        _write_trust_atomic(trust_path, trust)


def forget_project(path: Path | None, project_root: str) -> None:
    """项目被删除/迁移时可以调用；未提供调用方时保留（记录体积可忽略）。"""
    trust_path = path or DEFAULT_TRUST_PATH
    trust_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(trust_path):
        trust = load_trust(trust_path)
        if trust.pop(project_root, None) is not None:
            _write_trust_atomic(trust_path, trust)
