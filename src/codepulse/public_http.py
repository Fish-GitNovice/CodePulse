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
import threading
import time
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
                or url.username or url.password or "@" in url.netloc or "\\" in url.netloc
                or (not allow_custom_ports and port not in {None, 80, 443})
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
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


def classify_browser_host(
    hostname: str,
    *,
    resolve: bool = True,
    empty_kind: str = "metadata",
    allow_fake_ip_domain: bool = False,
    split_local: bool = False,
) -> str:
    """Classify a browser target hostname/IP.

    Default (``split_local=False``) returns ``metadata``, ``local``, or ``public``.
    With ``split_local=True``, ``local`` is split into ``loopback`` and ``private_lan``.
    """
    host = (hostname or "").strip("[]").lower()
    if not host:
        return empty_kind
    if host == "localhost" or host.endswith(".localhost"):
        return "loopback" if split_local else "local"
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        ips.append(ipaddress.ip_address(host))
    except ValueError:
        if not resolve:
            return "public"
        try:
            for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
                addr = item[4][0].split("%", 1)[0]
                ips.append(ipaddress.ip_address(addr))
        except (OSError, ValueError):
            return "metadata"
    if not ips:
        return "metadata"
    normalized = [
        ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
        for ip in ips
    ]
    skip_fake_ip = allow_fake_ip_domain and is_public_domain_name(host)
    for check in normalized:
        is_fake_ip = any(check in net for net in _FAKE_IP_NETWORKS)
        if is_fake_ip and skip_fake_ip:
            continue
        if (str(check) in _METADATA_ADDRESSES or check.is_link_local
                or any(check in net for net in _SHARED_NETWORKS)
                or check.is_multicast or is_fake_ip):
            return "metadata"
    has_loopback = False
    has_private_lan = False
    for check in normalized:
        # 198.18.0.0/15 is treated as is_private=True by stdlib ipaddress.
        if skip_fake_ip and any(check in net for net in _FAKE_IP_NETWORKS):
            continue
        if check.is_loopback:
            has_loopback = True
        elif check.is_private or check.is_unspecified or check.is_reserved:
            has_private_lan = True
    if has_private_lan:
        return "private_lan" if split_local else "local"
    if has_loopback:
        return "loopback" if split_local else "local"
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


_INTERNAL_DOMAIN_SUFFIXES = (
    ".internal", ".local", ".localdomain", ".localnet",
    ".lan", ".corp", ".home", ".arpa", ".localhost", ".intranet", ".private",
)
_TUN_FAKE_IP_CANARIES = ("example.com", "iana.org")
_TUN_CACHE_TTL_SECONDS = 30.0
_TUN_CACHE_LOCK = threading.Lock()
_TUN_CACHE: tuple[int, float, bool] | None = None


def is_public_domain_name(hostname: str) -> bool:
    """Return True only for multi-label non-literal domain names outside local/internal suffixes."""
    host = (hostname or "").strip("[]").rstrip(".").lower()
    if not host or "." not in host or host == "localhost" or host.endswith(_INTERNAL_DOMAIN_SUFFIXES):
        return False
    return not _is_literal_ip(host)


