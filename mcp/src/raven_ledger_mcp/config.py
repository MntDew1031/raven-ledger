"""Configuration validation for the local Raven Ledger MCP process."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from urllib.parse import SplitResult, urlsplit, urlunsplit


class ConfigurationError(ValueError):
    """A safe, user-actionable configuration error."""


def _is_loopback(hostname: str) -> bool:
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _validated_origin(raw_url: str) -> str:
    if not raw_url or len(raw_url) > 2048 or any(ord(char) < 32 for char in raw_url):
        raise ConfigurationError("RAVEN_BASE_URL must be a valid Raven Ledger origin.")
    try:
        parsed = urlsplit(raw_url)
        # Accessing port performs urllib's range and numeric validation.
        parsed.port
    except ValueError:
        raise ConfigurationError("RAVEN_BASE_URL must be a valid Raven Ledger origin.") from None

    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise ConfigurationError("RAVEN_BASE_URL must be a valid Raven Ledger origin.")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigurationError("RAVEN_BASE_URL must not contain credentials.")
    if parsed.query or parsed.fragment:
        raise ConfigurationError("RAVEN_BASE_URL must not contain a query or fragment.")
    if parsed.path not in {"", "/"}:
        raise ConfigurationError("RAVEN_BASE_URL must be an origin without an API path.")
    if parsed.scheme == "http" and not _is_loopback(parsed.hostname):
        raise ConfigurationError(
            "RAVEN_BASE_URL must use HTTPS unless Raven runs on this computer."
        )

    # Lowercase the scheme and hostname through parsed fields while preserving
    # an explicit port. IPv6 literals need brackets when reconstructed.
    host = parsed.hostname.lower()
    rendered_host = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        rendered_host = f"{rendered_host}:{parsed.port}"
    normalized = SplitResult(parsed.scheme.lower(), rendered_host, "", "", "")
    return urlunsplit(normalized)


@dataclass(frozen=True, slots=True)
class RavenConfig:
    """Validated configuration; the API key is intentionally hidden from repr."""

    base_url: str
    api_key: str = field(repr=False)
    allow_writes: bool = False
    api_prefix: str = "/api/v1"
    max_response_bytes: int = 1_000_000
    timeout_seconds: float = 20.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", _validated_origin(self.base_url.strip()))
        key = self.api_key.strip()
        if not key or len(key) > 4096 or any(char.isspace() for char in key):
            raise ConfigurationError("RAVEN_API_KEY must contain a valid dedicated API key.")
        object.__setattr__(self, "api_key", key)
        if self.max_response_bytes < 1024 or self.max_response_bytes > 10_000_000:
            raise ConfigurationError("The MCP response-size limit is outside the safe range.")
        if self.timeout_seconds <= 0 or self.timeout_seconds > 120:
            raise ConfigurationError("The MCP request timeout is outside the safe range.")

    @classmethod
    def from_env(cls) -> "RavenConfig":
        """Load the two operator-supplied values without exposing either value."""

        base_url = os.environ.get("RAVEN_BASE_URL", "")
        api_key = os.environ.get("RAVEN_API_KEY", "")
        allow_writes_value = os.environ.get("RAVEN_ALLOW_WRITES", "false").strip().lower()
        if not base_url:
            raise ConfigurationError("RAVEN_BASE_URL is required.")
        if not api_key:
            raise ConfigurationError("RAVEN_API_KEY is required.")
        if allow_writes_value not in {"true", "false"}:
            raise ConfigurationError("RAVEN_ALLOW_WRITES must be true or false.")
        return cls(
            base_url=base_url,
            api_key=api_key,
            allow_writes=allow_writes_value == "true",
        )

    def endpoint(self, route: str) -> str:
        """Construct one API URL from a trusted, package-owned route."""

        if not route.startswith("/") or ".." in route or "?" in route or "#" in route:
            raise ValueError("Raven API routes must be absolute path segments.")
        return f"{self.base_url}{self.api_prefix}{route}"
