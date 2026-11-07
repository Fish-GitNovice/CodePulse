"""Connect desktop tools using the same project trust boundary as the terminal."""
from __future__ import annotations

import subprocess
from pathlib import Path

from codepulse.desktop import PROJECT_ROOT

from codepulse.config import load_mcp_servers, project_mcp_server_names, user_config_path
from codepulse.mcp import MCPManager
from codepulse.mcp.trust import describe_config, is_trusted, load_trust, remember_trust, server_fingerprint
from codepulse.permission.models import PermissionRequest
from codepulse.request_trace import digest


_BUNDLED_SERVERS = {
    "weather": ("mcp_servers/weather_server.py",),
    "fetch": ("-m", "mcp_server_fetch"),
}

# 工具服务的三种来源（设置页分组用）：
# bundled = 随应用分发的固定入口；project = 当前项目 .codepulse.yaml；
# user = 用户级 config.yaml（跨项目共享，连接时无需确认）。
MCP_ORIGIN_LABELS = {"bundled": "自带服务", "project": "项目级服务", "user": "用户级服务"}


def is_bundled_server(project: Path, config) -> bool:
    """The app's own fixed MCP entrypoints share the trust of its running code."""
    app_root = PROJECT_ROOT
    return (
        project == app_root
        and config.type == "stdio"
        and config.name in _BUNDLED_SERVERS
        and config.command == ".venv/Scripts/python.exe"
        and config.args == _BUNDLED_SERVERS[config.name]
        and not config.env
    )


def mcp_server_origins(project, *, user_config=None) -> dict[str, str]:
    """给合并后的每个 MCP 服务器标出来源，供设置页分组。

    load_mcp_servers 合并两层后不保留"来自哪层"，这里补上：
    bundled 按指纹精确匹配；项目层定义过的算 project；剩下的来自用户层。
    """
    project_root = Path(project).resolve()
    project_names = project_mcp_server_names(project_root)
    origins: dict[str, str] = {}
    for config in load_mcp_servers(project_root, user_config=user_config):
        if is_bundled_server(project_root, config):
            origins[config.name] = "bundled"
        elif config.name in project_names:
            origins[config.name] = "project"
        else:
            origins[config.name] = "user"
    return origins


def mcp_storage_location(project, name: str, origin: str, *, user_config=None) -> Path:
    """该服务器的配置落在哪个文件；键名恒为 mcp_servers[name]。"""
    if origin == "user":
        return user_config_path(user_config)
    return Path(project).resolve() / ".codepulse.yaml"


def mcp_server_rows(project, *, user_config=None, trust_path=None, live=None) -> list[dict]:
    """设置页工具服务区的展示行（纯数据，不依赖 Qt）。

    状态优先级：实时连接结果（live 摘要来自最近一轮请求的 mcp_summary）
    覆盖静态推断；bundled/user 层不需要信任确认；项目层按 mcp_trust.yaml
    的指纹判断是否待信任。
    """
    project_root = Path(project).resolve()
    origins = mcp_server_origins(project_root, user_config=user_config)
    trust = load_trust(trust_path)
    live = dict(live or {})
    rows = []
    for config in load_mcp_servers(project_root, user_config=user_config):
        origin = origins[config.name]
        fingerprint = server_fingerprint(config)
        trusted = is_bundled_server(project_root, config) or is_trusted(
            trust, str(project_root), config.name, fingerprint)
        state = live.get(config.name, "")
        if state.startswith("连接失败"):
            status, tone = state, "danger"
        elif state.startswith("已连接"):
            status, tone = state, "positive"
        elif origin == "bundled":
            status, tone = "随应用自带 · 无需确认", "muted"
        elif origin == "user":
            status, tone = "全局可用 · 无需确认", "muted"
        elif trusted:
            status, tone = "已信任", "positive"
        else:
            status, tone = "待信任 · 连接时会请求确认", "warning"
        rows.append({
            "name": config.name,
            "origin": origin,
            "origin_label": MCP_ORIGIN_LABELS[origin],
            "config": config,
            "fingerprint": fingerprint,
            "trusted": trusted,
            "status": status,
            "tone": tone,
            "storage": mcp_storage_location(project_root, config.name, origin, user_config=user_config),
        })
    return rows


class DesktopMCP:
    def __init__(self, project, registry, ask_permission, notify, *, trust_path=None, session_grants=None):
        self.project = Path(project).resolve()
        self.registry = registry
        self.ask_permission = ask_permission
        self.notify = notify
        self.trust_path = trust_path
        self.session_grants = session_grants if session_grants is not None else set()
        self.manager = MCPManager(load_mcp_servers(self.project), cwd=self.project)

    def connection_key(self):
        return digest([(config.name, server_fingerprint(config)) for config in self.manager.servers])

    def can_reuse(self, existing):
        """Recheck trust and process health before lending an existing session."""
        if existing.manager.errors:
            return False
        project_names = project_mcp_server_names(self.project)
        trust = load_trust(self.trust_path)
        for config in self.manager.servers:
            if (config.name in project_names and not is_bundled_server(self.project, config) and
                    (str(self.project), config.name, server_fingerprint(config)) not in self.session_grants and
                    not is_trusted(trust, str(self.project), config.name, server_fingerprint(config))):
                return False
            client = existing.manager.clients.get(config.name)
            if client is None or client.transport is None or not getattr(client, 'healthy', True):
                return False
            if config.type == 'stdio':
                process = getattr(client.transport, 'process', None)
                if process is None or process.returncode is not None:
                    return False
        return True

    def reuse(self, existing):
        self.manager = existing.manager
        for tool in self.manager.tools:
            self.registry.register(tool)

    async def connect(self):
        project_names = project_mcp_server_names(self.project)
        trust = load_trust(self.trust_path)
        allowed = []
        for config in self.manager.servers:
            fingerprint = server_fingerprint(config)
            if (config.name in project_names
                    and not is_bundled_server(self.project, config)
                    and (str(self.project), config.name, fingerprint) not in self.session_grants
                    and not is_trusted(trust, str(self.project), config.name, fingerprint)):
                target = (subprocess.list2cmdline([config.command, *config.args])
                          if config.type == "stdio" else config.url)
                request = PermissionRequest(
                    tool_name=config.name,
                    arguments={"type": config.type, "target": target},
                    content=f"项目：{self.project}\n服务：{config.name}\n类型：{config.type}\n{describe_config(config)}",
                    reason="连接项目配置中的工具服务。允许本次仅用于本次连接；允许本会话会在当前会话内记住完整配置，配置变化时重新确认。工具调用仍遵循所选权限模式。",
                    category="mcp_server",
                )
                decision = await self.ask_permission(request)
                if decision not in {"allow_once", "allow_session", "allow_always"}:
                    self.notify(f"未允许连接 {config.name}，本轮无法使用该服务的工具。")
                    continue
                if decision == "allow_always":
                    remember_trust(self.trust_path, str(self.project), config.name, fingerprint)
                elif decision == "allow_session":
                    self.session_grants.add((str(self.project), config.name, fingerprint))
            allowed.append(config)
        self.manager.servers = allowed
        tools = await self.manager.connect_all()
        for tool in tools:
            self.registry.register(tool)
        for name, error in self.manager.errors.items():
            self.notify(f"工具服务 {name} 连接失败：{error}")
        for name in self.manager.clients:
            if not self.manager.tools_of(name):
                self.notify(f"工具服务 {name} 已连接，但没有提供可用工具。")
        return tools

    async def close(self):
        await self.manager.close()
