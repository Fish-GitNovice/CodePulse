"""Reusable, loopback-only static preview without shell or child processes."""
from __future__ import annotations

import asyncio
import atexit
from functools import partial
import hmac
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from io import BytesIO
from os import PathLike
from collections import OrderedDict
from dataclasses import dataclass
from typing import BinaryIO, Callable
from pathlib import Path
import secrets
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import build_opener, ProxyHandler, Request

from ..background import TerminalView, current_scope, killed, running, scope_key
from .base import BaseTool, Result, SandboxViolation, schema


PREVIEW_CSP = (
    "default-src 'self'; connect-src 'self'; img-src 'self' data: blob:; "
    "media-src 'self' data: blob:; "
    "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
    "form-action 'self'; object-src 'none'; frame-ancestors 'self'"
)

# 桌面端内置预览请求头令牌：仅进程内 QWebEngine 预览视图通过拦截器携带，
# 使内置预览默认放行 https 外链 CDN 资源，同时让直接 HTTP 访问与 ui_test
# 自动化校验继续维持严格同源 PREVIEW_CSP。
DESKTOP_PREVIEW_MODE_HEADER = 'X-CodePulse-Preview-Mode'
DESKTOP_PREVIEW_TOKEN = secrets.token_urlsafe(32)

# 桌面端内置预览默认放行 https 外链 CDN 资源（脚本/样式/字体/图片/媒体/fetch），
# 以便完整渲染引用 CDN 的静态页面；仍保留 form-action/object-src/frame-ancestors
# 及仅 https 协议限制。自动化验收 ui_test 与默认 HTTP 访问继续使用 PREVIEW_CSP。
DESKTOP_PREVIEW_CSP = (
    "default-src 'self' https:; connect-src 'self' https: ws: wss: data: blob:; "
    "img-src 'self' data: blob: https:; "
    "media-src 'self' data: blob: https:; "
    "font-src 'self' data: https:; "
    "style-src 'self' https: 'unsafe-inline'; "
    "script-src 'self' https: 'unsafe-inline' 'unsafe-eval' 'wasm-unsafe-eval'; "
    "worker-src 'self' blob: https:; "
    "frame-src 'self' https: data: blob:; "
    "form-action 'self'; object-src 'none'; frame-ancestors 'self'"
)


_DESKTOP_FRAME_ANCESTORS: set[str] = set()
_DESKTOP_FRAME_ANCESTORS_LOCK = threading.Lock()


def register_desktop_frame_ancestor(origin: str) -> None:
    """Allow an exact loopback CodePulse Web shell origin to frame tokenized previews."""
    parsed = urlsplit((origin or "").strip())
    if parsed.scheme == "http" and (parsed.hostname or "").lower() in {"127.0.0.1", "localhost"} and parsed.port:
        with _DESKTOP_FRAME_ANCESTORS_LOCK:
            _DESKTOP_FRAME_ANCESTORS.add(f"http://{parsed.hostname}:{parsed.port}")


def unregister_desktop_frame_ancestor(origin: str) -> None:
    """Remove a previously registered loopback frame ancestor on server shutdown."""
    parsed = urlsplit((origin or "").strip())
    if parsed.scheme == "http" and (parsed.hostname or "").lower() in {"127.0.0.1", "localhost"} and parsed.port:
        with _DESKTOP_FRAME_ANCESTORS_LOCK:
            _DESKTOP_FRAME_ANCESTORS.discard(f"http://{parsed.hostname}:{parsed.port}")


def _effective_desktop_csp() -> str:
    with _DESKTOP_FRAME_ANCESTORS_LOCK:
        ancestors = sorted(_DESKTOP_FRAME_ANCESTORS)
    if not ancestors:
        return DESKTOP_PREVIEW_CSP
    return DESKTOP_PREVIEW_CSP.replace(
        "frame-ancestors 'self'",
        "frame-ancestors 'self' " + " ".join(ancestors),
    )


