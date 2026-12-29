from unittest.mock import AsyncMock

import pytest
from redis.asyncio.connection import parse_url

from app import worker


@pytest.mark.parametrize("url", [
    "redis://redis:6379/0",
    "redis://:plain-password@redis:6379/0",
    "redis://:a%20password%3A%40%25%2F@redis:6379/1",
    "rediss://user%40example:literal%252F@redis:6380/2",
])
def test_arq_credentials_match_web_session_redis_client(url):
    config = worker.redis_settings_from_url(url)
    web = parse_url(url)
    assert config.username == web.get("username")
    assert config.password == web.get("password")
    assert config.database == web["db"]
    assert config.host == web["host"]
    assert config.port == web["port"]
    assert config.ssl == url.startswith("rediss:")


@pytest.mark.asyncio
async def test_job_enqueue_uses_decoded_credentials_and_closes_pool(monkeypatch):
    monkeypatch.setattr(worker.settings, "redis_url", "redis://:literal%252F@redis:6379/0")
    pool = AsyncMock()
    create = AsyncMock(return_value=pool)
    monkeypatch.setattr(worker, "create_pool", create)
    await worker.enqueue_job("synthetic_job", "synthetic-argument")
    assert create.await_args.args[0].password == "literal%2F"
    pool.enqueue_job.assert_awaited_once_with("synthetic_job", "synthetic-argument")
    pool.aclose.assert_awaited_once()
