"""Host allowlist for the REST API and the web UI.

Every path except the exemptions below is checked. Loopback port bindings alone do not keep
a browser out: a page can rebind its own hostname to 127.0.0.1 (DNS rebinding) and then call
the API same-origin, with the default empty API key or a web sign-in. Such requests carry the
attacker's hostname in Host, so only Hosts the operator lists are served. /mcp keeps its own
allowlist (SIDEWIT_MCP_ALLOWED_HOSTS), and /api/v1/health stays open for container and
orchestrator probes.
"""

from collections.abc import Iterable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from sidewit.config import get_settings
from sidewit.observability import annotate

EXEMPT_PATHS = frozenset({"/api/v1/health", "/mcp", "/mcp/"})


def host_allowed(host: str | None, allowed: Iterable[str]) -> bool:
    """Exact (case-insensitive) match, `name:*` for `name` with any numeric port, `*` for all."""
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
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"} or (
            scope["type"] == "http" and scope["path"] in EXEMPT_PATHS
        ):
            await self.app(scope, receive, send)
            return
        hosts = [v.decode("latin-1") for k, v in scope["headers"] if k == b"host"]
        # Two Host headers are ambiguous: a proxy may have checked the other one.
        if len(hosts) == 1 and host_allowed(hosts[0], get_settings().allowed_hosts):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        annotate(error_code="host_not_allowed")
        response = JSONResponse(
            {
                "error": "host_not_allowed",
                "message": "This Host is not allowed. Add it to SIDEWIT_ALLOWED_HOSTS.",
                "details": {},
            },
            status_code=421,
        )
        await response(scope, receive, send)
