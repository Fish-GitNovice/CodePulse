"""Shared self-diagnostics (/doctor): environment, logs, configs, and live MCP probes."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import sys

import yaml

from .config import (
    ConfigError,
    load as load_config,
    load_mcp_servers,
    project_mcp_server_names,
    user_config_path,
)
from .mcp import MCPManager
from .mcp.catalog_cache import resolve_catalog_path
from .mcp.trust import DEFAULT_TRUST_PATH, is_bundled_server, trusted_mcp_config
from .secret_guard import redact
from .shell_runtime import which_without_cwd
from .userdirs import path as user_path

_LOG = logging.getLogger(__name__)

# 工具服务的三种来源（设置页与自检报告共用）：
# bundled = 随应用分发的固定入口；project = 当前项目 .codepulse.yaml；
# user = 用户级 config.yaml（跨项目共享，连接时无需确认）。
MCP_ORIGIN_LABELS = {"bundled": "自带服务", "project": "项目级服务", "user": "用户级服务"}


def default_log_path(log_dir: Path | str | None = None) -> Path:
    """Return the default diagnostic log file path without requiring Qt."""
    base = Path(log_dir) if log_dir is not None else user_path("logs")
    return base / "desktop.log"


def read_recent_log_issues(log_path: Path | str | None = None, *, max_lines: int = 8) -> list[str]:
    """Return the most recent warning/error entries from the diagnostic log."""
    path = Path(log_path) if log_path is not None else default_log_path()
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > 65536:
                handle.seek(size - 65536)
            raw = handle.read().decode("utf-8", "replace")
        if size > 65536 and "\n" in raw:
            raw = raw.split("\n", 1)[1]
    except OSError:
        return []
    issues = [
        redact(line.strip())[0][:220]
        for line in raw.splitlines()
        if any(tag in line for tag in ("[WARNING]", "[ERROR]", "[CRITICAL]"))
    ]
    return issues[-max_lines:]


def mcp_transport_summary(config) -> str:
    """Format a compact, credential-redacted transport summary for a configured MCP server."""
    if config.type == "stdio":
        return redact("stdio · " + " ".join([config.command, *config.args]))[0]
    return redact(f"http · {config.url}")[0]


def mcp_server_origins(
    project,
    *,
    user_config=None,
    configs=None,
    is_bundled=None,
    loader=None,
) -> dict[str, str]:
    """Label each configured MCP server with its origin: bundled, project, or user."""
    project_root = Path(project).resolve()
    project_names = project_mcp_server_names(project_root)
    origins: dict[str, str] = {}
    check_bundled = is_bundled_server if is_bundled is None else is_bundled
    load_fn = load_mcp_servers if loader is None else loader
    if configs is None:
        configs = load_fn(project_root, user_config=user_config, include_disabled=True)
    for config in configs:
        if check_bundled(project_root, config):
            origins[config.name] = "bundled"
        elif config.name in project_names:
            origins[config.name] = "project"
        else:
            origins[config.name] = "user"
    return origins


async def probe_mcp_server(
    config,
    cwd,
    *,
    trust_path=None,
    allow_untrusted: bool = False,
) -> tuple[bool, str, str]:
    """Connect one MCP server temporarily and return ``(ok, badge_summary, detail)``."""
    if not allow_untrusted and not trusted_mcp_config(config, cwd, trust_path=trust_path):
        return (
            False,
            "未信任 · 已跳过连接",
            f"{config.name} 来自项目配置且尚未信任，请先确认「信任此服务」后再测试连接。",
        )
    manager = MCPManager(
        [config],
        cwd=cwd,
        catalog_path=resolve_catalog_path(trust_path or DEFAULT_TRUST_PATH),
    )
    try:
        tools = await manager.connect_one(config, force=True)
        if tools:
            names = "、".join(tool.name for tool in tools)
            return (
                True,
                f"已连接 · {len(tools)} 个工具",
                f"{config.name} 连接成功，提供 {len(tools)} 个工具：{names}",
            )
        reason = redact(str(manager.errors.get(config.name) or "没有返回可用工具"))[0]
        _LOG.warning("MCP probe failed for %s: %s", config.name, reason)
        return False, f"连接失败 · {reason}", f"{config.name} 连接失败：{reason}"
    except Exception as exc:
        reason = redact(f"{type(exc).__name__}: {exc}")[0]
        _LOG.warning("MCP probe errored for %s: %s", config.name, reason)
        return False, f"连接失败 · {reason}", f"{config.name} 验证失败：{reason}"
    finally:
        await manager.close()


def resolve_stdio_command(project_root: Path, command: str, *, env: dict[str, str] | None = None) -> str | None:
    """Resolve an MCP stdio command against PATH (without CWD shadowing) or explicit path."""
    search_path = env["PATH"] if env and "PATH" in env else os.environ.get("PATH")
    if "/" in command or "\\" in command or (os.name == "nt" and ":" in command):
        path = Path(command)
        candidate = str(path if path.is_absolute() else project_root / path)
        return which_without_cwd(candidate, path=search_path) or (candidate if Path(candidate).is_file() else None)
    return which_without_cwd(command, path=search_path)


def describe_yaml_file(path: Path, *, check_model_config: bool = False) -> str:
    """Validate existence, YAML syntax, mapping structure, and optional model config."""
    if not path.is_file():
        return "不存在"
    try:
        from . import bounded_yaml

        parsed = bounded_yaml.load(path)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        return f"读取或 YAML 语法错误：{redact(str(exc))[0]}"
    if parsed is not None and not isinstance(parsed, dict):
        return "格式错误（根节点必须是 YAML 映射）"
    if check_model_config:
        try:
            load_config(path)
        except ConfigError as exc:
            return f"存在但模型配置有误：{redact(str(exc))[0]}"
    return "正常"


def default_stderr_status() -> str:
    """Describe current stderr availability in a GUI-agnostic way."""
    err = sys.stderr
    if err is None:
        return "未挂载（None）"
    if type(err).__name__ == "_StderrLoggerStream":
        return "已接管并写入 desktop.log"
    return "标准错误流可用"


def parse_doctor_mode(arguments: str) -> bool | None:
    """Parse ``/doctor [quick]`` arguments; returns ``probe_mcp`` or ``None`` if invalid."""
    mode = arguments.strip().lower()
    if mode == "":
        return True
    if mode == "quick":
        return False
    return None


DOCTOR_USAGE = (
    "用法：/doctor [quick]\n"
    "  /doctor       运行完整自检（含并发探测已启用的 MCP 服务）\n"
    "  /doctor quick 仅检查运行环境、诊断日志与本地配置，不连接 MCP"
)


async def run_doctor_check(
    project: Path | str,
    *,
    user_config: Path | str | None = None,
    log_dir: Path | str | None = None,
    log_path: Path | str | None = None,
    stderr_status: str | None = None,
    active_cwd: Path | str | None = None,
    model_name: str = "",
    permission_mode: str = "",
    probe_mcp: bool = True,
    trust_path: Path | str | None = None,
) -> tuple[str, list[tuple[str, str]]]:
    """Collect host, config, log, and MCP diagnostics for Desktop, TUI, and CLI."""
    project_root = Path(project).resolve()
    exec_cwd = Path(active_cwd).resolve() if active_cwd else project_root
    exe_name = Path(sys.executable).name
    gui_note = "（无控制台 GUI 模式）" if exe_name.lower().startswith("pythonw") else ""
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

    lines = [
        "CodePulse 自检报告：",
        "【运行环境】",
        f"  Python   : {py_ver} · {sys.executable}{gui_note}",
        f"  stderr   : {stderr_status if stderr_status is not None else default_stderr_status()}",
        f"  项目目录 : {project_root}",
    ]
    if exec_cwd != project_root:
        lines.append(f"  执行目录 : {exec_cwd}")
    if model_name:
        lines.append(f"  当前模型 : {model_name}")
    if permission_mode:
        lines.append(f"  权限模式 : {permission_mode}")

    user_cfg = user_config_path(user_config)
    proj_cfg = project_root / ".codepulse.yaml"
    resolved_log_file = Path(log_path) if log_path is not None else default_log_path(log_dir)
    lines.extend([
        "【配置与日志】",
        f"  用户配置 : {user_cfg}（{describe_yaml_file(user_cfg, check_model_config=True)}）",
        f"  项目配置 : {proj_cfg}（{describe_yaml_file(proj_cfg)}）",
        f"  诊断日志 : {resolved_log_file}（{'存在' if resolved_log_file.is_file() else '尚未生成'}）",
    ])
    recent_issues = read_recent_log_issues(resolved_log_file, max_lines=5)
    if recent_issues:
        lines.append("  最近告警/报错：")
        lines.extend(f"    - {entry}" for entry in recent_issues)
    else:
        lines.append("  最近告警/报错：无")

    servers = load_mcp_servers(project_root, user_config=user_config, include_disabled=True)
    origins = mcp_server_origins(project_root, user_config=user_config, configs=servers)
    lines.append(f"【MCP 工具服务（{len(servers)}）】")
    summary: list[tuple[str, str]] = []

    if not servers:
        lines.append("  （未配置 MCP 服务）")
        return "\n".join(lines), summary

    enabled_servers = [cfg for cfg in servers if cfg.enabled]
    probe_results: dict[str, tuple[bool, str, str]] = {}
    if probe_mcp and enabled_servers:
        outcomes = await asyncio.gather(
            *(probe_mcp_server(cfg, project_root, trust_path=trust_path) for cfg in enabled_servers),
            return_exceptions=True,
        )
        for cfg, outcome in zip(enabled_servers, outcomes):
            if isinstance(outcome, Exception):
                reason = redact(f"{type(outcome).__name__}: {outcome}")[0]
                probe_results[cfg.name] = (False, f"连接失败 · {reason}", f"{cfg.name} 验证失败：{reason}")
            else:
                probe_results[cfg.name] = outcome

    for cfg in servers:
        origin_label = MCP_ORIGIN_LABELS.get(origins.get(cfg.name, "project"), "项目级服务")
        transport = mcp_transport_summary(cfg)
        if not cfg.enabled:
            lines.append(f"  - {cfg.name} [{origin_label}] · 已停用 · {transport}")
            continue
        if cfg.type == "stdio":
            resolved = resolve_stdio_command(project_root, cfg.command, env=cfg.env)
            cmd_hint = "" if resolved else f"（未在 PATH 中找到命令 `{cfg.command}`）"
        else:
            cmd_hint = ""
        if cfg.name in probe_results:
            ok, badge_summary, detail = probe_results[cfg.name]
            summary.append((cfg.name, badge_summary))
            status_text = detail if not cmd_hint else f"{detail} {cmd_hint}"
            mark = "✓" if ok else "✗"
            lines.append(f"  {mark} {cfg.name} [{origin_label}] · {status_text}")
        else:
            note = f"配置有效{cmd_hint}" if not cmd_hint else f"异常{cmd_hint}"
            lines.append(f"  - {cfg.name} [{origin_label}] · {note} · {transport}")

    return "\n".join(lines), summary


__all__ = [
    "DOCTOR_USAGE",
    "MCP_ORIGIN_LABELS",
    "default_log_path",
    "default_stderr_status",
    "describe_yaml_file",
    "mcp_server_origins",
    "mcp_transport_summary",
    "parse_doctor_mode",
    "probe_mcp_server",
    "read_recent_log_issues",
    "resolve_stdio_command",
    "run_doctor_check",
]
