from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request as URLRequest

from ..config import MCPServerConfig, valid_mcp_url
from ..child_env import runtime_environment
from ..http_redirects import open_authenticated as urlopen
from ..secret_guard import redact_with_notice
from ..tool.base import Result, truncate

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_TOOL_PAGES = 128
MAX_DISCOVERED_TOOLS = 10000


class MCPError(RuntimeError):
    pass


@dataclass(frozen=True)
class MCPToolInfo:
    name: str
    description: str
    schema: dict[str, Any]
    read_only: bool


def _json_line(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class _Transport:
    async def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    async def close(self) -> None:
        return None


class _StdioTransport(_Transport):
    _STDERR_TAIL_BYTES = 4096

    def __init__(self, config: MCPServerConfig, cwd: Path | str | None = None) -> None:
        self.config = config
        self.cwd = Path(cwd).resolve() if cwd is not None else None
        self.process: asyncio.subprocess.Process | None = None
        self._write_lock = asyncio.Lock()
        self._stderr_tail = bytearray()
        self._stderr_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        # MCP stdio server 是第三方代码：只给运行时变量，再让 server 自己的
        # env 覆盖。整份 os.environ 会让每个 `npx` 拉起的包都能读走宿主密钥，
        # 而它连一句日志都不用写。
        env = runtime_environment()
        env.update(self.config.env)
        # Windows 下 npx/uvx 等启动器是 .cmd 批处理，CreateProcess 无法直接执行，
        # 先按宿主 PATH 解析出真实路径，批处理再经 cmd.exe 转发。
        command = self.config.command
        if self.cwd is not None and not Path(command).is_absolute() and ("/" in command or "\\" in command):
            command = str(self.cwd / command)
        resolved = shutil.which(command, path=env.get("PATH")) or command
        argv: list[str] = [resolved, *self.config.args]
        if resolved.lower().endswith((".cmd", ".bat")):
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/c", *argv]
        # 桌面端由 pythonw.exe 无控制台启动，父进程 stderr 句柄无效；若直接传 stderr=None
        # 让子进程继承，启动期写 stderr 的服务（如 figma-developer-mcp）会立即崩溃退出。
        # 用 PIPE 配合后台有界抽干，既保住合法句柄，又避免缓冲写满阻塞且能保留报错尾部。
        self.process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.cwd,
            env=env,
            limit=MAX_RESPONSE_BYTES + 1,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        stderr_stream = getattr(self.process, "stderr", None)
        if stderr_stream is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(stderr_stream))

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while chunk := await stream.read(self._STDERR_TAIL_BYTES):
                self._stderr_tail.extend(chunk)
                overflow = len(self._stderr_tail) - self._STDERR_TAIL_BYTES
                if overflow > 0:
                    del self._stderr_tail[:overflow]
        except (asyncio.CancelledError, ValueError, OSError):
            pass

    async def _stderr_summary(self) -> str:
        task = self._stderr_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), 0.2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        raw = bytes(self._stderr_tail).decode("utf-8", "replace").strip()
        if not raw:
            return ""
        lines = [item.strip() for item in raw.splitlines() if item.strip()]
        return redact_with_notice(" | ".join(lines[-3:]))

    async def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.process is None or self.process.stdin is None or self.process.stdout is None:
            raise MCPError("stdio server is not running")
        async with self._write_lock:
            try:
                self.process.stdin.write(_json_line(payload))
                await self.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                detail = await self._stderr_summary()
                raise MCPError(f"stdio server closed stdin: {detail}" if detail else f"stdio server closed stdin: {exc}") from exc
            while True:
                try:
                    line = await self.process.stdout.readline()
                except ValueError as exc:
                    raise MCPError(f"stdio response exceeds {MAX_RESPONSE_BYTES} bytes") from exc
                if not line:
                    detail = await self._stderr_summary()
                    raise MCPError(f"stdio server closed stdout: {detail}" if detail else "stdio server closed stdout")
                if len(line) > MAX_RESPONSE_BYTES:
                    raise MCPError(f"stdio response exceeds {MAX_RESPONSE_BYTES} bytes")
                try:
                    value = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    logging.getLogger(__name__).debug("[mcp] ignored non-JSON stdout from %s", self.config.name)
                    continue
                if isinstance(value, dict) and value.get("id") == payload.get("id") and "method" not in value:
                    return value
                if isinstance(value, dict) and "method" in value and value.get("id") is not None:
                    # 服务端主动发起的请求（如 elicitation/sampling）：客户端不支持时
                    # 必须按 JSON-RPC 2.0 立即回 -32601，否则服务端会死等直至 30s 超时。
                    reply = {
                        "jsonrpc": "2.0",
                        "id": value["id"],
                        "error": {"code": -32601, "message": f"Client does not support method: {value.get('method')}"},
                    }
                    try:
                        self.process.stdin.write(_json_line(reply))
                        await self.process.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    continue

    @staticmethod
    async def _terminate_process_tree(process: Any) -> None:
        pid = getattr(process, "pid", None)
        if sys.platform == "win32" and isinstance(pid, int) and pid > 0:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/PID", str(pid), "/T", "/F",
                    env=runtime_environment(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                try:
                    await asyncio.wait_for(killer.wait(), 2)
                except asyncio.TimeoutError:
                    killer.kill()
                    await killer.wait()
                if getattr(process, "returncode", None) is not None:
                    return
            except OSError:
                pass
        try:
            process.kill()
        except ProcessLookupError:
            pass

    async def close(self) -> None:
        process = self.process
        stderr_task = self._stderr_task
        self._stderr_task = None
        self.process = None
        try:
            if process is None:
                return
            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.close()
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), 2)
                except asyncio.TimeoutError:
                    # The child can exit between the timeout and kill on Windows.
                    # Still drain its pipes and preserve the original cancellation.
                    await self._terminate_process_tree(process)
                    try:
                        await asyncio.wait_for(process.wait(), 2)
                    except asyncio.TimeoutError:
                        pass
            # process.wait() only observes exit. On Windows the pipe transports may
            # still be open when the event loop closes, producing unraisable errors.
            if process.stdin is not None:
                try:
                    await process.stdin.wait_closed()
                except OSError:
                    pass
            if process.stdout is not None and process.returncode is not None:
                try:
                    while await asyncio.wait_for(process.stdout.read(8192), 1):
                        pass
                except (asyncio.TimeoutError, RuntimeError, OSError):
                    pass
        finally:
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)


