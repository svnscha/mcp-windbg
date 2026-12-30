"""Bearer-token authentication on the streamable-http transport.

Drives the ASGI app serve_http runs (_http_app over _http_session_manager) with
raw ASGI requests, so no HTTP client library or open port is needed.
"""

from __future__ import annotations

import json
import re

import anyio
import pytest

from mcp.server.transport_security import TransportSecuritySettings

from mcp_windbg import server as server_module
from mcp_windbg.http_auth import (
    BearerTokenMiddleware,
    HostOriginMiddleware,
    check_http_exposure,
    is_loopback_host,
    resolve_auth_token,
)

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _post(app, host="127.0.0.1:8000", authorization=None, origin=None, path="/mcp/"):
    headers = [
        (b"host", host.encode()),
        (b"content-type", b"application/json"),
        (b"accept", b"application/json, text/event-stream"),
    ]
    if authorization:
        headers.append((b"authorization", authorization.encode()))
    if origin:
        headers.append((b"origin", origin.encode()))
    body = json.dumps(INITIALIZE).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await anyio.sleep_forever()

    status = {}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]
            status["headers"] = {k.decode().lower(): v.decode() for k, v in message["headers"]}

    with anyio.fail_after(10):
        await app(scope, receive, send)
    return status


async def _with_app(auth_token=None, **request):
    manager = server_module._http_session_manager(
        server_module._create_server(transport="streamable-http"),
        server_module._build_security_settings("127.0.0.1", 8000),
    )
    app = server_module._http_app(manager, auth_token)
    async with app.router.lifespan_context(app):
        return await _post(app, **request)


async def _status(auth_token=None, **request):
    return (await _with_app(auth_token, **request))["code"]


@pytest.mark.anyio
async def test_without_a_token_a_loopback_request_is_served(monkeypatch):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status() == 200


@pytest.mark.anyio
async def test_token_required_when_configured(monkeypatch):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status(auth_token="s3cret") == 401
    assert await _status(auth_token="s3cret", authorization="Bearer wrong") == 401
    assert await _status(auth_token="s3cret", authorization="s3cret") == 401
    assert await _status(auth_token="s3cret", authorization="Bearer s3cret") == 200


@pytest.mark.anyio
async def test_a_refused_request_is_told_the_scheme():
    refused = await _with_app(auth_token="s3cret")
    assert refused["headers"]["www-authenticate"] == 'Bearer realm="mcp-windbg"'


@pytest.mark.anyio
@pytest.mark.parametrize("authorization", ["bearer s3cret", "BEARER s3cret", "Bearer  s3cret "])
async def test_bearer_scheme_is_case_insensitive(monkeypatch, authorization):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status(auth_token="s3cret", authorization=authorization) == 200


@pytest.mark.anyio
@pytest.mark.parametrize("authorization", ["Basic s3cret", "Bearer", "Bearers3cret", "Bearer s3cret extra"])
async def test_other_authorization_forms_are_refused(authorization):
    assert await _status(auth_token="s3cret", authorization=authorization) == 401


# Host and Origin are checked ahead of the token, on every request: a valid
# token never exempts a request from either, and a missing or wrong one does
# not get a disallowed Host answered 401 instead of 421.
@pytest.mark.anyio
@pytest.mark.parametrize("authorization", [None, "Bearer wrong", "Bearer s3cret"])
async def test_a_forbidden_host_is_refused_whatever_the_token(monkeypatch, authorization):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status(
        auth_token="s3cret", authorization=authorization, host="attacker.example:8000"
    ) == 421


@pytest.mark.anyio
@pytest.mark.parametrize("authorization", [None, "Bearer wrong", "Bearer s3cret"])
async def test_a_forbidden_origin_is_refused_whatever_the_token(monkeypatch, authorization):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status(
        auth_token="s3cret", authorization=authorization, origin="http://attacker.example"
    ) == 403


@pytest.mark.anyio
@pytest.mark.parametrize("authorization, expected", [
    (None, 401), ("Bearer wrong", 401), ("Bearer s3cret", 200),
])
async def test_an_allowed_host_and_origin_then_go_to_the_token_check(monkeypatch, authorization, expected):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status(
        auth_token="s3cret", authorization=authorization, origin="http://127.0.0.1:8000"
    ) == expected


@pytest.mark.anyio
async def test_without_a_token_host_and_origin_are_still_checked(monkeypatch):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status(host="attacker.example:8000") == 421
    assert await _status(origin="http://attacker.example") == 403


