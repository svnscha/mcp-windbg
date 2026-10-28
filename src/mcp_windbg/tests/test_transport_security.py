"""DNS rebinding protection on the streamable-http transport.

The SDK leaves this protection off unless settings are passed explicitly, so these tests
pin the allow-list the server derives and the warning on a wildcard bind.
"""

from __future__ import annotations

import logging

import pytest

from mcp_windbg.server import _authority, _build_security_settings


def test_loopback_bind_is_allow_listed_without_configuration():
    s = _build_security_settings("127.0.0.1", 8000)
    assert s.enable_dns_rebinding_protection is True
    assert "127.0.0.1:8000" in s.allowed_hosts
    assert "localhost:8000" in s.allowed_hosts
    assert "[::1]:8000" in s.allowed_hosts
    assert "http://127.0.0.1:8000" in s.allowed_origins
    assert "http://localhost:8000" in s.allowed_origins


def test_rebound_hostname_is_not_allow_listed():
    """The whole point: a rebound name arrives as Host and must not match."""
    s = _build_security_settings("127.0.0.1", 8000)
    assert "attacker.example:8000" not in s.allowed_hosts
    assert "http://attacker.example" not in s.allowed_origins


def test_specific_non_loopback_bind_allow_lists_itself():
    s = _build_security_settings("10.0.0.5", 9000)
    assert "10.0.0.5:9000" in s.allowed_hosts
    assert "http://10.0.0.5:9000" in s.allowed_origins
    # loopback aliases are not added for a non-loopback bind
    assert "localhost:9000" not in s.allowed_hosts


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", ""])
def test_wildcard_bind_without_allowed_host_warns_and_leaves_protection_off(bind, caplog):
    """A wildcard bind cannot derive an allow-list, so it keeps the pre-existing
    behaviour and says so. Enabling the check with an empty list would 421 everything."""
    with caplog.at_level(logging.WARNING, logger="mcp_windbg.server"):
        s = _build_security_settings(bind, 8000)
    assert s.enable_dns_rebinding_protection is False
    assert s.allowed_hosts == []
    assert "DNS rebinding protection is OFF" in caplog.text
    assert "--allowed-host" in caplog.text
    assert (bind or "0.0.0.0") in caplog.text


@pytest.mark.parametrize("bind", ["0.0.0.0", "::"])
def test_wildcard_bind_accepts_operator_supplied_hosts(bind):
    s = _build_security_settings(bind, 8000, allowed_hosts=["debughost.corp.example:8000"])
    assert s.allowed_hosts == ["debughost.corp.example:8000"]
    assert s.enable_dns_rebinding_protection is True


def test_operator_values_are_additive_and_deduplicated():
    s = _build_security_settings(
        "127.0.0.1", 8000,
        allowed_hosts=["127.0.0.1:8000", "proxy.example:8000"],
        allowed_origins=["https://app.example.com"],
    )
    assert s.allowed_hosts.count("127.0.0.1:8000") == 1
    assert "proxy.example:8000" in s.allowed_hosts
    assert "https://app.example.com" in s.allowed_origins


def test_ipv6_literals_are_bracketed():
    assert _authority("::1", 8000) == "[::1]:8000"
    assert _authority("[::1]", 8000) == "[::1]:8000"
    assert _authority("127.0.0.1", 8000) == "127.0.0.1:8000"
