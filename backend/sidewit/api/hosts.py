"""Host allowlists for the REST API and web UI, and for the MCP endpoint.

Loopback port bindings alone do not keep a browser out: a page can rebind its own hostname to
127.0.0.1 (DNS rebinding) and then call the API same-origin, with the default empty API key or
a web sign-in. Such requests carry the attacker's hostname in Host, so only Hosts the operator
lists are served. /mcp has its own lists (SIDEWIT_MCP_ALLOWED_HOSTS and _ORIGINS), checked at
its endpoint by the same code, and /api/v1/health stays open for container and orchestrator
probes.
"""

from collections.abc import Iterable

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from sidewit.config import get_settings
from sidewit.observability import annotate

EXEMPT_PATHS = frozenset({"/api/v1/health", "/mcp", "/mcp/"})


def host_allowed(host: str | None, allowed: Iterable[str]) -> bool:
    """Exact (case-insensitive) match, `name:*` for `name` with any numeric port, `*` for all.
    Origins (`https://name`) are matched the same way."""
    if not host:
        return False
    host = host.lower()
    for entry in allowed:
        if entry == "*" or entry == host:
            return True
        if entry.endswith(":*"):
            name, _, port = host.rpartition(":")
            if name == entry[:-2] and port.isascii() and port.isdigit():
                return True
    return False


class TrustedHosts:
    """Serves only requests for a listed Host. With mcp, the lists are the MCP endpoint's and
    a supplied Origin must be listed too."""

    def __init__(self, app: ASGIApp, *, mcp: bool = False) -> None:
        self.app = app
        self.mcp = mcp

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"} or (
            not self.mcp and scope["type"] == "http" and scope["path"] in EXEMPT_PATHS
        ):
            await self.app(scope, receive, send)
            return
        settings = get_settings()
        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        allowed = settings.mcp_allowed_hosts if self.mcp else settings.allowed_hosts
        # Two Host headers are ambiguous: a proxy may have checked the other one.
        if len(hosts) != 1 or not host_allowed(hosts[0], allowed):
            await _refuse(scope, receive, send, 421, "host_not_allowed", "Host", mcp=self.mcp)
        elif self.mcp and not all(
            host_allowed(origin, settings.mcp_allowed_origins)
            for origin in headers.getlist("origin")
        ):
            await _refuse(scope, receive, send, 403, "origin_not_allowed", "Origin", mcp=self.mcp)
        else:
            await self.app(scope, receive, send)


async def _refuse(
    scope: Scope, receive: Receive, send: Send, status: int, code: str, header: str, *, mcp: bool
) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return
    annotate(error_code=code)
    setting = f"SIDEWIT_{'MCP_' if mcp else ''}ALLOWED_{header.upper()}S"
    response = JSONResponse(
        {
            "error": code,
            "message": f"This {header} is not allowed. Add it to {setting}.",
            "details": {},
        },
        status_code=status,
    )
    await response(scope, receive, send)
