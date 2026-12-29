"""Streamable HTTP for a host on a private network (Open WebUI in the cluster).

Every request must carry `Authorization: Bearer $RAVEN_MCP_TOKEN`. The token
is separate from the Raven API key, which never leaves this process.
"""

from __future__ import annotations

import hmac
import json
import os

MIN_TOKEN_LENGTH = 32


def bearer_gate(app, token: str):
    """Wrap an ASGI app so HTTP requests without the token get 401."""

    expected = f"Bearer {token}".encode()

    async def gated(scope, receive, send):
        if scope["type"] == "http":
            presented = dict(scope.get("headers") or ()).get(b"authorization", b"")
            if not hmac.compare_digest(presented, expected):
                body = json.dumps({"error": "unauthorized"}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b"Bearer"),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await app(scope, receive, send)

    return gated


def main() -> None:
    """Serve /mcp over Streamable HTTP, gated by RAVEN_MCP_TOKEN."""

    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    from .server import build_server

    token = os.environ.get("RAVEN_MCP_TOKEN", "")
    if len(token) < MIN_TOKEN_LENGTH:
        raise SystemExit(f"RAVEN_MCP_TOKEN must be at least {MIN_TOKEN_LENGTH} characters")
    app = build_server().streamable_http_app(
        stateless_http=True,
        # Host-header checks guard browsers against DNS rebinding; the bearer
        # token already does that here, and the in-cluster host name varies.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    uvicorn.run(
        bearer_gate(app, token),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        log_level="warning",
    )
