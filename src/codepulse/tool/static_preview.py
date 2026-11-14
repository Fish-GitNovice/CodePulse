"""Reusable, loopback-only static preview without shell or child processes."""
from __future__ import annotations

import asyncio
import atexit
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from urllib.parse import quote
from urllib.request import build_opener, ProxyHandler, Request

from .base import BaseTool, Result, SandboxViolation, schema


def validate_preview_path(args):
    if (not isinstance(args, dict) or set(args) != {'path'}
            or not isinstance(args['path'], str) or not args['path'].strip()
            or any(char in args['path'] for char in '\r\n\x00')
            or Path(args['path']).suffix.lower() not in {'.html', '.htm'}):
        raise ValueError('path 必须是项目中静态 HTML 入口文件；框架开发服务使用现有启动命令')


class _Handler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            # 页内换页、关标签、切到别的预览时客户端会自己掐断连接，传输到一半
            # 就断了。这不是服务端错误，别把 traceback 打到宿主控制台。
            self.close_connection = True

    def _host_allowed(self):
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

    def list_directory(self, path):
        self.send_error(403, 'Directory listing is disabled')
        return None

    def send_head(self):
        # GET 与 HEAD 都汇到这里，Host 校验放在唯一入口上。
        if not self._host_allowed():
            self.send_error(403, 'Host not allowed')
            return None
        target = Path(self.translate_path(self.path)).resolve()
        root = Path(self.directory).resolve()
        if not target.is_relative_to(root) or any(part.startswith('.') for part in target.relative_to(root).parts):
            self.send_error(403)
            return None
        return super().send_head()

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()


class StaticPreviews:
    def __init__(self):
        self._lock = threading.Lock()
        self._servers = {}

    def start(self, entry):
        root = entry.parent
        with self._lock:
            item = self._servers.get(root)
            reused = bool(item and item[1].is_alive())
            if not reused:
                if len(self._servers) >= 16:
                    raise ValueError('已有 16 个静态预览目录，请先关闭不再使用的应用会话后重启')
                server = ThreadingHTTPServer(('127.0.0.1', 0), partial(_Handler, directory=str(root)))
                server.daemon_threads = True
                # 端口是动态分配的，白名单只能在绑定之后算。两个名字都要：
                # 探活与 open_preview 用 127.0.0.1，用户手敲地址常用 localhost。
                server.allowed_hosts = {
                    f'127.0.0.1:{server.server_port}',
                    f'localhost:{server.server_port}',
                }
                thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .1}, daemon=True,
                                          name='codepulse-static-preview')
                thread.start()
                self._servers[root] = server, thread
            server, _ = self._servers[root]
            url = f'http://127.0.0.1:{server.server_port}/{quote(entry.name)}'
        # Never use system HTTP proxies for our own loopback health check.
        with build_opener(ProxyHandler({})).open(Request(url, method='HEAD'), timeout=3) as response:
            if response.status != 200:
                raise ValueError('静态入口探活失败')
        return {'status': 'ready', 'url': url, 'path': str(entry), 'reused': reused,
                'scope': '静态文件服务已探活；尚未进行页面交互或视觉验收'}

    def close(self):
        with self._lock:
            items, self._servers = list(self._servers.values()), {}
        for server, thread in items:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


previews = StaticPreviews()
atexit.register(previews.close)


class StartPreview(BaseTool):
    name = 'start_preview'
    timeout = 15
    description = ('为静态 HTML 入口启动或复用本机预览服务，自动分配空闲端口并 HTTP 探活，返回实际 URL。'
                   '不使用 shell、pythonw 或独立进程；同目录重复调用复用服务，文件修改立即生效。'
                   '然后用 open_preview 在右侧展示，用 browser 或 run 做交互测试。'
                   '仅支持静态 HTML；Vite/Next 等已有开发服务应按项目命令启动并探活。')
    parameters = schema(['path'], path='项目中 HTML 入口文件路径')

    async def _execute(self, args):
        validate_preview_path(args)
        entry = self.path(args['path'])
        if not self.sandbox.contains(entry.parent):
            raise SandboxViolation('静态预览需要入口所在目录在项目或受信任目录范围内')
        if not entry.is_file():
            raise ValueError('HTML 入口文件不存在')
        payload = await asyncio.to_thread(previews.start, entry)
        return Result(json.dumps(payload, ensure_ascii=False))