def is_tun_fake_ip_environment(*, force_refresh: bool = False) -> bool:
    """Detect whether host DNS is intercepted by a local TUN proxy fake-ip pool.

    Probes two independent public canary domains and requires both to resolve cleanly
    to distinct addresses inside the fake-ip pool (``198.18.0.0/15`` or ``2001:2::/48``).
    Real Clash/Surge/sing-box TUN resolvers allocate unique fake IPs per domain so TCP
    connections can reverse-map back to the hostname, whereas a single-host DNS spoof
    or static fake-ip override cannot satisfy distinct per-domain pool allocation.
    """
    global _TUN_CACHE
    resolver_id = id(socket.getaddrinfo)
    now = time.monotonic()
    if not force_refresh:
        with _TUN_CACHE_LOCK:
            if _TUN_CACHE is not None and _TUN_CACHE[0] == resolver_id and _TUN_CACHE[1] > now:
                return _TUN_CACHE[2]
    detected = False
    try:
        per_canary: list[set[str]] = []
        for canary in _TUN_FAKE_IP_CANARIES:
            answers = socket.getaddrinfo(canary, 443, type=socket.SOCK_STREAM)
            addrs = list(dict.fromkeys(item[4][0].split("%", 1)[0] for item in answers))
            if not addrs:
                per_canary = []
                break
            fake_addrs = {addr for addr in addrs if _is_fake_ip_address(addr)}
            has_non_public_non_fake = any(
                not _is_fake_ip_address(addr) and bool(_address_reason(addr))
                for addr in addrs
            )
            if not fake_addrs or has_non_public_non_fake:
                per_canary = []
                break
            per_canary.append(fake_addrs)
        if len(per_canary) == len(_TUN_FAKE_IP_CANARIES):
            union_fake = set().union(*per_canary)
            detected = len(union_fake) >= 2 and per_canary[0] != per_canary[1]
    except (OSError, ValueError):
        detected = False
    with _TUN_CACHE_LOCK:
        _TUN_CACHE = (resolver_id, now + _TUN_CACHE_TTL_SECONDS, detected)
    return detected


def _is_literal_ip(hostname: str) -> bool:
    try:
        host = (hostname or "").strip("[]")
        ipaddress.ip_address(host)
        return True
    except ValueError:
        try:
            socket.inet_aton(host.rstrip("."))
            return True
        except OSError:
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
    return next((ip for ip in addresses if not _is_fake_ip_address(ip)), addresses[0])


def proxy_url_for(url: str) -> str | None:
    """返回适用于 ``url`` 的系统/环境 HTTP(S) 代理地址；不代理本机或非公网字面 IP。"""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip("[]").lower()
    if scheme not in {"http", "https"} or not host:
        return None
    if host == "localhost" or host.endswith(".localhost"):
        return None
    if "." not in host or host.endswith(_INTERNAL_DOMAIN_SUFFIXES):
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


def public_target(url: str, *, allow_custom_ports: bool = False, allow_fake_ip: bool = False) -> tuple[str, str]:
    """同步解析并校验目标，返回 (主机名, 已验证的 IP)。线程内下载用它。"""
    parsed = urlsplit(http_url(url, allow_custom_ports=allow_custom_ports))
    answers = socket.getaddrinfo(
        parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    allow_domain_fake_ip = allow_fake_ip and is_public_domain_name(parsed.hostname or "")
    return parsed.hostname, _checked(
        list(dict.fromkeys(answer[4][0] for answer in answers)),
        allow_fake_ip=allow_domain_fake_ip,
    )


async def public_target_async(
    url: str,
    *,
    allow_custom_ports: bool = False,
    allow_fake_ip: bool = False,
) -> tuple[str, str]:
    parsed = urlsplit(http_url(url, allow_custom_ports=allow_custom_ports))
    answers = await asyncio.get_running_loop().getaddrinfo(
        parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    allow_domain_fake_ip = allow_fake_ip and is_public_domain_name(parsed.hostname or "")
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
    content: bytes | None = None,
    allow_custom_ports: bool = False,
    allow_fake_ip: bool = False,
):
    """Only connect to a validated address, including on DNS and transport failures."""
    validated = http_url(url, allow_custom_ports=allow_custom_ports)
    host, address = public_target(
        validated, allow_custom_ports=allow_custom_ports, allow_fake_ip=allow_fake_ip,
    )
    with httpx.Client(
        transport=PinnedTransport(host, address), trust_env=False,
        timeout=timeout, follow_redirects=False, headers=headers,
    ) as client:
        kwargs = {"content": content} if content is not None else {}
        with client.stream(method, validated, **kwargs) as response:
            yield response