class _HTTPTransport(_Transport):
    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self.session_id: str | None = None

    async def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        def send() -> dict[str, Any]:
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-11-25",
                **self.config.headers,
            }
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            request = URLRequest(self.config.url, data=_json_line(payload), headers=headers, method="POST")
            try:
                with urlopen(request, timeout=30) as response:
                    content_type = response.headers.get("Content-Type", "")
                    session_id = response.headers.get("Mcp-Session-Id")
                    if session_id:
                        self.session_id = session_id
                    if "id" not in payload:
                        return {}  # HTTP notifications are acknowledged with 202.
                    if "text/event-stream" in content_type:
                        # Stop at our event rather than waiting for SSE EOF.
                        total, data = 0, []
                        while True:
                            line = response.readline(MAX_RESPONSE_BYTES + 1)
                            total += len(line)
                            if total > MAX_RESPONSE_BYTES:
                                raise MCPError(f"HTTP response exceeds {MAX_RESPONSE_BYTES} bytes")
                            if not line:
                                break
                            if line.startswith(b"data:"):
                                data.append(line[5:].strip())
                            if not line.strip() and data:
                                try:
                                    value = json.loads(b"\n".join(data))
                                except (UnicodeDecodeError, json.JSONDecodeError):
                                    value = None
                                data = []
                                if isinstance(value, dict) and value.get("id") == payload["id"]:
                                    return value
                        raise MCPError("HTTP stream contained no matching JSON-RPC response")
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                raise MCPError(f"HTTP request failed: {exc}") from exc
            if len(raw) > MAX_RESPONSE_BYTES:
                raise MCPError(f"HTTP response exceeds {MAX_RESPONSE_BYTES} bytes")
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise MCPError("HTTP response was not JSON") from exc
            if not isinstance(value, dict):
                raise MCPError("HTTP response was not a JSON object")
            return value

        return await asyncio.to_thread(send)

    async def close(self) -> None:
        session_id = self.session_id
        self.session_id = None
        if not session_id:
            return

        def terminate() -> None:
            headers = {
                "Mcp-Session-Id": session_id,
                "MCP-Protocol-Version": "2025-11-25",
                **self.config.headers,
            }
            request = URLRequest(self.config.url, headers=headers, method="DELETE")
            try:
                with urlopen(request, timeout=5):
                    pass
            except (HTTPError, URLError, TimeoutError, OSError):
                print(f"[mcp] warning: failed to close HTTP session {self.config.name}", file=sys.stderr)

        await asyncio.to_thread(terminate)


