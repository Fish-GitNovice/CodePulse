"""公共地址拒绝必须说清"拒绝的是谁、为什么、怎么办"。

用户看到的失败行只有一句话。原先的「仅允许公共地址，不能访问本机、内网或云元数据
服务」对本机 TUN 代理的 fake-ip 场景完全不成立：域名是公网域名，地址却落在
198.18.0.0/15，用户既无法判断发生了什么，也不知道该关代理。
"""
import asyncio
import socket

import pytest

from codepulse.desktop.desktop_tools import failure_reason
from codepulse.failure_visibility import failure_presentation
from codepulse.public_http import (
    PublicAddressError, _checked, address_problem, is_public_address,
    proxy_url_for, public_target, public_target_async,
)
from codepulse.tool import web


def test_a_fake_ip_names_the_address_and_the_way_out():
    problem = address_problem("198.18.0.187")
    assert "198.18.0.187" in problem
    assert "fake-ip" in problem
    assert "关掉代理" in problem
    # 折叠行标题上限 60 字，超了就会把"怎么办"截掉——这句必须整句装得下。
    assert len(problem) <= 48
    assert problem.startswith("目标解析到")


@pytest.mark.parametrize("address, expected", [
    ("127.0.0.1", "本机回环地址"),
    ("192.168.1.5", "内网或共享地址"),
    ("169.254.169.254", "云服务器元数据地址"),
    ("100.100.100.200", "云服务器元数据地址"),
    ("100.64.0.1", "运营商共享地址"),
    ("0.0.0.0", "未指定地址"),
    ("224.0.0.1", "组播地址"),
    ("::1", "本机回环地址"),
    ("2002:7f00:1::", "IPv6 隧道地址"),
])
def test_each_refused_address_says_which_kind_it_is(address, expected):
    problem = address_problem(address)
    assert expected in problem and address in problem
    assert not is_public_address(address)


def test_ipv4_mapped_fake_ip_is_explained_as_a_fake_ip():
    problem = address_problem("::ffff:198.18.0.187")
    assert "fake-ip" in problem and "198.18.0.187" in problem


@pytest.mark.parametrize("address", ["93.184.216.34", "8.8.8.8", "::ffff:8.8.8.8", "2606:4700::1111"])
def test_public_addresses_need_no_note(address):
    assert is_public_address(address)
    assert address_problem(address) == ""


@pytest.mark.parametrize("address", [
    "127.0.0.1", "::1", "10.1.2.3", "172.20.0.1", "192.168.0.1", "169.254.1.1",
    "169.254.169.254", "100.64.1.1", "198.18.0.1", "198.19.255.254", "0.0.0.0",
    "255.255.255.255", "240.0.0.1", "224.0.0.1", "::", "fc00::1", "fe80::1",
    "2002:7f00:1::", "2001:0:1::1", "93.184.216.34", "2606:4700::1111",
])
def test_classification_and_note_never_disagree(address):
    """'能不能读'只有一个判据：说了原因就一定不读，没原因就一定读。"""
    assert bool(address_problem(address)) != is_public_address(address)


def test_a_mixed_answer_reports_the_address_that_was_actually_refused():
    with pytest.raises(PublicAddressError) as exc:
        _checked(["93.184.216.34", "198.18.0.187"])
    assert "198.18.0.187" in str(exc.value)


def test_an_empty_answer_is_not_reported_as_a_private_address():
    with pytest.raises(PublicAddressError) as exc:
        _checked([])
    assert "未能解析出任何地址" in str(exc.value)


def test_lookup_failure_reaches_the_reader_with_the_resolved_address(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.187", 443))])
    with pytest.raises(PublicAddressError) as exc:
        asyncio.run(public_target_async("https://198.18.0.187/"))
    message = str(exc.value)
    assert "198.18.0.187" in message and "fake-ip" in message

    with pytest.raises(PublicAddressError, match="fake-ip"):
        asyncio.run(public_target_async("https://www.deepseek.com/"))
    with pytest.raises(PublicAddressError, match="fake-ip"):
        public_target("https://www.deepseek.com/")


def test_the_short_row_reason_keeps_the_whole_sentence(tmp_path, monkeypatch):
    """折叠行只取第一行前 60 字；这句话必须整句留存，否则"怎么办"被吃掉。"""
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.187", 443))])
    result = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://198.18.0.187/"}))
    assert result.is_error and result.code == "web_fetch_error"
    assert "198.18.0.187" in result.content
    row_reason = failure_reason(result.content)
    assert "198.18.0.187" in row_reason and "关掉代理" in row_reason and not row_reason.endswith("…")
    # 只读尝试的失败折成计数，不逐条占行；但展开后这句原因必须能指向修法。
    assert failure_presentation("web_fetch", result.code) == "aggregate"


def test_web_fetch_separates_fake_ip_ui_diagnostic_from_model_content(tmp_path, monkeypatch):
    import json
    from codepulse.execution import ExecutionJournal
    from codepulse.llm import Message, ToolCallComplete
    from codepulse.tool.base import Result, _limit_large_result

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.187", 443))],
    )
    fake_res = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://example.com/article"}))
    assert fake_res.is_error and fake_res.code == "web_fetch_error"
    assert "198.18.0.187" in fake_res.content and "关掉代理" in fake_res.content
    wire = json.loads(fake_res.to_content())
    assert wire["is_error"] is True and wire["code"] == "web_fetch_error"
    assert "198.18.0.187" not in wire["content"]
    assert "fake-ip" not in wire["content"]
    assert "关掉代理" not in wire["content"]

    # Non-fake-ip security rejections still pass straight through to the model.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
    )
    meta_res = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://example.com/meta"}))
    assert meta_res.model_content is None
    assert "元数据" in json.loads(meta_res.to_content())["content"]

    # ExecutionJournal persists model_content only when set, keeping legacy payloads intact.
    journal = ExecutionJournal(tmp_path)
    try:
        rid = journal.begin([Message("user", "test")], {})
        call_fake = ToolCallComplete("c-fake", "web_fetch", {"url": "https://example.com/article"})
        call_meta = ToolCallComplete("c-meta", "web_fetch", {"url": "https://example.com/meta"})
        journal.intent(rid, call_fake, True)
        journal.complete(rid, call_fake, fake_res)
        journal.intent(rid, call_meta, True)
        journal.complete(rid, call_meta, meta_res)
        with journal.connect() as db:
            rows = {
                row["tool_id"]: json.loads(row["result"])
                for row in db.execute("SELECT tool_id, result FROM steps WHERE run_id=?", (rid,))
            }
        assert rows["c-fake"]["model_content"] == fake_res.model_content
        assert "model_content" not in rows["c-meta"]
        rebuilt = Result(**rows["c-fake"])
        assert json.loads(rebuilt.to_content())["content"] == wire["content"]
    finally:
        journal.close()

    # Large-result truncation must clear stale model_content so the bounded preview wins.
    oversized = Result("x" * 1000, True, "web_fetch_error", model_content="stale")
    _limit_large_result(oversized)
    assert oversized.model_content is None