# /mcp is the endpoint serve_http prints and the docs name. The router answers it
# with a 307 to /mcp/, so the checks must run before the router does: a
# forbidden Host or a missing token is refused, never redirected.
@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
@pytest.mark.parametrize("request_kwargs, expected", [
    ({"host": "attacker.example:8000", "authorization": "Bearer s3cret"}, 421),
    ({"origin": "http://attacker.example", "authorization": "Bearer s3cret"}, 403),
    ({}, 401),
    ({"authorization": "Bearer wrong"}, 401),
])
async def test_checks_run_before_the_trailing_slash_redirect(monkeypatch, path, request_kwargs, expected):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status(auth_token="s3cret", path=path, **request_kwargs) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
async def test_without_a_token_a_forbidden_host_is_refused_at_either_path(monkeypatch, path):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status(host="attacker.example:8000", path=path) == 421


@pytest.mark.anyio
async def test_an_authorized_request_to_mcp_is_redirected_to_the_mount(monkeypatch):
    monkeypatch.setattr(server_module, "_sessions", {})
    served = await _with_app(auth_token="s3cret", authorization="Bearer s3cret", path="/mcp")
    assert served["code"] == 307
    assert served["headers"]["location"].endswith("/mcp/")


@pytest.mark.anyio
async def test_any_other_path_needs_the_token_too(monkeypatch):
    monkeypatch.setattr(server_module, "_sessions", {})
    assert await _status(auth_token="s3cret", path="/elsewhere") == 401
    assert await _status(auth_token="s3cret", authorization="Bearer s3cret", path="/elsewhere") == 404


def test_the_host_check_cannot_be_switched_off():
    with pytest.raises(ValueError):
        HostOriginMiddleware(
            lambda *a: None, TransportSecuritySettings(enable_dns_rebinding_protection=False)
        )


@pytest.mark.anyio
async def test_a_token_keeps_the_sse_response(monkeypatch):
    """Long tool calls rely on SSE responses (#165); the wrapped app must not change that."""
    monkeypatch.setattr(server_module, "_sessions", {})
    served = await _with_app(auth_token="s3cret", authorization="Bearer s3cret")
    assert served["code"] == 200
    assert served["headers"]["content-type"].startswith("text/event-stream")


@pytest.mark.parametrize("host, loopback", [
    ("127.0.0.1", True), ("127.0.0.2", True), ("localhost", True), ("::1", True),
    ("[::1]", True), ("0.0.0.0", False), ("::", False), ("", False), ("10.0.0.5", False),
    ("debugbox", False),
])
def test_is_loopback_host(host, loopback):
    assert is_loopback_host(host) is loopback


def test_exposed_bind_without_token_is_refused():
    with pytest.raises(SystemExit, match="MCP_WINDBG_AUTH_TOKEN"):
        check_http_exposure("0.0.0.0", None, False)


@pytest.mark.parametrize("host, token, allow", [
    ("127.0.0.1", None, False),
    ("0.0.0.0", "s3cret", False),
    ("0.0.0.0", None, True),
])
def test_exposure_check_passes(host, token, allow):
    check_http_exposure(host, token, allow)


def test_empty_token_is_rejected():
    with pytest.raises(ValueError):
        BearerTokenMiddleware(lambda *a: None, "")


@pytest.mark.anyio
async def test_token_check_passes_non_http_scopes_through():
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["type"])

    await BearerTokenMiddleware(inner, "s3cret")({"type": "lifespan"}, None, None)
    assert seen == ["lifespan"]


@pytest.mark.parametrize("cli, env, expected", [
    ("abc ", None, "abc"),          # cmd: set TOKEN=abc && ... keeps the space
    (None, " abc\r\n", "abc"),
    (None, "   ", None),            # whitespace only is no token, so exposure is checked
    (None, None, None),
    ("cli", "env", "cli"),          # the flag wins over the environment
])
def test_auth_token_is_resolved_without_stray_whitespace(cli, env, expected):
    environ = {} if env is None else {"MCP_WINDBG_AUTH_TOKEN": env}
    assert resolve_auth_token(cli, environ) == expected


@pytest.mark.parametrize("kind", ["cdb", "kd"])
def test_session_ids_are_a_full_uuid4(kind):
    assert re.fullmatch(rf"{kind}-[0-9a-f]{{32}}", server_module._new_session_id(kind))
