"""Desktop preview requests cross the worker/UI boundary without opening an OS browser."""
from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit

from ..automation.browser import http_url
from ..events import PreviewRequested
from pathlib import Path
from typing import Any

from ..permission.sandbox import PathSandbox
from .base import BaseTool, Result, schema


def preview_url(args: object) -> str:
    if (not isinstance(args, dict) or set(args) != {'url'}
            or not isinstance(args['url'], str) or not args['url'].strip()
            or any(char in args['url'] for char in '\r\n\x00')
            or len(args['url']) > 8000):
        raise ValueError('仅接受非空的 url 参数（HTTP/HTTPS 网址）')
    parsed = urlsplit(http_url(args['url'].strip()))
    return parsed._replace(path=parsed.path or '/').geturl()


class OpenPreview(BaseTool):
    name = 'open_preview'
    timeout = 55
    description = (
        '在 CodePulse 右侧面板的内嵌浏览器中打开项目网页或前端预览，并展开面板、选中浏览器标签。'
        '用户要求在右侧、内嵌浏览器、应用内查看前端时使用此工具；不会打开独立或系统浏览器。'
        '先启动项目服务并核实实际地址，再传入 HTTP/HTTPS URL；不要猜测端口。'
        '返回实际加载状态、URL 和标题；加载失败须处理服务或地址问题，不得声称已打开。'
        '此工具用于展示页面，不提供点击或表单自动化，也不等于完整功能验收。')
    parameters = schema(['url'], url='已启动项目的前端地址，例如 http://localhost:5173；也支持 HTTPS')

    def __init__(self, cwd: str | Path, sink: Any, *, sandbox: PathSandbox | None = None) -> None:
        super().__init__(cwd, sandbox=sandbox)
        self.sink = sink

    async def _execute(self, args: dict[str, Any]) -> Result:
        url = preview_url(args)
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.sink.put(PreviewRequested(url, future, loop))
        try:
            payload = await asyncio.wait_for(future, 50)
        except TimeoutError:
            return Result('右侧浏览器未及时确认页面加载，不能确认预览成功。', True, 'preview_timeout')
        return Result(json.dumps(payload, ensure_ascii=False), payload.get('status') != 'loaded',
                      payload.get('code', 'ok'))
