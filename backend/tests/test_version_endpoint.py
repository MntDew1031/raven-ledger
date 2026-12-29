import httpx
import pytest

from app.main import app
from app.version import VERSION


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health", "/api/v1/version"])
async def test_running_version_is_readable_without_a_session(path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(path)
    assert response.status_code == 200
    assert response.json()["version"] == VERSION
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) <= {"status", "service", "version"}
