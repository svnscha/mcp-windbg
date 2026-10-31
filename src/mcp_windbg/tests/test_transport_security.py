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
def test_wildcard_bind_keeps_protection_on_and_allow_lists_loopback(bind, caplog):
    """A wildcard bind includes loopback, so a browser here can still be rebound onto
    the port. Protection stays on with the loopback names allow-listed."""
    with caplog.at_level(logging.WARNING, logger="mcp_windbg.server"):
        s = _build_security_settings(bind, 8000)
    assert s.enable_dns_rebinding_protection is True
    assert "127.0.0.1:8000" in s.allowed_hosts
    assert "localhost:8000" in s.allowed_hosts
    assert "[::1]:8000" in s.allowed_hosts
    assert "http://localhost:8000" in s.allowed_origins
    assert "DNS rebinding protection is ON" in caplog.text
    assert "--allowed-host" in caplog.text
    assert (bind or "0.0.0.0") in caplog.text


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", ""])
def test_wildcard_bind_still_rejects_a_rebound_name(bind):
    s = _build_security_settings(bind, 8000)
    assert "attacker.example:8000" not in s.allowed_hosts


@pytest.mark.parametrize("bind", ["0.0.0.0", "::"])
def test_wildcard_bind_treats_allowed_host_as_an_addition(bind, caplog):
    """--allowed-host adds to the loopback list, it does not replace it."""
    with caplog.at_level(logging.WARNING, logger="mcp_windbg.server"):
        s = _build_security_settings(bind, 8000, allowed_hosts=["debughost.corp.example:8000"])
    assert s.enable_dns_rebinding_protection is True
    assert "debughost.corp.example:8000" in s.allowed_hosts
    assert "127.0.0.1:8000" in s.allowed_hosts
    assert "localhost:8000" in s.allowed_hosts
    # the warning is for the operator who declared nothing; it is noise once they have
    assert caplog.text == ""


def test_mapped_local_port_needs_an_explicit_allowed_host():
    """An SSH tunnel or container port mapping presents a different local port, and the
    allow-list matches whole authorities, so the mapped authority has to be declared."""
    s = _build_security_settings("127.0.0.1", 8000)
    assert "localhost:9000" not in s.allowed_hosts

    s = _build_security_settings("127.0.0.1", 8000, allowed_hosts=["localhost:9000"])
    assert "localhost:9000" in s.allowed_hosts
    assert "localhost:8000" in s.allowed_hosts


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
