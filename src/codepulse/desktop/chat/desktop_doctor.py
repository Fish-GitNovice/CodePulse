"""Desktop self-diagnostics (/doctor): environment, logs, configs, and live MCP probes."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import sys

import yaml

from codepulse.config import ConfigError, load as load_config, load_mcp_servers, user_config_path
from codepulse.desktop.settings.desktop_mcp import (
    MCP_ORIGIN_LABELS,
    mcp_server_origins,
    mcp_transport_summary,
    probe_mcp_server,
)
from codepulse.desktop.shell.desktop_logging import desktop_log_path, read_recent_log_issues


def _resolve_stdio_command(project_root: Path, command: str, *, env: dict[str, str] | None = None) -> str | None:
    candidate = command
    if "/" in candidate or "\\" in candidate:
        path = Path(candidate)
        if not path.is_absolute():
            candidate = str(project_root / path)
    search_path = (env or {}).get("PATH") or os.environ.get("PATH")
    return shutil.which(candidate, path=search_path) or (candidate if Path(candidate).is_file() else None)


def _describe_yaml_file(path: Path, *, check_model_config: bool = False) -> str:
    if not path.is_file():
        return "不存在"
    try:
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        return f"读取或 YAML 语法错误：{exc}"
    if parsed is not None and not isinstance(parsed, dict):
        return "格式错误（根节点必须是 YAML 映射）"
    if check_model_config:
        try:
            load_config(path)
        except ConfigError as exc:
            return f"存在但模型配置有误：{exc}"
    return "正常"


def _stderr_status() -> str:
    err = sys.stderr
    if err is None:
        return "未挂载（None）"
    if type(err).__name__ == "_StderrLoggerStream":
        return "已接管并写入 desktop.log"
    return "标准错误流可用"


async def run_doctor_check(
    project: Path | str,
    *,
    user_config: Path | str | None = None,
    log_dir: Path | str | None = None,
    active_cwd: Path | str | None = None,
    model_name: str = "",
    permission_mode: str = "",
    probe_mcp: bool = True,
) -> tuple[str, list[tuple[str, str]]]:
    """Collect host, config, log, and MCP diagnostics for ``/doctor``."""
    project_root = Path(project).resolve()
    exec_cwd = Path(active_cwd).resolve() if active_cwd else project_root
    exe_name = Path(sys.executable).name
    gui_note = "（无控制台 GUI 模式）" if exe_name.lower().startswith("pythonw") else ""
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

    lines = [
        "CodePulse 自检报告：",
        "【运行环境】",
        f"  Python   : {py_ver} · {sys.executable}{gui_note}",
        f"  stderr   : {_stderr_status()}",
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
    log_file = desktop_log_path(log_dir)
    lines.extend([
        "【配置与日志】",
        f"  用户配置 : {user_cfg}（{_describe_yaml_file(user_cfg, check_model_config=True)}）",
        f"  项目配置 : {proj_cfg}（{_describe_yaml_file(proj_cfg)}）",
        f"  诊断日志 : {log_file}（{'存在' if log_file.is_file() else '尚未生成'}）",
    ])
    recent_issues = read_recent_log_issues(log_file, max_lines=5)
    if recent_issues:
        lines.append("  最近告警/报错：")
        lines.extend(f"    - {entry}" for entry in recent_issues)
    else:
        lines.append("  最近告警/报错：无")

    servers = load_mcp_servers(project_root, user_config=user_config, include_disabled=True)
    origins = mcp_server_origins(project_root, user_config=user_config)
    lines.append(f"【MCP 工具服务（{len(servers)}）】")
    summary: list[tuple[str, str]] = []

    if not servers:
        lines.append("  （未配置 MCP 服务）")
        return "\n".join(lines), summary

    enabled_servers = [cfg for cfg in servers if cfg.enabled]
    probe_results: dict[str, tuple[bool, str, str]] = {}
    if probe_mcp and enabled_servers:
        outcomes = await asyncio.gather(
            *(probe_mcp_server(cfg, project_root) for cfg in enabled_servers),
            return_exceptions=True,
        )
        for cfg, outcome in zip(enabled_servers, outcomes):
            if isinstance(outcome, Exception):
                reason = f"{type(outcome).__name__}: {outcome}"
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
            resolved = _resolve_stdio_command(project_root, cfg.command, env=cfg.env)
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
