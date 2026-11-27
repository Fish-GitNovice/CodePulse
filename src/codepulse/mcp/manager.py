from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from ..config import MCPServerConfig
from .client import MCPClient, MCPTool


class MCPManager:
    """Connect all configured servers while isolating individual failures."""

    def __init__(self, servers: list[MCPServerConfig] | tuple[MCPServerConfig, ...] = (), *, cwd: Path | str | None = None) -> None:
        self.servers = list(servers)
        self.cwd = cwd
        self.errors: dict[str, str] = {}
        self.clients: dict[str, MCPClient] = {}
        self.tools: list[MCPTool] = []

    async def connect_one(self, config: MCPServerConfig) -> list[MCPTool]:
        """连接单个 server 并注册其工具；失败返回空列表（原因留在 stderr）。

        供启动时的 connect_all 与运行时的 /mcp add 共用。
        """
        previous = self.clients.pop(config.name, None)
        self.tools = [tool for tool in self.tools if tool.client.config.name != config.name]
        if previous is not None:
            try:
                await asyncio.wait_for(previous.close(), 5)
            except (asyncio.TimeoutError, Exception):
                pass
        client = MCPClient(config, cwd=self.cwd)
        try:
            await asyncio.wait_for(client.connect(), 30)
        except asyncio.CancelledError:
            await client.close()
            raise
        except Exception as exc:
            self.errors[config.name] = f"{type(exc).__name__}: {exc}"
            print(f"[mcp] warning: skip server {config.name}: {exc}", file=sys.stderr)
            await client.close()
            return []
        self.clients[config.name] = client
        self.errors.pop(config.name, None)
        tools = [MCPTool(client, info) for info in client.tools]
        self.tools.extend(tools)
        self.tools.sort(key=lambda tool: tool.name)
        return tools

    async def connect_all(self) -> list[MCPTool]:
        results = await asyncio.gather(*(self.connect_one(config) for config in self.servers), return_exceptions=True)
        for group in results:
            if isinstance(group, asyncio.CancelledError):
                raise group
        return [tool for group in results if isinstance(group, list) for tool in group]

    def tools_of(self, name: str) -> list[MCPTool]:
        return [tool for tool in self.tools if tool.client.config.name == name]

    async def disconnect(self, name: str) -> None:
        """断开单个 server 并把它注册的工具移出管理器（调用方负责摘除 registry）。"""
        client = self.clients.pop(name, None)
        self.tools = [tool for tool in self.tools if tool.client.config.name != name]
        if client is None:
            return
        # Removing a server is itself a background task. App shutdown cancels
        # those tasks after the client has left this map, so retain ownership
        # of cleanup and join it before propagating cancellation.
        closing = asyncio.create_task(client.close())
        try:
            await asyncio.wait_for(asyncio.shield(closing), 5)
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(closing, 5)
            except asyncio.TimeoutError:
                print(f"[mcp] warning: timed out while closing server {name}", file=sys.stderr)
            raise
        except asyncio.TimeoutError:
            closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)
            print(f"[mcp] warning: timed out while closing server {name}", file=sys.stderr)

    async def close(self) -> None:
        if self.clients:
            clients = list(self.clients.values())
            self.clients.clear()
            self.tools.clear()
            try:
                await asyncio.wait_for(asyncio.gather(*(client.close() for client in clients), return_exceptions=True), 5)
            except asyncio.TimeoutError:
                print("[mcp] warning: timed out while closing MCP servers", file=sys.stderr)

