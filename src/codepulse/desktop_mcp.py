"""Connect desktop tools using the same project trust boundary as the terminal."""
from __future__ import annotations

import subprocess
from pathlib import Path

from .config import load_mcp_servers, project_mcp_server_names
from .mcp import MCPManager
from .mcp.trust import describe_config, is_trusted, load_trust, remember_trust, server_fingerprint
from .permission.models import PermissionRequest
from .request_trace import digest


_BUNDLED_SERVERS = {
    "weather": ("mcp_servers/weather_server.py",),
    "fetch": ("-m", "mcp_server_fetch"),
}


def is_bundled_server(project: Path, config) -> bool:
    """The app's own fixed MCP entrypoints share the trust of its running code."""
    app_root = Path(__file__).resolve().parents[2]
    return (
        project == app_root
        and config.type == "stdio"
        and config.name in _BUNDLED_SERVERS
        and config.command == ".venv/Scripts/python.exe"
        and config.args == _BUNDLED_SERVERS[config.name]
        and not config.env
    )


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
