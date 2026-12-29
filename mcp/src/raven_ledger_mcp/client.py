"""A bounded Raven API client with locally gated write support."""

from __future__ import annotations

import json
from typing import Any

import httpx

from .config import RavenConfig

READ_ONLY_POST_ROUTES = frozenset({"/forecast/budget"})

# Raven's own explanation can quote ledger text, so it is never relayed. These
# fixed hints say what the status means instead.
STATUS_HINTS = {
    404: "Nothing with that ID exists in this ledger; look the ID up again.",
    409: (
        "The change conflicts with the record's current state: it may be "
        "bank-managed, split, still in use, already decided, changed since it was read, or "
        "a duplicate name. Read it again before retrying."
    ),
    422: "Raven rejected a value, or a required related value is missing.",
}


class RavenAPIError(RuntimeError):
    """Sanitized Raven API failure safe to return through MCP."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RavenClient:
    """Makes bounded requests without ever following redirects."""

    def __init__(
        self,
        config: RavenConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._transport = transport

    async def get(
        self,
        route: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Any:
        return await self.request("GET", route, params=params)

    async def post_readonly(self, route: str, *, json_body: dict[str, Any]) -> Any:
        """Evaluate a server-declared read-only scenario without enabling writes."""

        return await self.request("POST", route, json_body=json_body, read_only=True)

    async def request(
        self,
        method: str,
        route: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        read_only: bool = False,
    ) -> Any:
        normalized_method = method.upper()
        if normalized_method not in {"GET", "POST", "PATCH", "PUT", "DELETE"}:
            raise ValueError("Unsupported Raven API method.")
        if read_only and (normalized_method != "POST" or route not in READ_ONLY_POST_ROUTES):
            raise ValueError("That request is not declared read-only.")
        if normalized_method != "GET" and not read_only and not self.config.allow_writes:
            raise RavenAPIError(
                "Raven MCP writes are disabled locally. Set RAVEN_ALLOW_WRITES=true "
                "and use a dedicated read/write Raven key to enable them."
            )
        url = self.config.endpoint(route)
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
            "User-Agent": "raven-ledger-mcp/0.5.0",
        }
        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(self.config.timeout_seconds),
                transport=self._transport,
                trust_env=False,
            ) as http:
                async with http.stream(
                    normalized_method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                ) as response:
                    if 300 <= response.status_code < 400:
                        raise RavenAPIError(
                            "Raven Ledger returned an unexpected redirect; the request was stopped.",
                            status_code=response.status_code,
                        )
                    if response.status_code >= 400:
                        hint = STATUS_HINTS.get(response.status_code)
                        raise RavenAPIError(
                            f"Raven Ledger returned HTTP {response.status_code}."
                            + (f" {hint}" if hint else ""),
                            status_code=response.status_code,
                        )
                    if response.status_code == 204:
                        return None
                    content_type = response.headers.get("content-type", "").lower()
                    if "application/json" not in content_type:
                        raise RavenAPIError("Raven Ledger returned a non-JSON response.")
                    content_length = response.headers.get("content-length")
                    if content_length:
                        try:
                            declared_size = int(content_length)
                        except ValueError:
                            declared_size = 0
                        if declared_size > self.config.max_response_bytes:
                            raise RavenAPIError(
                                "Raven Ledger returned more data than this tool allows."
                            )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > self.config.max_response_bytes:
                            raise RavenAPIError(
                                "Raven Ledger returned more data than this tool allows."
                            )
                        chunks.append(chunk)
        except RavenAPIError:
            raise
        except httpx.TimeoutException:
            raise RavenAPIError(
                "Raven Ledger did not respond before the request timed out."
            ) from None
        except httpx.HTTPError:
            raise RavenAPIError("Raven Ledger could not be reached securely.") from None

        try:
            return json.loads(b"".join(chunks))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise RavenAPIError("Raven Ledger returned invalid JSON.") from None
