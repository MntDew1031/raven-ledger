from __future__ import annotations

import json

import httpx
import pytest

from raven_ledger_mcp.client import RavenAPIError, RavenClient
from raven_ledger_mcp.config import RavenConfig


def client_for(handler, *, max_bytes: int = 1_000_000, allow_writes: bool = False) -> RavenClient:
    config = RavenConfig(
        base_url="https://ledger.example.test",
        api_key="synthetic-secret-key",
        allow_writes=allow_writes,
        max_response_bytes=max_bytes,
    )
    return RavenClient(config, transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_request_construction_uses_get_and_bearer_key() -> None:
    observed: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed.update(
            method=request.method,
            url=str(request.url),
            authorization=request.headers.get("authorization"),
            user_agent=request.headers.get("user-agent"),
        )
        return httpx.Response(200, json={"ok": True})

    result = await client_for(handler).get("/reports/spending", params={"start": "2026-08-01"})

    assert result == {"ok": True}
    assert observed == {
        "method": "GET",
        "url": "https://ledger.example.test/api/v1/reports/spending?start=2026-08-01",
        "authorization": "Bearer synthetic-secret-key",
        "user_agent": "raven-ledger-mcp/0.5.0",
    }


@pytest.mark.asyncio
async def test_write_requests_are_default_denied_before_transport() -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"unexpected": True})

    with pytest.raises(RavenAPIError, match="disabled locally"):
        await client_for(handler).request(
            "PATCH", "/transactions/123", json_body={"reviewed": True}
        )

    assert calls == 0


@pytest.mark.asyncio
async def test_read_only_scenario_post_does_not_require_write_enablement() -> None:
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed.update(method=request.method, body=json.loads(request.content))
        return httpx.Response(200, json={"read_only": True})

    result = await client_for(handler).post_readonly(
        "/forecast/budget",
        json_body={"months": 2},
    )

    assert result == {"read_only": True}
    assert observed == {"method": "POST", "body": {"months": 2}}


@pytest.mark.asyncio
async def test_arbitrary_post_cannot_bypass_the_local_write_gate() -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"unexpected": True})

    with pytest.raises(ValueError, match="not declared read-only"):
        await client_for(handler).post_readonly(
            "/recurring/detect",
            json_body={},
        )

    assert calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PATCH", "PUT"])
async def test_enabled_write_uses_bounded_json_request(method: str) -> None:
    observed: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed.update(method=request.method, body=json.loads(request.content))
        return httpx.Response(200, json={"updated": True})

    result = await client_for(handler, allow_writes=True).request(
        method, "/transactions/123", json_body={"reviewed": True}
    )

    assert result == {"updated": True}
    assert observed == {"method": method, "body": {"reviewed": True}}


@pytest.mark.asyncio
async def test_delete_is_gated_and_accepts_an_empty_reply() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(204)

    with pytest.raises(RavenAPIError, match="disabled locally"):
        await client_for(handler).request("DELETE", "/goals/1")
    assert calls == []
    assert await client_for(handler, allow_writes=True).request("DELETE", "/goals/1") is None
    assert calls == ["DELETE"]


@pytest.mark.asyncio
async def test_conflict_is_explained_without_the_remote_body() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": "private ledger text"})

    with pytest.raises(RavenAPIError, match="bank-managed") as raised:
        await client_for(handler, allow_writes=True).request("PATCH", "/goals/1", json_body={})
    assert "private ledger text" not in str(raised.value)


@pytest.mark.asyncio
async def test_server_side_write_forbidden_status_is_safely_preserved() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "private server explanation"})

    with pytest.raises(RavenAPIError) as raised:
        await client_for(handler, allow_writes=True).request(
            "PUT", "/budgets/2026-08-01", json_body={"month": "2026-08-01"}
        )

    assert raised.value.status_code == 403
    assert str(raised.value) == "Raven Ledger returned HTTP 403."
    assert "private server explanation" not in str(raised.value)


@pytest.mark.asyncio
async def test_redirect_is_not_followed() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/collect"})

    with pytest.raises(RavenAPIError, match="redirect"):
        await client_for(handler).get("/accounts")

    assert requests == ["https://ledger.example.test/api/v1/accounts"]


@pytest.mark.asyncio
async def test_error_body_and_key_are_never_returned() -> None:
    secret = "synthetic-secret-key"
    remote_body = f"database traceback containing {secret}"

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=remote_body)

    with pytest.raises(RavenAPIError) as raised:
        await client_for(handler).get("/accounts")

    message = str(raised.value)
    assert message == "Raven Ledger returned HTTP 500."
    assert secret not in message
    assert remote_body not in message


@pytest.mark.asyncio
async def test_transport_exception_is_sanitized() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("low-level failure synthetic-secret-key", request=request)

    with pytest.raises(RavenAPIError) as raised:
        await client_for(handler).get("/accounts")

    assert str(raised.value) == "Raven Ledger could not be reached securely."


@pytest.mark.asyncio
async def test_declared_and_streamed_response_size_are_bounded() -> None:
    oversized = json.dumps({"value": "x" * 2000}).encode()

    def declared(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=oversized,
            headers={"content-type": "application/json"},
        )

    with pytest.raises(RavenAPIError, match="more data"):
        await client_for(declared, max_bytes=1024).get("/accounts")

    def streamed(_: httpx.Request) -> httpx.Response:
        response = httpx.Response(
            200,
            content=oversized,
            headers={"content-type": "application/json"},
        )
        del response.headers["content-length"]
        return response

    with pytest.raises(RavenAPIError, match="more data"):
        await client_for(streamed, max_bytes=1024).get("/accounts")


@pytest.mark.asyncio
async def test_non_json_and_invalid_json_are_rejected_without_body() -> None:
    for response in (
        httpx.Response(200, text="<html>gateway</html>"),
        httpx.Response(200, content=b"{broken", headers={"content-type": "application/json"}),
    ):
        with pytest.raises(RavenAPIError) as raised:
            await client_for(lambda _: response).get("/accounts")
        assert "gateway" not in str(raised.value)
        assert "broken" not in str(raised.value)
