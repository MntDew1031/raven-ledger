"""Password guesses are bounded per user, even across sessions and IPs."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from app import security
from app.api import profile
from app.database import get_db


@pytest.fixture
def password_app(monkeypatch):
    user = SimpleNamespace(
        id=uuid.uuid4(), password_hash="original-hash", mfa_enabled_at=None,
        email="synthetic@example.com",
    )
    auth = SimpleNamespace(
        user=user, household_id=uuid.uuid4(), session_id="first", via_api_key=False,
    )
    db = SimpleNamespace(commit=AsyncMock())
    counters = {}

    async def increment(key):
        counters[key] = counters.get(key, 0) + 1
        return counters[key]

    redis = SimpleNamespace(
        incr=AsyncMock(side_effect=increment), expire=AsyncMock(),
        ttl=AsyncMock(return_value=3590),
    )
    monkeypatch.setattr(security, "redis", redis)
    verify = Mock(return_value=False)
    monkeypatch.setattr(profile, "verify_password", verify)
    monkeypatch.setattr(profile, "hash_password", Mock(return_value="new-hash"))
    monkeypatch.setattr(profile, "record_security_event", AsyncMock())
    monkeypatch.setattr(profile, "revoke_other_sessions", AsyncMock())
    monkeypatch.setattr(profile, "revoke_user_devices", AsyncMock(return_value=0))
    app = FastAPI()
    app.include_router(profile.router)
    app.dependency_overrides[security.current_auth] = lambda: auth
    app.dependency_overrides[get_db] = lambda: db
    return SimpleNamespace(app=app, auth=auth, db=db, verify=verify, redis=redis)


async def change(state, *, current="wrong-password", new="new-long-password", ip="192.0.2.1"):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=state.app, client=(ip, 1234)),
        base_url="http://test",
    ) as client:
        return await client.post("/profile/password", json={
            "current_password": current, "new_password": new,
        }, headers={"x-forwarded-for": ip})


@pytest.mark.asyncio
async def test_limit_stops_guesses_before_verification_across_sessions_and_ips(password_app):
    state = password_app
    for index in range(5):
        state.auth.session_id = f"session-{index}"
        state.auth.household_id = uuid.uuid4()
        assert (await change(state, ip=f"192.0.2.{index + 1}")).status_code == 400
    blocked = await change(state, current="another-guess", ip="192.0.2.99")
    assert blocked.status_code == 429
    assert blocked.headers["retry-after"] == "3590"
    assert state.verify.call_count == 5
    assert state.db.commit.await_count == 5
    profile.revoke_other_sessions.assert_not_awaited()
    keys = {call.args[0] for call in state.redis.incr.await_args_list}
    assert len(keys) == 1
    state.redis.expire.assert_awaited_once()


@pytest.mark.asyncio
async def test_success_keeps_password_update_audit_and_other_session_revocation(password_app):
    state = password_app
    state.verify.side_effect = [True, False]
    response = await change(state, current="correct-password")
    assert response.status_code == 204
    assert state.auth.user.password_hash == "new-hash"
    state.db.commit.assert_awaited_once()
    profile.record_security_event.assert_awaited_once()
    profile.revoke_other_sessions.assert_awaited_once_with(state.auth.user.id, "first")
    profile.revoke_user_devices.assert_awaited_once_with(state.db, state.auth.user.id)


@pytest.mark.asyncio
async def test_reused_password_is_still_rejected_and_does_not_revoke_sessions(password_app):
    state = password_app
    state.verify.return_value = True
    response = await change(state, current="same-long-password", new="same-long-password")
    assert response.status_code == 400
    assert state.auth.user.password_hash == "original-hash"
    profile.revoke_other_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_another_user_has_an_independent_attempt_budget(password_app):
    state = password_app
    for _ in range(6):
        await change(state)
    state.auth.user = SimpleNamespace(id=uuid.uuid4(), password_hash="other-hash")
    assert (await change(state)).status_code == 400
    assert state.verify.call_count == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,limit,enabled", [
    ("POST", "/profile/mfa/setup", 5, False),
    ("POST", "/profile/mfa/enable", 10, False),
    ("DELETE", "/profile/mfa", 10, True),
    ("POST", "/profile/mfa/recovery-codes", 10, True),
])
async def test_mfa_password_checks_cannot_bypass_limits_by_rotating_ips(
    password_app, method, path, limit, enabled,
):
    state = password_app
    state.auth.user.mfa_enabled_at = "synthetic-enabled" if enabled else None
    for index in range(limit + 1):
        state.auth.session_id = f"rotating-{index}"
        state.auth.household_id = uuid.uuid4()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=state.app, client=(f"192.0.2.{index + 1}", 1234)),
            base_url="http://test",
        ) as client:
            result = await client.request(method, path, json={
                "current_password": "wrong-password", "code": "123456",
            })
        assert result.status_code == (403 if index < limit else 429)
    assert state.verify.call_count == limit
    assert state.db.commit.await_count == limit
    assert result.headers["retry-after"] == "3590"


@pytest.mark.asyncio
async def test_legitimate_mfa_setup_and_enable_still_work(password_app, monkeypatch):
    state = password_app
    state.verify.return_value = True
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    monkeypatch.setattr(profile, "generate_mfa_secret", lambda: secret)
    monkeypatch.setattr(profile, "store_pending_mfa_setup", AsyncMock())
    monkeypatch.setattr(profile, "pending_mfa_setup", AsyncMock(return_value=secret))
    monkeypatch.setattr(profile, "clear_pending_mfa_setup", AsyncMock())
    monkeypatch.setattr(profile, "verify_totp", lambda *_: True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=state.app), base_url="http://test",
    ) as client:
        setup = await client.post("/profile/mfa/setup", json={"current_password": "correct"})
        assert setup.status_code == 200
        assert setup.json()["secret"] == secret
        enabled = await client.post("/profile/mfa/enable", json={
            "current_password": "correct", "code": "123456",
        })
    assert enabled.status_code == 200
    assert len(enabled.json()["recovery_codes"]) == 8
    assert state.auth.user.mfa_enabled_at is not None
    profile.revoke_other_sessions.assert_awaited_once_with(state.auth.user.id, "first")
    profile.revoke_user_devices.assert_awaited_once_with(state.db, state.auth.user.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", [
    ("DELETE", "/profile/mfa"), ("POST", "/profile/mfa/recovery-codes"),
])
async def test_legitimate_mfa_disable_or_recovery_rotation_remains_intact(
    password_app, monkeypatch, method, path,
):
    state = password_app
    state.auth.user.mfa_enabled_at = "synthetic-enabled"
    state.verify.return_value = True
    monkeypatch.setattr(profile, "verify_user_mfa", lambda *_: (True, False))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=state.app), base_url="http://test",
    ) as client:
        result = await client.request(method, path, json={
            "current_password": "correct", "code": "123456",
        })
    assert result.status_code == (204 if method == "DELETE" else 200)
    state.db.commit.assert_awaited_once()
    if method == "DELETE":
        assert state.auth.user.mfa_enabled_at is None
        profile.revoke_other_sessions.assert_awaited_once()
    else:
        assert len(result.json()["recovery_codes"]) == 8
