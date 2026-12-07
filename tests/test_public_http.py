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
    PublicAddressError, _checked, address_problem, is_public_address, public_target_async,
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
        asyncio.run(public_target_async("https://www.deepseek.com/"))
    message = str(exc.value)
    assert "198.18.0.187" in message and "fake-ip" in message


def test_the_short_row_reason_keeps_the_whole_sentence(tmp_path, monkeypatch):
    """折叠行只取第一行前 60 字；这句话必须整句留存，否则"怎么办"被吃掉。"""
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.187", 443))])
    result = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://www.deepseek.com/"}))
    assert result.is_error and result.code == "web_fetch_error"
    assert "198.18.0.187" in result.content
    row_reason = failure_reason(result.content)
    assert "198.18.0.187" in row_reason and "关掉代理" in row_reason and not row_reason.endswith("…")
    # 只读尝试的失败折成计数，不逐条占行；但展开后这句原因必须能指向修法。
    assert failure_presentation("web_fetch", result.code) == "aggregate"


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
    assert classify_browser_host("example.com") == "public"
