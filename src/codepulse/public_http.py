"""按 URL 读取外部内容的公共防护：规范化校验、公共地址解析、IP pinning。

一切「给我一个 URL 就去读」的入口（web_fetch、图片下载、Skill 安装）共用：
先校验 URL 形态（http/https、无账号密码、标准端口），再把域名解析出的全部
地址限定为公网（拒绝本机、内网、云元数据），最后把连接 pin 在已校验的 IP
上，消除校验与连接之间的 DNS 重绑定窗口。重定向不自动跟随，每一跳都必须
重新走一遍完整校验。
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import ipaddress
import re
import socket
import urllib.request
from urllib.parse import urlsplit

import httpx


class PublicAddressError(ValueError):
    """目标不是公共 http(s) 地址：本机、内网或云元数据服务一律拒绝。"""


def http_url(value: str, *, allow_custom_ports: bool = False) -> str:
    try:
        stripped = value.strip()
        url = urlsplit(stripped)
        port = url.port
        if (url.scheme not in {"http", "https"} or not url.hostname
                or url.username or url.password or "@" in url.netloc
                or (not allow_custom_ports and port not in {None, 80, 443})
                or any(ord(c) < 32 for c in value)):
            raise ValueError
        return url.geturl()
    except ValueError:
        msg = "只支持不含账号密码的有效 HTTP/HTTPS 地址" if allow_custom_ports else "只支持不含账号密码、使用标准端口的 HTTP/HTTPS 地址"
        raise PublicAddressError(msg) from None


def is_public_address(value: str) -> bool:
    try:
        return not _address_reason(value)
    except ValueError:
        return False


_LINK_SCHEME_RE = re.compile(r"\s*([a-z][a-z\d+.-]*):", re.I)


def is_safe_markdown_href(href: str) -> bool:
    """Allow only http(s) URLs or local relative/fragment anchors in rendered Markdown."""
    if not href:
        return True
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in href):
        return False
    stripped = href.lstrip()
    if stripped.startswith(("//", "\\", "~/", "~\\")) or stripped == "~":
        return False
    compact = re.sub(r"\s+", "", stripped)
    scheme = _LINK_SCHEME_RE.match(compact)
    if scheme and scheme.group(1).lower() not in {"http", "https"}:
        return False
    return True


def classify_browser_host(hostname: str, *, resolve: bool = True, empty_kind: str = "metadata") -> str:
    """Classify a browser target hostname/IP into ``metadata``, ``local``, or ``public``."""
    host = (hostname or "").strip("[]").lower()
    if not host:
        return empty_kind
    if host == "localhost" or host.endswith(".localhost"):
        return "local"
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    literal = True
    try:
        ips.append(ipaddress.ip_address(host))
    except ValueError:
        literal = False
        if not resolve:
            return "public"
        try:
            for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
                addr = item[4][0].split("%", 1)[0]
                ips.append(ipaddress.ip_address(addr))
        except OSError:
            return "public"
    normalized = [
        ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
        for ip in ips
    ]
    for check in normalized:
        if (str(check) in _METADATA_ADDRESSES or check.is_link_local
                or any(check in net for net in _SHARED_NETWORKS)
                or (literal and any(check in net for net in _FAKE_IP_NETWORKS))):
            return "metadata"
    for check in normalized:
        if check.is_loopback or check.is_private or check.is_unspecified or check.is_reserved:
            if not literal and any(check in net for net in _FAKE_IP_NETWORKS):
                continue
            return "local"
    return "public"


# 本机 TUN 代理（Clash / Surge / sing-box 等）把域名解析成这个段的虚拟地址，
# 连接本身能通，但地址不是真实主机，且会让"公网/内网"的判定失真。
_FAKE_IP_NETWORKS = (
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("2001:2::/48"),
)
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


def _is_fake_ip_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address in network for network in _FAKE_IP_NETWORKS)


def _is_literal_ip(hostname: str) -> bool:
    try:
        ipaddress.ip_address((hostname or "").strip("[]"))
        return True
    except ValueError:
        return False


def _checked(addresses: list[str], *, allow_fake_ip: bool = False) -> str:
    if not addresses:
        raise PublicAddressError("未能解析出任何地址（域名不存在或本机网络不可用）")
    for address in addresses:
        if allow_fake_ip and _is_fake_ip_address(address):
            continue
        problem = address_problem(address)
        if problem:
            raise PublicAddressError(problem)
    return addresses[0]


def proxy_url_for(url: str) -> str | None:
    """返回适用于 ``url`` 的系统/环境 HTTP(S) 代理地址；不代理本机或非公网字面 IP。"""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip("[]").lower()
    if scheme not in {"http", "https"} or not host:
        return None
    if host == "localhost" or host.endswith(".localhost"):
        return None
    if "." not in host or host.endswith((".internal", ".local", ".lan", ".corp", ".home", ".arpa")):
        return None
    if _is_literal_ip(host) and address_problem(host):
        return None
    try:
        if urllib.request.proxy_bypass(host):
            return None
    except Exception:
        pass
    proxies = urllib.request.getproxies()
    proxy = (proxies.get(scheme) or proxies.get("all") or "").strip()
    if not proxy:
        return None
    if "://" not in proxy:
        proxy = f"http://{proxy}"
    if urlsplit(proxy).scheme.lower() not in {"http", "https", "socks5", "socks5h"}:
        return None
    return proxy


def public_target(url: str, *, allow_custom_ports: bool = False, allow_fake_ip: bool = True) -> tuple[str, str]:
    """同步解析并校验目标，返回 (主机名, 已验证的 IP)。线程内下载用它。"""
    parsed = urlsplit(http_url(url, allow_custom_ports=allow_custom_ports))
    answers = socket.getaddrinfo(
        parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    allow_domain_fake_ip = allow_fake_ip and not _is_literal_ip(parsed.hostname or "")
    return parsed.hostname, _checked(
        list(dict.fromkeys(answer[4][0] for answer in answers)),
        allow_fake_ip=allow_domain_fake_ip,
    )


async def public_target_async(
    url: str,
    *,
    allow_custom_ports: bool = False,
    allow_fake_ip: bool = True,
) -> tuple[str, str]:
    parsed = urlsplit(http_url(url, allow_custom_ports=allow_custom_ports))
    answers = await asyncio.get_running_loop().getaddrinfo(
        parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    allow_domain_fake_ip = allow_fake_ip and not _is_literal_ip(parsed.hostname or "")
    return parsed.hostname, _checked(
        list(dict.fromkeys(answer[4][0] for answer in answers)),
        allow_fake_ip=allow_domain_fake_ip,
    )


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


@contextmanager
def open_public_stream(
    url: str,
    *,
    timeout: float = 30.0,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    allow_custom_ports: bool = False,
):
    """同步请求公网 URL：优先校验并 pin IP 直连，遇连接失败或 DNS 缺失时自动回退系统代理。

    绝不绕过 SSRF 拒绝（内网、回环、云元数据、字面 fake-ip 均直接抛出 PublicAddressError）。
    """
    validated = http_url(url, allow_custom_ports=allow_custom_ports)
    proxy_fallback: str | None = None
    try:
        host, address = public_target(validated, allow_custom_ports=allow_custom_ports)
    except OSError:
        proxy_fallback = proxy_url_for(validated)
        if not proxy_fallback:
            raise
        host = address = ""
    except PublicAddressError as exc:
        if "未能解析出任何地址" in str(exc):
            proxy_fallback = proxy_url_for(validated)
        if not proxy_fallback:
            raise
        host = address = ""

    if proxy_fallback:
        with httpx.Client(
            proxy=proxy_fallback,
            trust_env=False,
            timeout=timeout,
            follow_redirects=False,
            headers=headers,
        ) as client:
            with client.stream(method, validated) as response:
                yield response
        return

    yielded = False
    try:
        with httpx.Client(
            transport=PinnedTransport(host, address),
            trust_env=False,
            timeout=timeout,
            follow_redirects=False,
            headers=headers,
        ) as client:
            with client.stream(method, validated) as response:
                yielded = True
                yield response
        return
    except (httpx.ConnectError, httpx.ConnectTimeout):
        if yielded:
            raise
        fallback = proxy_url_for(validated)
        if not fallback:
            raise
    with httpx.Client(
        proxy=fallback,
        trust_env=False,
        timeout=timeout,
        follow_redirects=False,
        headers=headers,
    ) as proxy_client:
        with proxy_client.stream(method, validated) as response:
            yield response
