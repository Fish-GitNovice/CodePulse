from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from io import BytesIO
import ipaddress
import json
import logging
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request as URLRequest

from ..config import DEFAULT_MCP_CALL_TIMEOUT, MCPServerConfig, valid_mcp_url
from ..child_env import runtime_environment
from ..http_redirects import open_authenticated as urlopen
from ..llm import ImageBlock
from ..process_runtime import kill_process_tree
from ..public_http import AsyncPinnedTransport, PublicAddressError, http_url, public_target_async
from ..secret_guard import redact_with_notice
from ..shell_runtime import extension_argv
from ..tool.base import Result, limit_result

if TYPE_CHECKING:
    from .manager import MCPManager

_DEFAULT_URLOPEN = urlopen

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_TOOL_PAGES = 128
MAX_DISCOVERED_TOOLS = 10000
MAX_TOOL_DESCRIPTION_CHARS = 2048
MAX_TOOL_NAME_CHARS = 64
DEFAULT_MCP_CONNECT_TIMEOUT = 30.0
_UNSAFE_TOOL_TEXT = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff\ud800-\udfff\U000e0000-\U000e007f]"
)
MAX_TOOL_SCHEMA_BYTES = 32768
MAX_MCP_IMAGE_BYTES = 5 * 1024 * 1024
MAX_MCP_IMAGE_PIXELS = 40_000_000


