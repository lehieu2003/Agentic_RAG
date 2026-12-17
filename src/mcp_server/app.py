"""Streamable-HTTP ASGI app for the MCP server: optional bearer token, DNS-rebinding protection on."""

import secrets

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# Clients reach the server through the published loopback port; any other Host is a rebinding attempt.
_SECURITY = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*"],
    allowed_origins=["http://localhost", "http://localhost:*", "http://127.0.0.1", "http://127.0.0.1:*"],
)


class BearerTokenMiddleware:
    """Reject HTTP requests whose ``Authorization: Bearer`` token does not match ``token``."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            provided = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not secrets.compare_digest(provided, self.expected):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(server: MCPServer, auth_token: str) -> Starlette:
    """The MCP endpoint at ``/mcp``; when ``auth_token`` is set, every request must carry it."""
    app = server.streamable_http_app(streamable_http_path="/mcp", transport_security=_SECURITY)
    if auth_token:
        app.add_middleware(BearerTokenMiddleware, token=auth_token)
    return app
