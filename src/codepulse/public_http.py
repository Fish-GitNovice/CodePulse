"""按 URL 读取外部内容的公共防护：规范化校验、公共地址解析、IP pinning。

一切「给我一个 URL 就去读」的入口（web_fetch、图片下载、Skill 安装）共用：
先校验 URL 形态（http/https、无账号密码、标准端口），再把域名解析出的全部
地址限定为公网（拒绝本机、内网、云元数据），最后把连接 pin 在已校验的 IP
上，消除校验与连接之间的 DNS 重绑定窗口。重定向不自动跟随，每一跳都必须
重新走一遍完整校验。
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx


class PublicAddressError(ValueError):
    """目标不是公共 http(s) 地址：本机、内网或云元数据服务一律拒绝。"""


def http_url(value: str) -> str:
    try:
        url = urlsplit(value.strip())
        if (url.scheme not in {"http", "https"} or not url.hostname
                or url.username or url.password or url.port not in {None, 80, 443}
                or any(c in value for c in "\r\n\x00")):
            raise ValueError
        return url.geturl()
    except ValueError:
        raise PublicAddressError("只支持不含账号密码、使用标准端口的 HTTP/HTTPS 地址") from None


def is_public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped:
                return is_public_address(str(address.ipv4_mapped))
            if address.sixtofour or address.teredo or address.is_site_local:
                return False
        return address.is_global and not address.is_multicast
    except ValueError:
        return False


def _checked(addresses: list[str]) -> str:
    if not addresses or any(not is_public_address(ip) for ip in addresses):
        raise PublicAddressError("仅允许公共地址，不能访问本机、内网或云元数据服务")
    return addresses[0]


def public_target(url: str) -> tuple[str, str]:
    """同步解析并校验目标，返回 (主机名, 已验证的 IP)。线程内下载用它。"""
    parsed = urlsplit(http_url(url))
    answers = socket.getaddrinfo(
        parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    return parsed.hostname, _checked(list(dict.fromkeys(answer[4][0] for answer in answers)))


async def public_target_async(url: str) -> tuple[str, str]:
    parsed = urlsplit(http_url(url))
    answers = await asyncio.get_running_loop().getaddrinfo(
        parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    return parsed.hostname, _checked(list(dict.fromkeys(answer[4][0] for answer in answers)))


class PinnedTransport(httpx.BaseTransport):
    """连接到已校验的 IP，同时保留 Host 头与 TLS 证书校验。"""

    def __init__(self, hostname: str, address: str):
        self.hostname, self.address = hostname, address
        self.transport = httpx.HTTPTransport(trust_env=False)

    def handle_request(self, request):
        if request.url.host != self.hostname:
            raise PublicAddressError("连接的目标与已校验地址不一致")
        request.headers["Host"] = request.url.netloc.decode("ascii")
        request.extensions["sni_hostname"] = self.hostname
        request.url = request.url.copy_with(host=self.address)
        return self.transport.handle_request(request)

    def close(self):
        self.transport.close()


class AsyncPinnedTransport(httpx.AsyncBaseTransport):
    """PinnedTransport 的异步版，供事件循环内的网页读取使用。"""

    def __init__(self, hostname: str, address: str):
        self.hostname, self.address = hostname, address
        self.transport = httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        if request.url.host != self.hostname:
            raise PublicAddressError("连接的目标与已校验地址不一致")
        request.headers["Host"] = request.url.netloc.decode("ascii")
        request.extensions["sni_hostname"] = self.hostname
        request.url = request.url.copy_with(host=self.address)
        return await self.transport.handle_async_request(request)

    async def aclose(self):
        await self.transport.aclose()
