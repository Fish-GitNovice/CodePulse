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


# 本机 TUN 代理（Clash / Surge / sing-box 等）把域名解析成这个段的虚拟地址，
# 连接本身能通，但地址不是真实主机，且会让"公网/内网"的判定失真。
_FAKE_IP_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"),)
# 运营商级 NAT 段：不是公网可达地址，部分代理也会从这里取虚拟地址。
_SHARED_NETWORKS = (ipaddress.ip_network("100.64.0.0/10"),)
# 云厂商元数据服务：拒绝是安全要求，不是网络问题。
_METADATA_ADDRESSES = frozenset({
    "169.254.169.254", "169.254.170.2", "100.100.100.200", "fd00:ec2::254", "fd00:ec2::123",
})


def _address_reason(value: str) -> str:
    """一句话说明这个地址为什么不能读；公网单播返回空串。"""
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return _address_reason(str(address.ipv4_mapped))
    if any(address in network for network in _FAKE_IP_NETWORKS):
        return "本机代理的 fake-ip 虚拟地址"
    if str(address) in _METADATA_ADDRESSES:
        return "云服务器元数据地址"
    if any(address in network for network in _SHARED_NETWORKS):
        return "运营商共享地址（CGNAT）"
    if address.is_loopback:
        return "本机回环地址"
    if address.is_link_local:
        return "链路本地地址"
    if isinstance(address, ipaddress.IPv6Address) and (address.sixtofour or address.teredo):
        return "IPv6 隧道地址"
    if isinstance(address, ipaddress.IPv6Address) and address.is_site_local:
        return "IPv6 站点本地地址"
    if address.is_multicast:
        return "组播地址"
    if address.is_unspecified:
        return "未指定地址"
    if address.is_private:
        return "内网或共享地址"
    if address.is_reserved:
        return "保留地址"
    if not address.is_global:
        return "非公网地址"
    return ""


def address_problem(value: str) -> str:
    """给界面用的一句可行动说明；能读时返回空串。

    折叠行的短原因有长度上限（`desktop_tools._first_failure_line`），
    所以这里只留"解析到哪 + 为什么 + 怎么办"，完整诊断交给展开后的原始输出。
    """
    try:
        reason = _address_reason(value)
    except ValueError:
        return f"无法识别的地址 {value}"
    if not reason:
        return ""
    if "fake-ip" in reason:
        return f"目标解析到 {value}，本机代理的 fake-ip，请关掉代理或换 DNS"
    return f"目标解析到 {value}，{reason}，已拒绝"


def _checked(addresses: list[str]) -> str:
    if not addresses:
        raise PublicAddressError("未能解析出任何地址（域名不存在或本机网络不可用）")
    for address in addresses:
        problem = address_problem(address)
        if problem:
            raise PublicAddressError(problem)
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