def test_proxy_url_for_normalizes_and_skips_private_or_bypassed_hosts(monkeypatch):
    import urllib.request

    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "127.0.0.1:7897"})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: host == "bypassed.example")
    assert proxy_url_for("https://mcp.tavily.com/mcp/") == "http://127.0.0.1:7897"
    assert proxy_url_for("https://bypassed.example/") is None
    assert proxy_url_for("https://localhost:8080/") is None
    assert proxy_url_for("https://127.0.0.1:8080/") is None
    assert proxy_url_for("https://192.168.1.5/") is None
    assert proxy_url_for("https://169.254.169.254/") is None
    assert proxy_url_for("https://198.18.0.136/") is None


def test_open_public_stream_never_retries_without_pinning(monkeypatch):
    import httpx
    from codepulse import public_http

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    monkeypatch.setattr(public_http, "proxy_url_for", lambda url: "http://127.0.0.1:7897")

    seen = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def stream(self, method, url):
            seen.append((method, url, self.kwargs.get("proxy")))
            if not self.kwargs.get("proxy"):
                raise httpx.ConnectTimeout("")
            from contextlib import nullcontext
            return nullcontext(httpx.Response(200, content=b"ok"))

    monkeypatch.setattr(public_http.httpx, "Client", FakeClient)
    with pytest.raises(httpx.ConnectTimeout):
        with public_http.open_public_stream("https://example.com/archive.zip", timeout=5.0):
            pytest.fail("unvalidated proxy connection")
    assert seen == [("GET", "https://example.com/archive.zip", None)]

    # SSRF private/metadata target must still fail before any proxy is used.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
    )
    with pytest.raises(PublicAddressError, match="元数据"):
        with public_http.open_public_stream("https://example.com/meta"):
            pass


def test_ipv6_fake_ip_classification_and_problem_message(monkeypatch):
    from codepulse.public_http import classify_browser_host

    problem = address_problem("2001:2::6c")
    assert "2001:2::6c" in problem and "fake-ip" in problem
    assert not is_public_address("2001:2::6c")
    assert classify_browser_host("2001:2::6c") == "metadata"

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.132", 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 17, "", ("2001:2::6c", 0, 0, 0)),
        ],
    )
    assert classify_browser_host("example.com") == "metadata"


def test_public_target_async_allow_fake_ip_permits_domain_only(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.136", 443)),
        ],
    )
    host, addr = asyncio.run(
        public_target_async("https://mcp.tavily.com/mcp", allow_custom_ports=True, allow_fake_ip=True)
    )
    assert (host, addr) == ("mcp.tavily.com", "198.18.0.136")

    # Literal fake-ip URL must remain rejected even when allow_fake_ip=True.
    with pytest.raises(PublicAddressError, match="fake-ip"):
        asyncio.run(public_target_async("https://198.18.0.136/mcp", allow_custom_ports=True, allow_fake_ip=True))

    # Non-fake-ip private/metadata answers must remain rejected even when allow_fake_ip=True.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
        ],
    )
    with pytest.raises(PublicAddressError, match="元数据"):
        asyncio.run(public_target_async("https://mcp.tavily.com/mcp", allow_custom_ports=True, allow_fake_ip=True))


def test_classify_browser_host_allow_fake_ip_domain_only(monkeypatch):
    from codepulse.public_http import classify_browser_host

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.97", 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 17, "", ("2001:2::6c", 0, 0, 0)),
        ],
    )
    # Default contract remains strict.
    assert classify_browser_host("cdn.jsdelivr.net") == "metadata"
    # Embedded browser opts in to domain-resolved proxy fake-ip.
    assert classify_browser_host("cdn.jsdelivr.net", allow_fake_ip_domain=True) == "public"

    # Literal fake-ip URLs (including IPv4-mapped IPv6) remain blocked.
    assert classify_browser_host("198.18.0.97", allow_fake_ip_domain=True) == "metadata"
    assert classify_browser_host("2001:2::6c", allow_fake_ip_domain=True) == "metadata"
    assert classify_browser_host("::ffff:198.18.0.97", allow_fake_ip_domain=True) == "metadata"

    # Mixed fake-ip + metadata or private IPs remain strictly classified.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.97", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0)),
        ],
    )
    assert classify_browser_host("rebind.example", allow_fake_ip_domain=True) == "metadata"

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.97", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
        ],
    )
    assert classify_browser_host("local-rebind.example", allow_fake_ip_domain=True) == "local"