def validate_preview_path(args: object) -> None:
    if (not isinstance(args, dict) or set(args) != {'path'}
            or not isinstance(args['path'], str) or not args['path'].strip()
            or any(char in args['path'] for char in '\r\n\x00')
            or Path(args['path']).suffix.lower() not in {'.html', '.htm'}):
        raise ValueError('path 必须是项目中静态 HTML 入口文件；框架开发服务使用现有启动命令')


class _Handler(SimpleHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    # 预览服务的根是"入口 HTML 所在的整个目录"（2026-11-17 审计 P2-10），
    # 页面脚本与该目录下所有文件同源——没有扩展名白名单时，`fetch('/id_rsa')`
    # 或 `fetch('/secrets.json')` 都是 200，还能用 <img src> 把内容外带。
    # 静态页面只可能引用这些资源类型；`.py`、`.env`、密钥、数据库等
    # 一律 403。
    ALLOWED_SUFFIXES = frozenset({
        '.html', '.htm', '.css', '.js', '.mjs', '.json', '.map', '.txt', '.xml', '.webmanifest',
        '.svg', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.avif', '.ico', '.bmp', '.tif', '.tiff',
        '.woff', '.woff2', '.ttf', '.otf', '.eot',
        '.mp3', '.mp4', '.webm', '.ogg', '.wav', '.m4a', '.flac', '.aac',
        '.wasm', '.bin', '.glb', '.gltf', '.obj', '.mtl', '.fbx', '.hdr', '.exr',
        '.tga', '.dds', '.ktx', '.ktx2', '.basis', '.ply', '.stl', '.dae', '.usdz',
        '.glsl', '.vert', '.frag', '.wgsl', '.onnx', '.tflite',
        '.csv', '.tsv', '.md', '.vtt', '.yaml', '.yml', '.toml', '.pdf',
    })

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            # 页内换页、关标签、切到别的预览时客户端会自己掐断连接，传输到一半
            # 就断了。这不是服务端错误，别把 traceback 打到宿主控制台。
            self.close_connection = True

    def _host_allowed(self) -> bool:
        """只接受直接访问本机地址的请求。

        服务已经绑在 127.0.0.1，但这拦不住 DNS 重绑定：恶意页面把自己的域名
        解析到 127.0.0.1，浏览器就认为它和预览服务同源，于是可以读取预览目录
        下的任意非点文件。Host 头是浏览器按真实请求地址填的，重绑定域名不会
        出现在白名单里，因此这一句能挡住它。
        """
        allowed = getattr(self.server, 'allowed_hosts', None)
        if not allowed:
            return True
        return (self.headers.get('Host') or '').strip().lower() in allowed

    def list_directory(self, path: str | PathLike[str]) -> BytesIO | None:
        self.send_error(403, 'Directory listing is disabled')
        return None

    def send_head(self) -> BytesIO | BinaryIO | None:
        from ..permission.rule import secret_file_name

        # GET 与 HEAD 都汇到这里，Host 校验放在唯一入口上。
        if not self._host_allowed():
            self.send_error(403, 'Host not allowed')
            return None
        try:
            target = Path(self.translate_path(self.path)).resolve()
        except (ValueError, OSError):
            # `%00` 等畸形路径在 translate/resolve 阶段抛 ValueError；
            # 给 400 而不是让 traceback 冒到宿主控制台。
            self.send_error(400, 'Invalid request path')
            return None
        root = Path(self.directory).resolve()
        if (not target.is_relative_to(root)
                or any(part.startswith('.') for part in target.relative_to(root).parts)
                or secret_file_name(str(target))):
            self.send_error(403)
            return None
        if target.is_dir():
            for index_name in ('index.html', 'index.htm'):
                candidate = target / index_name
                try:
                    resolved = candidate.resolve()
                except (ValueError, OSError):
                    continue
                if (resolved.is_file() and resolved.is_relative_to(root)
                        and not any(part.startswith('.') for part in resolved.relative_to(root).parts)
                        and resolved.suffix.lower() in self.ALLOWED_SUFFIXES
                        and not secret_file_name(str(resolved))):
                    rel = resolved.relative_to(root).as_posix()
                    self.path = '/' + rel
                    return super().send_head()
            self.send_error(403, 'Directory listing is disabled')
            return None
        if target.is_file() and target.suffix.lower() not in self.ALLOWED_SUFFIXES:
            self.send_error(403, 'File type not served by static preview')
            return None
        return super().send_head()

    def end_headers(self) -> None:
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        # 默认严格同源 PREVIEW_CSP（保障 ui_test 自动化校验及时捕获外链依赖）；
        # 仅当请求携带当前进程桌面端内置预览拦截器附加的合法令牌时，才放行
        # https 外链 CDN 资源（DESKTOP_PREVIEW_CSP）。
        # 两种模式都保留扩展名白名单、Host 校验、隐藏/敏感文件拦截与 object-src 'none'。
        token = (self.headers.get(DESKTOP_PREVIEW_MODE_HEADER) or '').strip()
        if not token:
            try:
                qs = parse_qs(urlsplit(self.path).query)
                token = (qs.get('_cp_preview') or [''])[0].strip()
            except ValueError:
                token = ''
        csp = (
            _effective_desktop_csp()
            if token and hmac.compare_digest(token, DESKTOP_PREVIEW_TOKEN)
            else PREVIEW_CSP
        )
        self.send_header('Content-Security-Policy', csp)
        super().end_headers()


@dataclass
class _PreviewRecord:
    """Session-scoped metadata for an agent-started static preview server."""

    service_id: str
    root: Path
    entry_path: Path
    url: str
    scope: tuple[str, str]
    started_at: float
    ended_at: float | None = None
    status: str = running

    def view(self) -> TerminalView:
        return TerminalView(
            terminal_id=self.service_id,
            command=self.url,
            cwd=str(self.root),
            description=f'静态预览 {self.entry_path.name}',
            status=self.status,
            started_at=self.started_at,
            ended_at=self.ended_at,
            exit_code=0 if self.status != running else None,
            signal='',
            output_bytes=0,
            truncated=False,
        )


class StaticPreviews:
    MAX_SERVERS = 16

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._servers: OrderedDict[Path, tuple[ThreadingHTTPServer, threading.Thread]] = OrderedDict()
        self._records: dict[str, _PreviewRecord] = {}
        self._listeners: list[Callable[[tuple[str, str]], None]] = []

    def subscribe(self, callback: Callable[[tuple[str, str]], None]) -> Callable[[], None]:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                if callback in self._listeners:
                    self._listeners.remove(callback)

        return _unsubscribe

    def _notify(self, scope: tuple[str, str]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(scope)
            except Exception:
                logging.getLogger(__name__).debug("静态预览监听回调失败", exc_info=True)

    def _has_running_record_locked(self, root: Path) -> bool:
        return any(rec.root == root and rec.status == running for rec in self._records.values())

    def start(self, entry: Path, *, scope: tuple[str, str] | None = None) -> dict[str, Any]:
        entry = Path(entry).resolve()
        if not entry.is_file():
            raise ValueError(f'静态预览入口必须是已存在的文件：{entry}')
        root = entry.parent
        norm_scope = scope_key(*scope) if scope and any(scope) else None
        changed_scope: tuple[str, str] | None = None
        evicted: list[tuple[ThreadingHTTPServer, threading.Thread]] = []
        created_server: tuple[ThreadingHTTPServer, threading.Thread] | None = None
        created_service_id: str | None = None
        with self._lock:
            item = self._servers.get(root)
            reused = bool(item and item[1].is_alive())
            if reused:
                self._servers.move_to_end(root)
            else:
                if item is not None:
                    dead = self._servers.pop(root, None)
                    if dead is not None:
                        evicted.append(dead)
                # Drop any dead server entries before checking capacity.
                for cand_root in [k for k, (_srv, thr) in self._servers.items() if not thr.is_alive()]:
                    dead = self._servers.pop(cand_root, None)
                    if dead is not None:
                        evicted.append(dead)
                # Evict least-recently-used idle preview servers (e.g. closed UI preview tabs)
                # so long desktop sessions never silently fall back to scriptless file:// previews.
                while len(self._servers) >= self.MAX_SERVERS:
                    victim = next(
                        (cand_root for cand_root in self._servers if not self._has_running_record_locked(cand_root)),
                        None,
                    )
                    if victim is None:
                        raise ValueError(
                            f'已有 {self.MAX_SERVERS} 个运行中的静态预览服务，请先关闭不再使用的应用会话后重试'
                        )
                    evicted.append(self._servers.pop(victim))
                server = ThreadingHTTPServer(('127.0.0.1', 0), partial(_Handler, directory=str(root)))
                server.daemon_threads = True
                # 端口是动态分配的，白名单只能在绑定之后算。两个名字都要：
                # 探活与 open_preview 用 127.0.0.1，用户手敲地址常用 localhost。
                server.allowed_hosts = {  # type: ignore[attr-defined]
                    f'127.0.0.1:{server.server_port}',
                    f'localhost:{server.server_port}',
                }
                thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .1}, daemon=True,
                                          name='codepulse-static-preview')
                thread.start()
                self._servers[root] = server, thread
                created_server = (server, thread)
            server, _ = self._servers[root]
            url = f'http://127.0.0.1:{server.server_port}/{quote(entry.name)}'
            if norm_scope is not None:
                service_id = f'preview:{server.server_port}:{norm_scope[1] or "root"}'
                existing = self._records.get(service_id)
                if existing is None or existing.status != running or existing.entry_path != entry:
                    self._records[service_id] = _PreviewRecord(
                        service_id=service_id,
                        root=root,
                        entry_path=entry,
                        url=url,
                        scope=norm_scope,
                        started_at=existing.started_at if (existing and existing.status == running) else time.time(),
                    )
                    if existing is None:
                        created_service_id = service_id
                    changed_scope = norm_scope
                if len(self._records) > 128:
                    stale = sorted(
                        (
                            (rec.ended_at or rec.started_at, key)
                            for key, rec in self._records.items()
                            if rec.status != running and key != service_id
                        )
                    )
                    for _ts, stale_key in stale[: max(0, len(self._records) - 128)]:
                        self._records.pop(stale_key, None)
        for old_server, old_thread in evicted:
            old_server.shutdown()
            old_server.server_close()
            old_thread.join(timeout=2)
        # Never use system HTTP proxies for our own loopback health check.
        try:
            with build_opener(ProxyHandler({})).open(Request(url, method='HEAD'), timeout=3) as response:
                if response.status != 200:
                    raise ValueError('静态入口探活失败')
        except Exception:
            if created_server is not None:
                with self._lock:
                    if self._servers.get(root) == created_server:
                        self._servers.pop(root, None)
                    if created_service_id is not None:
                        self._records.pop(created_service_id, None)
                srv, thr = created_server
                srv.shutdown()
                srv.server_close()
                thr.join(timeout=2)
            raise
        if changed_scope is not None:
            self._notify(changed_scope)
        return {'status': 'ready', 'url': url, 'path': str(entry), 'reused': reused,
                'scope': '静态文件服务已探活；尚未进行页面交互或视觉验收'}

    def snapshots(self, scope: tuple[str, str] | None = None) -> tuple[TerminalView, ...]:
        norm_scope = scope_key(*scope) if scope is not None else None
        with self._lock:
            items = []
            for rec in self._records.values():
                if norm_scope is not None and rec.scope != norm_scope:
                    continue
                server_item = self._servers.get(rec.root)
                alive = bool(server_item and server_item[1].is_alive() and rec.status == running)
                if rec.status == running and not alive:
                    rec.status = killed
                    rec.ended_at = rec.ended_at or time.time()
                items.append(rec.view())
        items.sort(key=lambda view: view.started_at)
        return tuple(items)

    def has_port(self, port: int) -> bool:
        with self._lock:
            return any(
                thr.is_alive() and srv.server_port == port
                for srv, thr in self._servers.values()
            )

    def url_of(self, service_id: str) -> str | None:
        with self._lock:
            rec = self._records.get(service_id)
            if rec is None or rec.status != running:
                return None
            server_item = self._servers.get(rec.root)
            if not (server_item and server_item[1].is_alive()):
                return None
            return rec.url

    def entry_of(self, service_id: str) -> Path | None:
        with self._lock:
            rec = self._records.get(service_id)
            return rec.entry_path if rec is not None else None

    def stop_service(self, service_id: str) -> str:
        closing = None
        notify_scope: tuple[str, str] | None = None
        with self._lock:
            rec = self._records.get(service_id)
            if rec is None:
                return 'not_found'
            if rec.status != running:
                return 'already_finished'
            rec.status = killed
            rec.ended_at = time.time()
            notify_scope = rec.scope
            # Only shut down the HTTP server when no other running record shares it.
            still_used = any(
                other is not rec and other.root == rec.root and other.status == running
                for other in self._records.values()
            )
            if not still_used:
                closing = self._servers.pop(rec.root, None)
        if closing is not None:
            server, thread = closing
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        if notify_scope is not None:
            self._notify(notify_scope)
        return 'cancelled'

    def close_scope(self, project: Path | str, session_id: str) -> int:
        """Close running preview records for *(project, session_id)* and shut down unreferenced servers."""
        sid = str(session_id or '').strip()
        if not sid:
            return 0
        norm_scope = scope_key(str(project), sid)
        closing = []
        affected_roots: set[Path] = set()
        now = time.time()
        with self._lock:
            for rec in self._records.values():
                if rec.scope == norm_scope and rec.status == running:
                    rec.status = killed
                    rec.ended_at = now
                    affected_roots.add(rec.root)
            for root in affected_roots:
                if not self._has_running_record_locked(root):
                    item = self._servers.pop(root, None)
                    if item is not None:
                        closing.append(item)
        for server, thread in closing:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        if affected_roots:
            self._notify(norm_scope)
        return len(closing)

    def close_project(self, project: Path | str) -> int:
        """Close any static preview servers rooted inside *project* so the folder can be deleted."""
        target = Path(project).resolve()
        closing = []
        scopes: set[tuple[str, str]] = set()
        now = time.time()
        with self._lock:
            for root in list(self._servers):
                try:
                    if root.resolve().is_relative_to(target):
                        closing.append(self._servers.pop(root))
                except (OSError, ValueError):
                    continue
            for rec in self._records.values():
                try:
                    if rec.root.resolve().is_relative_to(target) and rec.status == running:
                        rec.status = killed
                        rec.ended_at = now
                        scopes.add(rec.scope)
                except (OSError, ValueError):
                    continue
        for server, thread in closing:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        for sc in scopes:
            self._notify(sc)
        return len(closing)

    def close(self) -> None:
        with self._lock:
            items = list(self._servers.values())
            self._servers.clear()
            scopes = {rec.scope for rec in self._records.values() if rec.status == running}
            self._records.clear()
        for server, thread in items:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        for sc in scopes:
            self._notify(sc)