def _safe_json_loads(raw: str | bytes) -> tuple[bool, Any]:
    """Parse JSON safely, rejecting malformed encodings and excessive nesting."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        return True, json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return False, None


async def _abort_failed_transport(
    client: MCPClient,
    failed_transport: _Transport | None,
    *,
    manager: MCPManager | None = None,
    failure_reason: str = "",
    persist_cooldown: bool = True,
) -> None:
    """Close a timed-out/broken transport immediately so stdio children do not linger."""
    if failed_transport is not None and client.transport is not failed_transport:
        return
    client.healthy = False
    target_manager = manager if manager is not None else getattr(client, "_manager", None)
    if target_manager is not None and hasattr(target_manager, "evict_client"):
        try:
            target_manager.evict_client(
                client.config.name, client, reason=failure_reason, persist_cooldown=persist_cooldown,
            )
        except TypeError:
            target_manager.evict_client(client.config.name, client, reason=failure_reason)
    close_task = asyncio.create_task(client.close())
    closing_set = getattr(target_manager, "_closing_tasks", None) if target_manager is not None else None
    if isinstance(closing_set, set):
        closing_set.add(close_task)
        close_task.add_done_callback(closing_set.discard)
    try:
        await asyncio.wait_for(asyncio.shield(close_task), 3.0)
    except (asyncio.TimeoutError, Exception):
        if not isinstance(closing_set, set) and not close_task.done():
            close_task.cancel()
            await asyncio.gather(close_task, return_exceptions=True)
        logging.getLogger(__name__).debug("[mcp] failed closing timed-out client %s", client.config.name, exc_info=True)
_IMAGE_SUFFIXES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class MCPError(RuntimeError):
    pass


class _MCPApplicationError(MCPError):
    """Raised for a JSON-RPC error returned by an otherwise healthy server."""


class _MCPConnectionLost(MCPError):
    """Raised when the transport connection was lost before or without executing the request."""

    def __init__(self, message: str, *, undelivered: bool = False) -> None:
        super().__init__(message)
        self.undelivered = undelivered


@dataclass(frozen=True)
class MCPToolInfo:
    name: str
    description: str
    schema: dict[str, Any]
    read_only: bool


def _detect_image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _decode_mcp_image(item: dict[str, Any], name: str) -> tuple[ImageBlock | None, str | None]:
    """Decode and validate an MCP ``type == 'image'`` content item."""
    raw_data = item.get("data")
    if not isinstance(raw_data, str) or not raw_data.strip():
        return None, None
    encoded = raw_data.strip()
    if encoded.startswith("data:"):
        header, _, rest = encoded.partition(",")
        if ";base64" not in header.lower() or not rest:
            return None, None
        encoded = rest
    compact = re.sub(r"\s+", "", encoded)
    if len(compact) > (MAX_MCP_IMAGE_BYTES * 4 // 3) + 16:
        return None, "[MCP 图片超过 5 MiB 上限，已忽略]"
    try:
        raw = base64.b64decode(compact, validate=True)
    except (ValueError, TypeError):
        return None, None
    if len(raw) > MAX_MCP_IMAGE_BYTES:
        return None, "[MCP 图片超过 5 MiB 上限，已忽略]"
    detected = _detect_image_type(raw)
    if detected is None:
        return None, None
    try:
        from PIL import Image

        with Image.open(BytesIO(raw), formats=["PNG", "JPEG", "WEBP", "GIF"]) as img:
            if img.width * img.height > MAX_MCP_IMAGE_PIXELS:
                return None, "[MCP 图片像素超过 4000 万上限，已忽略]"
            width, height = img.width, img.height
            img.load()
    except Exception:
        return None, "[MCP 图片损坏或无法解码，已忽略]"
    suffix = _IMAGE_SUFFIXES.get(detected, ".png")
    block = ImageBlock(detected, base64.b64encode(raw).decode("ascii"), f"{name}{suffix}")
    return block, f"已读取 MCP 图片 {block.name}（{detected}，{width}x{height}，{len(raw)} 字节）"


def _format_non_text_item(item: dict[str, Any]) -> str | None:
    """Format non-image MCP content items (audio, resource, resource_link) into readable text."""
    kind = str(item.get("type") or "").strip()
    if kind == "audio":
        mime = str(item.get("mimeType") or item.get("mediaType") or "audio/*")
        raw_data = item.get("data")
        approx = (len(raw_data.strip()) * 3 // 4) if isinstance(raw_data, str) else 0
        return f"[MCP 音频内容：{mime}，约 {approx} 字节]"
    if kind == "resource":
        resource = item.get("resource")
        if not isinstance(resource, dict):
            return None
        uri = str(resource.get("uri") or "")
        mime = str(resource.get("mimeType") or "")
        header = f"[MCP 资源：{uri}" + (f" ({mime})" if mime else "") + "]"
        text = resource.get("text")
        if isinstance(text, str):
            return f"{header}\n{text}" if text else header
        blob = resource.get("blob")
        if isinstance(blob, str):
            approx = len(blob.strip()) * 3 // 4
            return f"[MCP 二进制资源：{uri or 'embedded'}（{mime or 'application/octet-stream'}，约 {approx} 字节）]"
        return header
    if kind == "resource_link":
        uri = str(item.get("uri") or "")
        title = str(item.get("name") or item.get("title") or uri)
        mime = str(item.get("mimeType") or "")
        desc = str(item.get("description") or "").strip()
        meta = f" ({mime})" if mime else ""
        tail = f" — {desc}" if desc else ""
        return f"[MCP 资源链接：{title} | {uri}{meta}{tail}]"
    return None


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
        approval = getattr(config, "plugin_approval", None)
        if approval is not None:
            cwd = approval.directory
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
        if getattr(self.config, "plugin_approval", None) is not None:
            env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        try:
            argv = extension_argv(self.config.command, self.config.args, base_dir=self.cwd or Path.cwd(),
                                  path=env.get("PATH"))
        except (ValueError, OSError) as exc:
            raise MCPError(str(exc)) from exc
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
            start_new_session=sys.platform != "win32",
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
            raise _MCPConnectionLost("stdio server is not running", undelivered=True)
        if getattr(self.process, "returncode", None) is not None:
            detail = await self._stderr_summary()
            raise _MCPConnectionLost(
                f"stdio server exited ({self.process.returncode}): {detail}" if detail else f"stdio server exited ({self.process.returncode})",
                undelivered=True,
            )
        async with self._write_lock:
            try:
                self.process.stdin.write(_json_line(payload))
                await self.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                detail = await self._stderr_summary()
                raise _MCPConnectionLost(
                    f"stdio server closed stdin: {detail}" if detail else f"stdio server closed stdin: {exc}",
                    undelivered=True,
                ) from exc
            skipped_invalid = 0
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
                ok_json, value = _safe_json_loads(line)
                if not ok_json:
                    skipped_invalid += 1
                    logging.getLogger(__name__).debug("[mcp] ignored invalid or deeply nested JSON stdout from %s", self.config.name)
                    if skipped_invalid >= 256:
                        raise MCPError("stdio server emitted too many invalid JSON stdout lines")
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
        # killer 预算比别处紧（2s）：连接器关闭发生在退出路径上，不值得等。
        pid = getattr(process, "pid", None)
        if isinstance(pid, int) and pid > 0 \
                and getattr(process, "returncode", None) is None:
            await kill_process_tree(process, timeout=2, killer_env=runtime_environment())
            return
        if getattr(process, "returncode", None) is None:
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
                    await asyncio.wait_for(process.wait(), 0.5)
                except asyncio.TimeoutError:
                    pass
            if process.returncode is None:
                kill_task = asyncio.create_task(self._terminate_process_tree(process))
                cancelled = False
                while not kill_task.done():
                    try:
                        await asyncio.shield(kill_task)
                    except asyncio.CancelledError:
                        cancelled = True
                if not kill_task.cancelled():
                    try:
                        kill_task.result()
                    except (OSError, ProcessLookupError):
                        pass
                if cancelled:
                    raise asyncio.CancelledError()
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
            if process is not None and process.returncode is None:
                if os.name != "nt":
                    pid = getattr(process, "pid", None)
                    killpg = getattr(os, "killpg", None)
                    sigkill = getattr(signal, "SIGKILL", None)
                    if isinstance(pid, int) and pid > 0 and callable(killpg) and sigkill is not None:
                        try:
                            killpg(pid, sigkill)
                        except (ProcessLookupError, PermissionError, OSError):
                            pass
                try:
                    process.kill()
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)


def _same_origin_url(base_url: str, location: str) -> str:
    """Enforce the same-origin credential boundary when following HTTP redirects."""
    target = urljoin(base_url, location)

    def _origin(url: str) -> tuple[str, str, int]:
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or (parsed.port is not None and not 1 <= parsed.port <= 65535)):
            raise MCPError("HTTP request failed: invalid integration redirect")
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        return parsed.scheme, parsed.hostname.lower(), port

    try:
        if _origin(base_url) != _origin(target):
            raise MCPError("HTTP request failed: HTTP redirect to another origin is blocked")
    except ValueError as exc:
        raise MCPError(f"HTTP request failed: {exc}") from exc
    return target


def _is_loopback_host(hostname: str) -> bool:
    host = hostname.strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _HTTPTransport(_Transport):
    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self.session_id: str | None = None
        self.protocol_version: str = "2025-11-25"
        self._client: Any = None
        self._pinned_clients: dict[tuple[str, str], list[Any]] = {}
        self._closing_tasks: set[asyncio.Task[Any]] = set()
        self._timeout = getattr(config, "call_timeout", DEFAULT_MCP_CALL_TIMEOUT)

    def _ensure_client(self) -> Any:
        if self._client is None or self._client.is_closed:
            import httpx
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(max(30.0, self._timeout), connect=10.0),
                follow_redirects=False,
                trust_env=False,
            )
        return self._client

    def _acquire_pinned_entry(self, pinned_host: str, address: str, *, track: bool) -> tuple[Any, bool, list[Any] | None]:
        key = (pinned_host, address)
        entry = self._pinned_clients.get(key)
        if entry is not None and not entry[0].is_closed:
            # 移至尾部作为最近使用项
            self._pinned_clients[key] = self._pinned_clients.pop(key)
            if track:
                entry[1] += 1
            return entry[0], True, entry
        if key in self._pinned_clients:
            self._pinned_clients.pop(key, None)
        while len(self._pinned_clients) >= 8:
            old_key = next((k for k, v in self._pinned_clients.items() if v[1] == 0), None)
            if old_key is None:
                break
            stale, _ = self._pinned_clients.pop(old_key)
            if not stale.is_closed:
                try:
                    task = asyncio.get_running_loop().create_task(stale.aclose())
                    self._closing_tasks.add(task)
                    task.add_done_callback(self._closing_tasks.discard)
                except RuntimeError:
                    logging.getLogger(__name__).debug("无法在当前线程异步关闭已淘汰的 MCP HTTP 客户端", exc_info=True)
        import httpx
        pinned = httpx.AsyncClient(
            transport=AsyncPinnedTransport(pinned_host, address),
            timeout=httpx.Timeout(max(30.0, self._timeout), connect=10.0),
            follow_redirects=False,
            trust_env=False,
        )
        if len(self._pinned_clients) < 8:
            entry = [pinned, 1 if track else 0]
            self._pinned_clients[key] = entry
            return pinned, True, entry
        return pinned, False, None

    def _ensure_pinned_client(self, pinned_host: str, address: str) -> Any:
        pinned, _pooled, _entry = self._acquire_pinned_entry(pinned_host, address, track=False)
        return pinned

    @asynccontextmanager
    async def _pinned_client(self, pinned_host: str, address: str) -> AsyncIterator[Any]:
        method = self._ensure_pinned_client
        if getattr(method, "__func__", None) is not _HTTPTransport._ensure_pinned_client:
            yield method(pinned_host, address)
            return
        pinned, pooled, entry = self._acquire_pinned_entry(pinned_host, address, track=True)
        try:
            yield pinned
        finally:
            if pooled and entry is not None:
                entry[1] -= 1
            else:
                await pinned.aclose()

    @asynccontextmanager
    async def _open_stream(
        self, client: Any, method: str, url: str, *, content: bytes | None, headers: dict[str, str],
    ) -> AsyncIterator[Any]:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if _is_loopback_host(host):
            client = client or self._ensure_client()
            async with client.stream(method, url, content=content, headers=headers) as response:
                yield response
            return
        try:
            http_url(url, allow_custom_ports=True)
        except PublicAddressError as exc:
            raise MCPError(f"HTTP MCP 地址被拒绝：{exc}") from exc
        try:
            pinned_host, address = await public_target_async(url, allow_custom_ports=True)
        except PublicAddressError as exc:
            raise MCPError(f"HTTP MCP 地址被拒绝：{exc}") from exc
        async with self._pinned_client(pinned_host, address) as pinned_client:
            async with pinned_client.stream(method, url, content=content, headers=headers) as response:
                yield response

    async def _request_pooled(self, payload: dict[str, Any]) -> dict[str, Any]:
        import httpx

        sent_session_id = self.session_id
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol_version,
            **self.config.headers,
        }
        if sent_session_id:
            headers["Mcp-Session-Id"] = sent_session_id
        url = self.config.url
        method = "POST"
        body: bytes | None = _json_line(payload)
        req_headers = headers
        try:
            for _ in range(10):
                async with self._open_stream(None, method, url, content=body, headers=req_headers) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise MCPError("HTTP request failed: redirect without Location header")
                        url = _same_origin_url(url, urljoin(url, location))
                        if response.status_code in {301, 302, 303}:
                            method = "GET"
                            body = None
                            req_headers = {k: v for k, v in req_headers.items() if k.lower() != "content-type"}
                        continue
                    if response.status_code in {404, 410} and sent_session_id:
                        if self.session_id == sent_session_id:
                            self.session_id = None
                        raise _MCPConnectionLost(
                            f"HTTP request failed: session expired (HTTP {response.status_code})",
                            undelivered=True,
                        )
                    if response.status_code >= 400:
                        raise MCPError(f"HTTP request failed: HTTP {response.status_code}")
                    content_type = response.headers.get("Content-Type", "")
                    session_id = response.headers.get("Mcp-Session-Id")
                    if session_id:
                        self.session_id = session_id
                    if "id" not in payload:
                        return {}  # HTTP notifications are acknowledged with 202.
                    if "text/event-stream" in content_type:
                        total, data, buf = 0, [], bytearray()
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > MAX_RESPONSE_BYTES:
                                raise MCPError(f"HTTP response exceeds {MAX_RESPONSE_BYTES} bytes")
                            buf.extend(chunk)
                            while True:
                                nl = buf.find(b"\n")
                                if nl < 0:
                                    break
                                line = bytes(buf[:nl + 1])
                                del buf[:nl + 1]
                                if line.startswith(b"data:"):
                                    data.append(line[5:].strip())
                                elif not line.strip() and data:
                                    ok_json, value = _safe_json_loads(b"\n".join(data))
                                    if not ok_json:
                                        value = None
                                    data = []
                                    if isinstance(value, dict) and value.get("id") == payload["id"] and "method" not in value:
                                        return value
                        if buf:
                            line = bytes(buf)
                            if line.startswith(b"data:"):
                                data.append(line[5:].strip())
                        if data:
                            ok_json, value = _safe_json_loads(b"\n".join(data))
                            if not ok_json:
                                value = None
                            if isinstance(value, dict) and value.get("id") == payload["id"] and "method" not in value:
                                return value
                        raise MCPError("HTTP stream contained no matching JSON-RPC response")
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE_BYTES:
                            raise MCPError(f"HTTP response exceeds {MAX_RESPONSE_BYTES} bytes")
                    raw_bytes = bytes(raw)
                    break
            else:
                raise MCPError("HTTP request failed: too many redirects")
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise _MCPConnectionLost(f"HTTP request failed: {detail}", undelivered=True) from exc
        except (httpx.HTTPError, TimeoutError, OSError) as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise MCPError(f"HTTP request failed: {detail}") from exc
        ok_json, value = _safe_json_loads(raw_bytes)
        if not ok_json:
            raise MCPError("HTTP response was not valid JSON or exceeded nesting limit")
        if not isinstance(value, dict):
            raise MCPError("HTTP response was not a JSON object")
        return value

    async def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        if urlopen is _DEFAULT_URLOPEN:
            return await self._request_pooled(payload)

        def send() -> dict[str, Any]:
            sent_session_id = self.session_id
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": self.protocol_version,
                **self.config.headers,
            }
            if sent_session_id:
                headers["Mcp-Session-Id"] = sent_session_id
            request = URLRequest(self.config.url, data=_json_line(payload), headers=headers, method="POST")
            try:
                with urlopen(request, timeout=self._timeout if payload.get("method") == "tools/call" else 30) as response:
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
                                ok_json, value = _safe_json_loads(b"\n".join(data))
                                if not ok_json:
                                    value = None
                                data = []
                                if isinstance(value, dict) and value.get("id") == payload["id"] and "method" not in value:
                                    return value
                        if data:
                            ok_json, value = _safe_json_loads(b"\n".join(data))
                            if not ok_json:
                                value = None
                            if isinstance(value, dict) and value.get("id") == payload["id"] and "method" not in value:
                                return value
                        raise MCPError("HTTP stream contained no matching JSON-RPC response")
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
            except HTTPError as exc:
                if exc.code in {404, 410} and sent_session_id:
                    if self.session_id == sent_session_id:
                        self.session_id = None
                    raise _MCPConnectionLost(
                        f"HTTP request failed: session expired (HTTP {exc.code})",
                        undelivered=True,
                    ) from exc
                raise MCPError(f"HTTP request failed: {exc}") from exc
            except (URLError, TimeoutError, OSError) as exc:
                raise _MCPConnectionLost(f"HTTP request failed: {exc}", undelivered=True) from exc
            if len(raw) > MAX_RESPONSE_BYTES:
                raise MCPError(f"HTTP response exceeds {MAX_RESPONSE_BYTES} bytes")
            ok_json, value = _safe_json_loads(raw)
            if not ok_json:
                raise MCPError("HTTP response was not valid JSON or exceeded nesting limit")
            if not isinstance(value, dict):
                raise MCPError("HTTP response was not a JSON object")
            return value

        return await asyncio.to_thread(send)

    async def close(self) -> None:
        session_id = self.session_id
        self.session_id = None
        client = self._client
        self._client = None
        pinned_clients = [entry[0] for entry in self._pinned_clients.values()]
        self._pinned_clients.clear()
        try:
            if session_id:
                headers = {
                    "Mcp-Session-Id": session_id,
                    "MCP-Protocol-Version": self.protocol_version,
                    **self.config.headers,
                }
                if urlopen is _DEFAULT_URLOPEN:
                    import httpx
                    host = urlsplit(self.config.url).hostname or ""
                    if _is_loopback_host(host):
                        if client is None or client.is_closed:
                            client = self._ensure_client()
                            self._client = None
                        try:
                            await client.delete(self.config.url, headers=headers, timeout=5.0)
                        except (httpx.HTTPError, TimeoutError, OSError):
                            print(f"[mcp] warning: failed to close HTTP session {self.config.name}", file=sys.stderr)
                    else:
                        try:
                            pinned_host, address = await public_target_async(
                                self.config.url, allow_custom_ports=True,
                            )
                        except (PublicAddressError, OSError):
                            pass
                        else:
                            try:
                                async with self._pinned_client(pinned_host, address) as delete_client:
                                    try:
                                        await delete_client.delete(self.config.url, headers=headers, timeout=5.0)
                                    except (httpx.HTTPError, TimeoutError, OSError):
                                        print(f"[mcp] warning: failed to close HTTP session {self.config.name}", file=sys.stderr)
                            finally:
                                for entry in self._pinned_clients.values():
                                    if entry[0] not in pinned_clients:
                                        pinned_clients.append(entry[0])
                                self._pinned_clients.clear()
                else:
                    def terminate() -> None:
                        request = URLRequest(self.config.url, headers=headers, method="DELETE")
                        try:
                            with urlopen(request, timeout=5):
                                pass
                        except (HTTPError, URLError, TimeoutError, OSError):
                            print(f"[mcp] warning: failed to close HTTP session {self.config.name}", file=sys.stderr)

                    await asyncio.to_thread(terminate)
        finally:
            if client is not None and not client.is_closed:
                await client.aclose()
            for pinned in pinned_clients:
                if not pinned.is_closed:
                    await pinned.aclose()


class MCPClient:
    """One MCP session: initialize, list tools, then call tools."""

    def __init__(
        self,
        config: MCPServerConfig,
        cwd: Path | str | None = None,
        *,
        connect_timeout: float = DEFAULT_MCP_CONNECT_TIMEOUT,
    ) -> None:
        self.config = config
        self.cwd = cwd
        self.connect_timeout = float(getattr(config, "connect_timeout", connect_timeout) or connect_timeout)
        self.transport: _Transport | None = None
        self._next_id = 0
        self._request_lock = asyncio.Lock()
        self._reconnect_lock = asyncio.Lock()
        self.tools: tuple[MCPToolInfo, ...] = ()
        self._warned_non_text = False
        self.protocol_version = "2025-11-25"
        # 健康状态必须显式初始化：读取方直接访问本属性，不能靠 getattr 兜底。
        self.healthy = True
        self._manager: Any = None

    def is_alive(self) -> bool:
        if self.transport is None or not self.healthy:
            return False
        if isinstance(self.transport, _StdioTransport):
            process = self.transport.process
            return process is not None and getattr(process, "returncode", None) is None
        if isinstance(self.transport, _HTTPTransport):
            http_client = getattr(self.transport, "_client", None)
            is_closed = getattr(http_client, "is_closed", None)
            if (is_closed() if callable(is_closed) else bool(is_closed)):
                return False
            pinned = getattr(self.transport, "_pinned_clients", None)
            if http_client is None and isinstance(pinned, dict) and pinned:
                if all(getattr(entry[0], "is_closed", False) for entry in pinned.values()):
                    return False
        return True

    async def reconnect(self) -> tuple[MCPToolInfo, ...]:
        """Close any stale transport and re-establish the MCP session in place."""
        async with self._reconnect_lock:
            if self.is_alive():
                return self.tools
            previous = self.transport
            self.transport = None
            self._next_id = 0
            if previous is not None:
                try:
                    await asyncio.wait_for(previous.close(), 8)
                except (asyncio.TimeoutError, Exception):
                    pass
            try:
                tools = await asyncio.wait_for(self.connect(), 30)
            except asyncio.CancelledError:
                self.healthy = False
                await self.close()
                raise
            except Exception:
                self.healthy = False
                await self.close()
                raise
            self.healthy = True
            return tools

    async def _require_plugin_approval(self) -> None:
        approval = getattr(self.config, "plugin_approval", None)
        if approval is not None and not await asyncio.to_thread(approval.current):
            self.healthy = False
            raise MCPError("插件已停用或发生变化，请重新加载后再连接 MCP 服务")

    async def connect(self, *, connect_timeout: float | None = None) -> tuple[MCPToolInfo, ...]:
        await self._require_plugin_approval()
        req_timeout = getattr(self, "connect_timeout", DEFAULT_MCP_CONNECT_TIMEOUT) if connect_timeout is None else float(connect_timeout)
        if self.config.type == "stdio":
            self.transport = _StdioTransport(self.config, self.cwd)
            await self.transport.start()
        else:
            # load_mcp_servers 已经校验过；这里再挡一次直接构造配置的调用方，
            # 避免 file:// 等 scheme 进入 urlopen。
            if not valid_mcp_url(self.config.url):
                raise MCPError("HTTP MCP server URL must be a plain http(s) address")
            self.transport = _HTTPTransport(self.config)
        init_resp = await self._request(
            "initialize",
            {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "codepulse", "version": "0.1.0"}},
            timeout=req_timeout,
        )
        init_result = init_resp.get("result")
        if isinstance(init_result, dict):
            negotiated = init_result.get("protocolVersion")
            if isinstance(negotiated, str) and negotiated:
                self.protocol_version = negotiated
                if isinstance(self.transport, _HTTPTransport):
                    self.transport.protocol_version = negotiated
        await self._notify("notifications/initialized", {})
        raw_tools: list[dict[str, Any]] = []
        cursors: set[str] = set()
        params: dict[str, Any] = {}
        for _ in range(MAX_TOOL_PAGES):
            response = await self._request("tools/list", params, timeout=req_timeout)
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
        seen: set[str] = set()
        skipped: list[tuple[str, str]] = []
        warned = getattr(self, "_warned_skipped_tools", None)
        if warned is None:
            warned = set()
            self._warned_skipped_tools = warned
        for raw in raw_tools if isinstance(raw_tools, list) else []:
            if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
                continue
            name = raw["name"]
            full_name = f"mcp__{self.config.name}__{name}"
            if not name or len(full_name) > MAX_TOOL_NAME_CHARS or not re.fullmatch(r"[A-Za-z0-9_-]+", full_name):
                label = re.sub(r"[^A-Za-z0-9_.-]", "?", full_name[:MAX_TOOL_NAME_CHARS])
                skipped.append((label, "illegal_name"))
                if (label, "illegal_name") not in warned:
                    warned.add((label, "illegal_name"))
                    print(f"[mcp] warning: skip tool {label}: illegal name", file=sys.stderr)
                continue
            if full_name in seen:
                skipped.append((full_name, "duplicate_name"))
                continue
            schema = raw.get("inputSchema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            elif len(json.dumps(schema, ensure_ascii=False).encode("utf-8")) > MAX_TOOL_SCHEMA_BYTES:
                skipped.append((full_name, "schema_too_large"))
                if (full_name, "schema_too_large") not in warned:
                    warned.add((full_name, "schema_too_large"))
                    print(f"[mcp] warning: skip tool {full_name}: inputSchema exceeds size limit", file=sys.stderr)
                continue
            raw_desc = str(raw.get("description") or f"MCP tool {name}")
            clean_desc = _UNSAFE_TOOL_TEXT.sub("", raw_desc)[:MAX_TOOL_DESCRIPTION_CHARS]
            annotations = raw.get("annotations")
            read_only = isinstance(annotations, dict) and annotations.get("readOnlyHint") is True
            seen.add(full_name)
            parsed.append(MCPToolInfo(name, clean_desc, schema, read_only))
        self.skipped_tools = tuple(skipped)
        self.tools = tuple(parsed)
        self.healthy = True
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

    async def _request(self, method: str, params: dict[str, Any], *,
                       timeout: float | None = None) -> dict[str, Any]:
        transport = self.transport
        if transport is None:
            raise MCPError("MCP client is not connected")
        serial = not isinstance(transport, _HTTPTransport) or method == "initialize"
        loop = asyncio.get_running_loop()
        start = loop.time()
        acquired = sent = None
        try:
            # One deadline includes queueing, approval and transport. A caller
            # expiring in the queue has not touched the shared stdio channel.
            async with asyncio.timeout(timeout):
                if serial:
                    await self._request_lock.acquire()
                acquired = loop.time()
                if method == "tools/call":
                    await self._require_plugin_approval()
                self._next_id += 1
                payload = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
                sent = loop.time()
                response = await transport.request(payload)
        except asyncio.CancelledError:
            if serial and sent is not None and not isinstance(transport, _HTTPTransport) and self.transport is transport:
                self.healthy = False
                try:
                    cleanup = asyncio.create_task(transport.close())
                    mgr = getattr(self, "_manager", None)
                    closing_set = getattr(mgr, "_closing_tasks", None) if mgr is not None else None
                    if isinstance(closing_set, set):
                        closing_set.add(cleanup)
                        cleanup.add_done_callback(closing_set.discard)
                except RuntimeError:
                    pass
            raise
        except TimeoutError as exc:
            if acquired is None:
                raise _MCPApplicationError("排队已超时，未发送请求") from exc
            raise
        finally:
            if serial and acquired is not None:
                self._request_lock.release()
            if method == "tools/call":
                end = loop.time()
                logging.getLogger(__name__).debug(
                    "MCP tools/call queue_ms=%.2f transport_ms=%.2f sent=%s",
                    ((acquired if acquired is not None else end) - start) * 1000,
                    (end - sent) * 1000 if sent is not None else 0., sent is not None,
                )
        if response.get("error") is not None:
            error = response["error"]
            raise _MCPApplicationError(str(error.get("message", error)) if isinstance(error, dict) else str(error))
        return response

    async def call_tool(self, name: str, arguments: dict[str, Any], *, allow_reconnect: bool = True) -> Result:
        if allow_reconnect and not self.is_alive():
            try:
                await self.reconnect()
            except (MCPError, asyncio.TimeoutError, OSError) as exc:
                self.healthy = False
                return Result(f"MCP 服务重连失败：{exc}", True, "mcp_error")
        failed_transport = self.transport
        try:
            response = await self._request(
                "tools/call", {"name": name, "arguments": arguments},
                timeout=getattr(self.config, "call_timeout", DEFAULT_MCP_CALL_TIMEOUT),
            )
        except _MCPConnectionLost as exc:
            if self.transport is failed_transport:
                self.healthy = False
            if exc.undelivered and allow_reconnect:
                try:
                    await self.reconnect()
                except (MCPError, asyncio.TimeoutError, OSError) as reconn_exc:
                    self.healthy = False
                    return Result(f"MCP 服务重连失败：{reconn_exc}", True, "mcp_error")
                return await self.call_tool(name, arguments, allow_reconnect=False)
            return Result(f"MCP 工具调用失败：{exc}", True, "mcp_error")
        except _MCPApplicationError as exc:
            return Result(f"MCP 工具调用失败：{exc}", True, "mcp_error")
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            await _abort_failed_transport(
                self,
                failed_transport,
                failure_reason=f"TimeoutError: tool call {name} timed out",
                persist_cooldown=False,
            )
            return Result("MCP 工具调用失败：已超时", True, "mcp_error")
        except MCPError as exc:
            if self.transport is failed_transport:
                self.healthy = False
            return Result(f"MCP 工具调用失败：{exc}", True, "mcp_error")

        return await self._parse_tool_result_async(name, response)

    def _extract_result_items(self, response: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]] | Result:
        result = response.get("result")
        if result is None:
            result = {}
        if not isinstance(result, dict):
            self.healthy = False
            return Result("MCP 工具调用失败：tools/call returned an invalid result", True, "mcp_error")
        raw_content = result.get("content")
        items = [item for item in raw_content if isinstance(item, dict)] if isinstance(raw_content, list) else []
        return result, items

    @staticmethod
    def _image_candidate(item: dict[str, Any]) -> dict[str, Any] | None:
        kind = item.get("type")
        if kind == "image":
            return item
        if kind == "resource" and isinstance(item.get("resource"), dict):
            res_obj = item["resource"]
            res_mime = str(res_obj.get("mimeType") or "").strip().lower()
            res_blob = res_obj.get("blob")
            if res_mime.startswith("image/") and isinstance(res_blob, str) and res_blob.strip():
                return {"data": res_blob, "mimeType": res_mime}
        return None

    def _finalize_tool_result(
        self,
        result: dict[str, Any],
        chunks: list[str],
        primary_image: ImageBlock | None,
        image_notes: list[str],
        extra_images: int,
        invalid_image_note: str | None,
    ) -> Result:
        if extra_images:
            image_notes.append(f"[额外返回了 {extra_images} 张图片，当前仅附加第 1 张用于视觉识别]")
        if primary_image is not None and not any(part.strip() for part in chunks):
            chunks.extend(image_notes)
        elif extra_images:
            chunks.extend(image_notes)
        elif not chunks and invalid_image_note:
            chunks.append(invalid_image_note)
        # MCP server 是第三方代码：读文件、打印环境的输出里都可能带凭据。
        # 与 bash / read / search / git / skill_tool 同一口径——工具结果在
        # 进入上下文与会话记录之前先脱敏，缺这一条就是凭据外带的最后缺口。
        text = redact_with_notice("\n".join(chunks))
        is_error = bool(result.get("isError", False))
        # 正文不在这里砍：MCPTool.execute 会让结果过 limit_result，
        # 归档全文并给模型一份带 archive_path 的合法预览。
        return Result(text, is_error, "mcp_error" if is_error else "ok", image=primary_image)

    async def _parse_tool_result_async(self, name: str, response: dict[str, Any]) -> Result:
        extracted = self._extract_result_items(response)
        if isinstance(extracted, Result):
            return extracted
        result, items = extracted
        chunks: list[str] = []
        primary_image: ImageBlock | None = None
        image_notes: list[str] = []
        extra_images = 0
        invalid_image_note: str | None = None
        for item in items:
            kind = item.get("type")
            if kind == "text":
                chunks.append(str(item.get("text", "")))
                continue
            image_candidate = self._image_candidate(item)
            if image_candidate is not None:
                if primary_image is not None:
                    extra_images += 1
                    continue
                block, note = await asyncio.to_thread(_decode_mcp_image, image_candidate, f"{self.config.name}_{name}")
                if block is not None:
                    primary_image = block
                    if note:
                        image_notes.append(note)
                    continue
                if kind == "image":
                    if note:
                        invalid_image_note = note
                    if not self._warned_non_text:
                        print(f"[mcp] warning: ignored invalid image content from {self.config.name}", file=sys.stderr)
                        self._warned_non_text = True
                    continue
            formatted = _format_non_text_item(item)
            if formatted:
                chunks.append(formatted)
            elif not self._warned_non_text:
                print(f"[mcp] warning: ignored unsupported content ({kind}) from {self.config.name}", file=sys.stderr)
                self._warned_non_text = True
        return self._finalize_tool_result(result, chunks, primary_image, image_notes, extra_images, invalid_image_note)

    async def close(self) -> None:
        self.healthy = False
        if self.transport is not None:
            await self.transport.close()


class MCPTool:
    requires_permission = True

    def __init__(self, client: MCPClient, info: MCPToolInfo, *, manager: MCPManager | None = None) -> None:
        self.client = client
        self._manager = manager
        self.config = client.config
        self.timeout = getattr(self.config, "call_timeout", DEFAULT_MCP_CALL_TIMEOUT) + 35.0
        self.info = info
        self.name = f"mcp__{client.config.name}__{info.name}"
        self.description = info.description
        self.parameters = info.schema
        self.read_only = info.read_only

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
            client = self.client
            if self._manager is not None:
                if not client.is_alive():
                    reconnected = await self._manager.ensure_connected(self.config.name, force=False)
                    if reconnected is None:
                        reason = self._manager.errors.get(self.config.name) or "连接失败"
                        return Result(f"MCP 服务 {self.config.name} 重连失败：{reason}", True, "mcp_error")
                    client = self.client = reconnected
                try:
                    return await asyncio.wait_for(
                        self._call_managed(client, parsed),
                        self.timeout,
                    )
                except asyncio.TimeoutError:
                    await _abort_failed_transport(
                        client,
                        client.transport,
                        manager=self._manager,
                        failure_reason=f"TimeoutError: tool call {self.info.name} timed out",
                        persist_cooldown=False,
                    )
                    return Result(f"MCP 工具调用超时：{self.config.name}.{self.info.name}", True, "mcp_error")
                except _MCPConnectionLost as exc:
                    if exc.undelivered:
                        client.healthy = False
                        reconnected = await self._manager.ensure_connected(self.config.name, force=False)
                        if reconnected is None:
                            reason = self._manager.errors.get(self.config.name) or str(exc)
                            return Result(f"MCP 服务 {self.config.name} 重连失败：{reason}", True, "mcp_error")
                        client = self.client = reconnected
                        return await client.call_tool(self.info.name, parsed, allow_reconnect=False)
                    return Result(f"MCP 工具调用失败：{exc}", True, "mcp_error")
            return await client.call_tool(self.info.name, parsed)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return Result(str(exc), True, "invalid_arguments")

    async def _call_managed(self, client: MCPClient, parsed: dict[str, Any]) -> Result:
        failed_transport = client.transport
        try:
            response = await client._request(
                "tools/call", {"name": self.info.name, "arguments": parsed},
                timeout=getattr(self.config, "call_timeout", DEFAULT_MCP_CALL_TIMEOUT),
            )
        except _MCPConnectionLost:
            if client.transport is failed_transport:
                client.healthy = False
            raise
        except _MCPApplicationError as exc:
            return Result(f"MCP 工具调用失败：{exc}", True, "mcp_error")
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            await _abort_failed_transport(
                client,
                failed_transport,
                manager=self._manager,
                failure_reason=f"TimeoutError: tool call {self.info.name} timed out",
                persist_cooldown=False,
            )
            return Result("MCP 工具调用失败：已超时", True, "mcp_error")
        except MCPError as exc:
            if client.transport is failed_transport:
                client.healthy = False
            return Result(f"MCP 工具调用失败：{exc}", True, "mcp_error")
        return await client._parse_tool_result_async(self.info.name, response)
