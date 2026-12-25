"""Разбор адресов целей: http-URL и tcp host:port."""

from __future__ import annotations

import pytest

from app.core.targets import format_host_port, normalize_target, parse_host_port


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1.2.3.4:22", ("1.2.3.4", 22)),
        (" 203.0.113.10:443 ", ("203.0.113.10", 443)),
        ("tcp://1.2.3.4:22", ("1.2.3.4", 22)),
        ("TCP://vps.example.com:2222/", ("vps.example.com", 2222)),
        ("localhost:5432", ("localhost", 5432)),
        ("[2001:db8::1]:22", ("2001:db8::1", 22)),
        ("[::1]:65535", ("::1", 65535)),
        ("my-host.example.:1", ("my-host.example.", 1)),
    ],
)
def test_parse_host_port_valid(raw: str, expected: tuple[str, int]) -> None:
    assert parse_host_port(raw) == expected


@pytest.mark.parametrize(
    ("raw", "message_part"),
    [
        ("", "host:port"),
        ("1.2.3.4", "порт"),
        ("1.2.3.4:", "Порт"),
        ("1.2.3.4:0", "Порт"),
        ("1.2.3.4:65536", "Порт"),
        ("1.2.3.4:ssh", "Порт"),
        ("999.1.1.1:22", "IPv4"),
        ("1.2.3:22", "IPv4"),
        (":22", "хост"),
        ("bad_host!:22", "имя хоста"),
        ("-bad.example:22", "имя хоста"),
        ("2001:db8::1:22", "порт"),
        ("[2001:db8::1]22", "IPv6"),
        ("[not-ipv6]:22", "IPv6"),
        ("http://1.2.3.4:22", "порт"),
    ],
)
def test_parse_host_port_invalid(raw: str, message_part: str) -> None:
    with pytest.raises(ValueError, match=message_part):
        parse_host_port(raw)


def test_format_host_port_brackets_ipv6() -> None:
    assert format_host_port("1.2.3.4", 22) == "1.2.3.4:22"
    assert format_host_port("2001:db8::1", 22) == "[2001:db8::1]:22"


def test_normalize_target_tcp_strips_scheme() -> None:
    assert normalize_target("tcp", "tcp://1.2.3.4:22/") == "1.2.3.4:22"


def test_normalize_target_http() -> None:
    assert normalize_target("http", "https://example.com") == "https://example.com/"


def test_normalize_target_http_bare_ip_gives_hint() -> None:
    with pytest.raises(ValueError, match="TCP"):
        normalize_target("http", "1.2.3.4")


def test_normalize_target_unknown_type() -> None:
    with pytest.raises(ValueError, match="Неизвестный"):
        normalize_target("icmp", "1.2.3.4")
