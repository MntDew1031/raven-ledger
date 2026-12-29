from __future__ import annotations

import pytest

from raven_ledger_mcp.config import ConfigurationError, RavenConfig


def test_https_origin_is_normalized_and_key_is_hidden() -> None:
    config = RavenConfig(base_url=" HTTPS://Ledger.Example.test/ ", api_key="rvn_test_secret")

    assert config.base_url == "https://ledger.example.test"
    assert config.endpoint("/accounts") == "https://ledger.example.test/api/v1/accounts"
    assert "rvn_test_secret" not in repr(config)


@pytest.mark.parametrize(
    "url",
    ["http://localhost:8000", "http://127.0.0.1:8000", "http://[::1]:8000"],
)
def test_loopback_http_is_allowed_for_local_development(url: str) -> None:
    assert RavenConfig(base_url=url, api_key="synthetic").base_url == url


@pytest.mark.parametrize(
    "url",
    [
        "http://ledger.example.test",
        "https://user:pass@ledger.example.test",
        "https://ledger.example.test/api/v1",
        "https://ledger.example.test?next=elsewhere",
        "https://ledger.example.test/#fragment",
        "file:///tmp/raven",
        "https://ledger.example.test:99999",
    ],
)
def test_unsafe_or_ambiguous_origins_are_rejected(url: str) -> None:
    with pytest.raises(ConfigurationError):
        RavenConfig(base_url=url, api_key="synthetic")


def test_environment_errors_never_echo_values(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "synthetic-key-that-must-never-appear"
    monkeypatch.setenv("RAVEN_BASE_URL", "https://ledger.example.test/path")
    monkeypatch.setenv("RAVEN_API_KEY", secret)

    with pytest.raises(ConfigurationError) as raised:
        RavenConfig.from_env()

    assert secret not in str(raised.value)


def test_writes_are_disabled_by_default_and_require_exact_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAVEN_BASE_URL", "https://ledger.example.test")
    monkeypatch.setenv("RAVEN_API_KEY", "synthetic")
    monkeypatch.delenv("RAVEN_ALLOW_WRITES", raising=False)
    assert RavenConfig.from_env().allow_writes is False

    monkeypatch.setenv("RAVEN_ALLOW_WRITES", "true")
    assert RavenConfig.from_env().allow_writes is True

    monkeypatch.setenv("RAVEN_ALLOW_WRITES", "yes")
    with pytest.raises(ConfigurationError, match="true or false"):
        RavenConfig.from_env()


def test_route_constructor_rejects_non_package_paths() -> None:
    config = RavenConfig(base_url="https://ledger.example.test", api_key="synthetic")

    for route in ("accounts", "/../auth", "/accounts?redirect=1", "/accounts#x"):
        with pytest.raises(ValueError):
            config.endpoint(route)