previews = StaticPreviews()
atexit.register(previews.close)


class StartPreview(BaseTool):
    name = 'start_preview'
    timeout = 15
    description = ('为静态 HTML 入口启动或复用本机预览服务，自动分配空闲端口并 HTTP 探活，返回实际 URL。'
                   '桌面端内置预览默认放行 https 外链 CDN 资源，但默认 HTTP 访问与 ui_test 本地校验仍启用严格同源 CSP，'
                   '建议优先使用同目录本地依赖或内联脚本。'
                   '不使用 shell、pythonw 或独立进程；同目录重复调用复用服务，文件修改立即生效。'
                   '然后用 open_preview 在右侧展示，用 browser 或 run 做交互测试。'
                   '仅支持静态 HTML；Vite/Next 等已有开发服务应按项目命令启动并探活。')
    parameters = schema(['path'], path='项目中 HTML 入口文件路径')

    async def _execute(self, args: dict[str, Any]) -> Result:
        validate_preview_path(args)
        entry = self.path(args['path'])
        if not self.sandbox.contains(entry.parent):
            raise SandboxViolation('静态预览需要入口所在目录在项目或受信任目录范围内')
        if not entry.is_file():
            return Result('HTML 入口文件不存在', True, 'file_not_found')
        payload = await asyncio.to_thread(previews.start, entry, scope=current_scope())
        return Result(json.dumps(payload, ensure_ascii=False))
