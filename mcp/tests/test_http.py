from __future__ import annotations

import httpx
import pytest

from raven_ledger_mcp.http import bearer_gate


async def inner(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"Authorization": "Bearer wrong"}, 401),
        ({"Authorization": "synthetic-token"}, 401),
        ({"Authorization": "Bearer synthetic-token"}, 200),
    ],
)
async def test_bearer_gate(headers, status) -> None:
    app = bearer_gate(inner, "synthetic-token")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://raven-mcp"
    ) as client:
        response = await client.post("/mcp", headers=headers)
    assert response.status_code == status
