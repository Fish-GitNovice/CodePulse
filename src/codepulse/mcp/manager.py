from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

_LOG = logging.getLogger(__name__)

from ..config import DEFAULT_MCP_CALL_TIMEOUT, MCPServerConfig
from ..tool.base import Result, limit_result
from .catalog_cache import (
    clear_server_cooldown,
    load_server_cooldown,
    record_server_failure,
    save_cached_tools,
)
from .client import MCPClient, MCPTool, MCPToolInfo, _abort_failed_transport, _safe_json_loads
from .trust import server_fingerprint

DEFAULT_COOLDOWN_SECONDS = 180.0
_COOLDOWN_LOCK = threading.Lock()
_SERVER_COOLDOWNS: dict[tuple[str, str, str], tuple[float, str]] = {}


def _tool_server_name(tool: MCPTool | LazyMCPTool) -> str:
    config = getattr(tool, "config", None)
    if config is not None:
        return str(config.name)
    client = getattr(tool, "client", None)
    return str(client.config.name) if client is not None else ""


def _client_alive(client: MCPClient | None) -> bool:
    return client is not None and client.is_alive()


class LazyMCPTool:
    """Proxy tool populated from cached MCP metadata; spawns server on first real call."""

    requires_permission = True

    def __init__(self, manager: MCPManager, config: MCPServerConfig, info: MCPToolInfo) -> None:
        self._manager = manager
        self.config = config
        self.timeout = getattr(config, "call_timeout", DEFAULT_MCP_CALL_TIMEOUT) + 35.0
        self.info = info
        self.name = f"mcp__{config.name}__{info.name}"
        self.description = info.description
        self.parameters = info.schema
        self.read_only = info.read_only

    @property
    def client(self) -> MCPClient | None:
        return self._manager.clients.get(self.config.name)

    async def ensure_warm(self) -> None:
        await self._manager.warm_server(self.config.name)

    async def execute(self, args: str | dict[str, Any]) -> Result:
        return await limit_result(await self._execute(args))

    async def _execute(self, args: str | dict[str, Any]) -> Result:
        try:
            if isinstance(args, str):
                ok_json, parsed = _safe_json_loads(args or "{}")
                if not ok_json:
                    return Result("MCP 工具参数不是合法 JSON 或嵌套过深", True, "invalid_arguments")
            else:
                parsed = args
            if not isinstance(parsed, dict):
                raise ValueError("MCP 工具参数必须是对象")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return Result(str(exc), True, "invalid_arguments")
        client = await self._manager.ensure_connected(self.config.name, force=False)
        if client is None:
            reason = self._manager.errors.get(self.config.name) or "连接失败"
            return Result(f"MCP 服务 {self.config.name} 连接失败：{reason}", True, "mcp_error")
        try:
            return await asyncio.wait_for(client.call_tool(self.info.name, parsed), self.timeout)
        except asyncio.TimeoutError:
            await _abort_failed_transport(
                client,
                client.transport,
                manager=self._manager,
                failure_reason=f"TimeoutError: tool call {self.info.name} timed out",
                persist_cooldown=False,
            )
            return Result(f"MCP 工具调用超时：{self.config.name}.{self.info.name}", True, "mcp_error")


