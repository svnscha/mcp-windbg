"""Bearer-token authentication for the streamable-http transport.

Optional (``--auth-token`` / ``MCP_WINDBG_AUTH_TOKEN``), but required when the
server binds a non-loopback address, unless that is explicitly waived with
``--allow-unauthenticated``. Host and Origin validation (``_build_security_settings``
in ``server.py``) runs first, on every request, whether it carries a token or not.
"""

from __future__ import annotations

import hmac
import ipaddress
import os
from typing import Optional

from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

AUTH_TOKEN_ENV = "MCP_WINDBG_AUTH_TOKEN"


def is_loopback_host(host: str) -> bool:
    """True if *host* (a bind address or host name) only accepts local connections."""
    name = host.strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def resolve_auth_token(cli_value: Optional[str], environ=os.environ) -> Optional[str]:
    """The bearer token from ``--auth-token`` or the environment, without stray whitespace.

    A token never matches with surrounding whitespace, because the
    ``Authorization`` header is stripped before the comparison. cmd's
    ``set TOKEN=abc && ...`` stores ``"abc "``, and every request then failed
    with 401. A value that is only whitespace counts as no token.
    """
    raw = cli_value or environ.get(AUTH_TOKEN_ENV) or ""
    return raw.strip() or None


class HostOriginMiddleware:
    """Answer 421/403 for a disallowed Host or Origin before anything else runs.

    The transport makes the same check, but only once a request reaches it. In
    front of the token check, so a request with an attacker's Host is refused
    for its Host whether or not it carries a token, and a valid token never
    exempts a request from either check. Uses the transport's own settings and
    validator, so the two cannot disagree.
    """

    def __init__(self, app: ASGIApp, settings: TransportSecuritySettings) -> None:
        if not settings.enable_dns_rebinding_protection:
            raise ValueError("Host and Origin validation must be enabled")
        self.app = app
        self._validator = TransportSecurityMiddleware(settings)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            # is_post=False: only Host and Origin here. The transport still
            # checks a POST's Content-Type itself.
            refused = await self._validator.validate_request(Request(scope), is_post=False)
            if refused is not None:
                await refused(scope, receive, send)
                return
        await self.app(scope, receive, send)


class BearerTokenMiddleware:
    """Reject HTTP requests that do not carry ``Authorization: Bearer <token>``."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        if not token:
            raise ValueError("token must be non-empty")
        self.app = app
        self._expected = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        supplied = b""
        for name, value in scope.get("headers", []):
            if name.lower() == b"authorization":
                # The scheme is case-insensitive (RFC 9110), and the token may be
                # set off by more than one space.
                scheme, _, credentials = value.strip().partition(b" ")
                if scheme.lower() == b"bearer":
                    supplied = credentials.strip()
                break
        if not hmac.compare_digest(supplied, self._expected):
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"www-authenticate", b'Bearer realm="mcp-windbg"'),
                ],
            })
            await send({"type": "http.response.body", "body": b"Unauthorized"})
            return
        await self.app(scope, receive, send)


def check_http_exposure(host: str, auth_token: Optional[str], allow_unauthenticated: bool) -> None:
    """Refuse to serve a non-loopback address with no authentication.

    Anyone who can reach the port can run debugger commands on this machine, so
    an exposed, unauthenticated server is only started when the operator says
    so explicitly.
    """
    if is_loopback_host(host) or auth_token or allow_unauthenticated:
        return
    raise SystemExit(
        f"Refusing to bind {host} without authentication: anyone who can reach the "
        f"port could run debugger commands on this machine. Set {AUTH_TOKEN_ENV} "
        f"(or pass --auth-token), or pass --allow-unauthenticated if the network is "
        f"trusted."
    )