class MCPClient:
    """One MCP session: initialize, list tools, then call tools."""

    def __init__(self, config: MCPServerConfig, cwd: Path | str | None = None) -> None:
        self.config = config
        self.cwd = cwd
        self.transport: _Transport | None = None
        self._next_id = 0
        self._request_lock = asyncio.Lock()
        self.tools: tuple[MCPToolInfo, ...] = ()
        self._warned_non_text = False
        # 健康状态必须显式初始化：读取方直接访问本属性，不能靠 getattr 兜底。
        self.healthy = True

    async def connect(self) -> tuple[MCPToolInfo, ...]:
        if self.config.type == "stdio":
            self.transport = _StdioTransport(self.config, self.cwd)
            await self.transport.start()
        else:
            # load_mcp_servers 已经校验过；这里再挡一次直接构造配置的调用方，
            # 避免 file:// 等 scheme 进入 urlopen。
            if not valid_mcp_url(self.config.url):
                raise MCPError("HTTP MCP server URL must be a plain http(s) address")
            self.transport = _HTTPTransport(self.config)
        await self._request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "codepulse", "version": "0.1.0"}})
        await self._notify("notifications/initialized", {})
        raw_tools, cursors, params = [], set(), {}
        for _ in range(MAX_TOOL_PAGES):
            response = await self._request("tools/list", params)
            result = response.get("result") or {}
            if not isinstance(result, dict) or not isinstance(result.get("tools", []), list):
                raise MCPError("tools/list returned an invalid result")
            raw_tools.extend(result.get("tools", []))
            if len(raw_tools) > MAX_DISCOVERED_TOOLS:
                raise MCPError("MCP tool discovery exceeded the tool limit")
            cursor = result.get("nextCursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise MCPError("MCP tools/list returned an invalid or repeated cursor")
            cursors.add(cursor)
            params = {"cursor": cursor}
        else:
            raise MCPError("MCP tool discovery exceeded the page limit")
        parsed: list[MCPToolInfo] = []
        for raw in raw_tools if isinstance(raw_tools, list) else []:
            if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
                continue
            name = raw["name"]
            full_name = f"mcp__{self.config.name}__{name}"
            if not re.fullmatch(r"[A-Za-z0-9_-]+", full_name):
                print(f"[mcp] warning: skip tool {full_name}: illegal name", file=sys.stderr)
                continue
            schema = raw.get("inputSchema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            annotations = raw.get("annotations")
            read_only = isinstance(annotations, dict) and annotations.get("readOnlyHint") is True
            parsed.append(MCPToolInfo(name, str(raw.get("description") or f"MCP tool {name}"), schema, read_only))
        self.tools = tuple(parsed)
        return self.tools

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        if self.transport is None:
            raise MCPError("MCP client is not connected")
        async with self._request_lock:
            await self.transport_process_write_notification(method, params)

    async def transport_process_write_notification(self, method: str, params: dict[str, Any]) -> None:
        transport = self.transport
        if isinstance(transport, _StdioTransport) and transport.process and transport.process.stdin:
            try:
                transport.process.stdin.write(_json_line({"jsonrpc": "2.0", "method": method, "params": params}))
                await transport.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise MCPError(f"stdio server closed stdin: {exc}") from exc
        elif transport is not None:
            await transport.request({"jsonrpc": "2.0", "method": method, "params": params})

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self.transport is None:
            raise MCPError("MCP client is not connected")
        async with self._request_lock:
            self._next_id += 1
            payload = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
            response = await self.transport.request(payload)
        if response.get("error") is not None:
            error = response["error"]
            raise MCPError(str(error.get("message", error)) if isinstance(error, dict) else str(error))
        return response

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Result:
        try:
            response = await asyncio.wait_for(self._request("tools/call", {"name": name, "arguments": arguments}), 30)
            result = response.get("result")
            if result is None:
                result = {}
            if not isinstance(result, dict):
                raise MCPError("tools/call returned an invalid result")
            chunks: list[str] = []
            raw_content = result.get("content")
            items = raw_content if isinstance(raw_content, list) else []
            for item in items:
                if isinstance(item, dict) and item.get("type") == "text":
                    chunks.append(str(item.get("text", "")))
                elif isinstance(item, dict) and not self._warned_non_text:
                    print(f"[mcp] warning: ignored non-text result content from {self.config.name}", file=sys.stderr)
                    self._warned_non_text = True
            # MCP server 是第三方代码：读文件、打印环境的输出里都可能带凭据。
            # 与 bash / read / search / git / skill_tool 同一口径——工具结果在
            # 进入上下文与会话记录之前先脱敏，缺这一条就是凭据外带的最后缺口。
            text = redact_with_notice("\n".join(chunks))
            return Result(truncate(text), bool(result.get("isError", False)), "mcp_error" if result.get("isError") else "ok")
        except (MCPError, asyncio.TimeoutError) as exc:
            self.healthy = False
            return Result(f"MCP 工具调用失败：{exc}", True, "mcp_error")

    async def close(self) -> None:
        if self.transport is not None:
            await self.transport.close()


class MCPTool:
    requires_permission = True

    def __init__(self, client: MCPClient, info: MCPToolInfo) -> None:
        self.client = client
        self.info = info
        self.name = f"mcp__{client.config.name}__{info.name}"
        self.description = info.description
        self.parameters = info.schema
        self.read_only = info.read_only

    async def execute(self, args: str | dict[str, Any]) -> Result:
        try:
            parsed = json.loads(args or "{}") if isinstance(args, str) else args
            if not isinstance(parsed, dict):
                raise ValueError("MCP 工具参数必须是对象")
            return await self.client.call_tool(self.info.name, parsed)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return Result(str(exc), True, "invalid_arguments")