class MCPManager:
    """Connect configured servers with lazy catalog registration and failure cooldown."""

    def __init__(
        self,
        servers: list[MCPServerConfig] | tuple[MCPServerConfig, ...] = (),
        *,
        cwd: Path | str | None = None,
        catalog_path: Path | None = None,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    ) -> None:
        self.servers = list(servers)
        self.cwd = cwd
        self.catalog_path = catalog_path
        self.cooldown_seconds = cooldown_seconds
        self.errors: dict[str, str] = {}
        self.clients: dict[str, MCPClient] = {}
        self.lazy_servers: dict[str, MCPServerConfig] = {}
        self.tools: list[MCPTool | LazyMCPTool] = []
        self._connect_locks: dict[str, asyncio.Lock] = {}
        self._lock_owners: dict[str, asyncio.Task[Any] | None] = {}
        self._disconnect_gen: dict[str, int] = {}
        self._closing_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    def _cooldown_key(self, config: MCPServerConfig) -> tuple[str, str, str]:
        root = str(Path(self.cwd).resolve()) if self.cwd is not None else ""
        return (root, config.name, server_fingerprint(config))

    def _active_cooldown(self, config: MCPServerConfig) -> str | None:
        if self.cooldown_seconds <= 0:
            return None
        key = self._cooldown_key(config)
        now = time.monotonic()
        with _COOLDOWN_LOCK:
            entry = _SERVER_COOLDOWNS.get(key)
            if entry is not None:
                expires, reason = entry
                if expires > now:
                    return reason
                _SERVER_COOLDOWNS.pop(key, None)
        if self.catalog_path is not None and self.cwd is not None:
            persisted = load_server_cooldown(
                self.cwd, config, server_fingerprint(config), path=self.catalog_path,
            )
            if persisted is not None:
                return persisted
        return None

    def _record_failure(self, config: MCPServerConfig, reason: str) -> None:
        if self.cooldown_seconds <= 0:
            return
        key = self._cooldown_key(config)
        with _COOLDOWN_LOCK:
            _SERVER_COOLDOWNS[key] = (time.monotonic() + self.cooldown_seconds, reason)
        if self.catalog_path is not None and self.cwd is not None:
            record_server_failure(
                self.cwd,
                config,
                server_fingerprint(config),
                reason,
                base_cooldown=self.cooldown_seconds,
                path=self.catalog_path,
            )

    def _clear_cooldown(self, config: MCPServerConfig) -> None:
        key = self._cooldown_key(config)
        with _COOLDOWN_LOCK:
            _SERVER_COOLDOWNS.pop(key, None)
        if self.catalog_path is not None and self.cwd is not None:
            clear_server_cooldown(
                self.cwd, config, server_fingerprint(config), path=self.catalog_path,
            )

    def register_lazy(self, config: MCPServerConfig, infos: Sequence[MCPToolInfo]) -> list[LazyMCPTool]:
        """Register proxy tools from cached metadata without launching the server process."""
        if self._closed:
            return []
        self.errors.pop(config.name, None)
        self.lazy_servers[config.name] = config
        self.tools = [tool for tool in self.tools if _tool_server_name(tool) != config.name]
        disabled = set(getattr(config, "disabled_tools", ()) or ())
        proxies = [LazyMCPTool(self, config, info) for info in infos if info.name not in disabled]
        self.tools.extend(proxies)
        self.tools.sort(key=lambda tool: tool.name)
        return proxies

    async def connect_one(self, config: MCPServerConfig, *, force: bool = False) -> list[MCPTool]:
        """连接单个 server 并注册其工具；失败返回空列表（原因留在 stderr）。

        供启动时的 connect_all、延迟激活与运行时的 /mcp add 共用。
        """
        if self._closed:
            return []
        current = asyncio.current_task()
        if self._lock_owners.get(config.name) is current and current is not None:
            return await self._connect_one_unlocked(config, force=force)
        gen_before = self._disconnect_gen.get(config.name, 0)
        lock = self._connect_locks.setdefault(config.name, asyncio.Lock())
        async with lock:
            if self._closed or self._disconnect_gen.get(config.name, 0) != gen_before:
                return []
            self._lock_owners[config.name] = current
            try:
                return await self._connect_one_unlocked(config, force=force)
            finally:
                self._lock_owners.pop(config.name, None)

    async def _connect_one_unlocked(self, config: MCPServerConfig, *, force: bool = False) -> list[MCPTool]:
        generation = self._disconnect_gen.get(config.name, 0)
        if not force:
            cooled = self._active_cooldown(config)
            if cooled is not None:
                self.errors[config.name] = cooled
                return []
        previous = self.clients.pop(config.name, None)
        if previous is not None:
            try:
                await asyncio.wait_for(previous.close(), 8)
            except (asyncio.TimeoutError, Exception):
                pass
        if self._closed or generation != self._disconnect_gen.get(config.name, 0):
            return []
        client = MCPClient(config, cwd=self.cwd)
        client._manager = self
        try:
            await asyncio.wait_for(client.connect(), 30)
        except asyncio.CancelledError:
            await client.close()
            raise
        except Exception as exc:
            detail = str(exc).strip()
            reason = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
            self.errors[config.name] = reason
            self._record_failure(config, reason)
            print(f"[mcp] warning: skip server {config.name}: {detail or type(exc).__name__}", file=sys.stderr)
            await client.close()
            return []
        if self._closed or generation != self._disconnect_gen.get(config.name, 0):
            await client.close()
            return []
        self._clear_cooldown(config)
        self.lazy_servers.pop(config.name, None)
        self.tools = [tool for tool in self.tools if _tool_server_name(tool) != config.name]
        self.clients[config.name] = client
        self.errors.pop(config.name, None)
        if self.cwd is not None:
            save_cached_tools(
                self.cwd,
                config,
                server_fingerprint(config),
                client.tools,
                path=self.catalog_path,
            )
        disabled = set(getattr(config, "disabled_tools", ()) or ())
        tools = [MCPTool(client, info, manager=self) for info in client.tools if info.name not in disabled]
        self.tools.extend(tools)
        self.tools.sort(key=lambda tool: tool.name)
        return tools

    async def ensure_connected(self, name: str, *, force: bool = False) -> MCPClient | None:
        """Lazily start a configured or cached MCP server on demand, coalescing concurrent callers."""
        if self._closed:
            return None
        generation = self._disconnect_gen.get(name, 0)
        existing = self.clients.get(name)
        if _client_alive(existing):
            return existing
        lock = self._connect_locks.setdefault(name, asyncio.Lock())
        async with lock:
            if self._closed or generation != self._disconnect_gen.get(name, 0):
                return None
            existing = self.clients.get(name)
            if _client_alive(existing):
                return existing
            config = next((item for item in self.servers if item.name == name), None) or self.lazy_servers.get(name)
            if config is None:
                return None
            self._lock_owners[name] = asyncio.current_task()
            try:
                await self.connect_one(config, force=force)
            finally:
                self._lock_owners.pop(name, None)
            return self.clients.get(name)

    async def warm_server(self, name: str) -> None:
        """Best-effort non-raising warmup when discover_tools reveals a lazy MCP tool."""
        try:
            await self.ensure_connected(name, force=False)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.debug("MCP 服务 %s 预热失败", name, exc_info=True)

    async def connect_all(self, *, force: bool = False) -> list[MCPTool]:
        targets = [
            config for config in self.servers
            if force or config.name not in self.lazy_servers
        ]
        results = await asyncio.gather(
            *(self.connect_one(config, force=force) for config in targets),
            return_exceptions=True,
        )
        for group in results:
            if isinstance(group, asyncio.CancelledError):
                raise group
        return [tool for group in results if isinstance(group, list) for tool in group]

    def evict_client(
        self,
        name: str,
        client: MCPClient,
        *,
        reason: str = "",
        persist_cooldown: bool = True,
    ) -> None:
        """Drop a broken client reference only if it is still the active entry, and optionally record cooldown."""
        if self.clients.get(name) is client:
            self.clients.pop(name, None)
        self.tools = [
            tool for tool in self.tools
            if not (isinstance(tool, MCPTool) and tool.client is client)
        ]
        if reason:
            self.errors[name] = reason
            if persist_cooldown:
                self._record_failure(client.config, reason)

    def tools_of(self, name: str) -> list[MCPTool | LazyMCPTool]:
        return [tool for tool in self.tools if _tool_server_name(tool) == name]

    async def disconnect(self, name: str) -> None:
        """断开单个 server 并把它注册的工具移出管理器（调用方负责摘除 registry）。"""
        self._disconnect_gen[name] = self._disconnect_gen.get(name, 0) + 1
        lock = self._connect_locks.setdefault(name, asyncio.Lock())
        async with lock:
            client = self.clients.pop(name, None)
            self.lazy_servers.pop(name, None)
            self.tools = [tool for tool in self.tools if _tool_server_name(tool) != name]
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
        self._closed = True
        self.lazy_servers.clear()
        if self.clients:
            clients = list(self.clients.values())
            self.clients.clear()
            self.tools.clear()
            try:
                await asyncio.wait_for(asyncio.gather(*(client.close() for client in clients), return_exceptions=True), 8)
            except asyncio.TimeoutError:
                print("[mcp] warning: timed out while closing MCP servers", file=sys.stderr)
        else:
            self.tools.clear()
        if self._closing_tasks:
            pending = list(self._closing_tasks)
            self._closing_tasks.clear()
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 5)
            except asyncio.TimeoutError:
                for task in pending:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

