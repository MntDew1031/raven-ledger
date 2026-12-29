"""Exercise phone credentials through the real API, PostgreSQL and Redis."""

import asyncio
import io
from ipaddress import ip_address
import os
import uuid
from datetime import datetime, timedelta, timezone
from app.services.clock import today_in
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from PIL import Image
from sqlalchemy import func, select, text, update

from app import security
from app.api import devices
from app.api import transactions as transactions_api
from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models import (
    ApiKey,
    DevicePairingCode,
    DeviceRefreshToken,
    DeviceSession,
    Household,
    HouseholdMember,
    HouseholdRole,
    SecurityEvent,
    User,
)
import test_review_persistence as fixtures

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("RAVEN_TEST_DATABASE_URL") or not os.environ.get("RAVEN_TEST_REDIS"),
        reason="requires disposable PostgreSQL and Redis",
    ),
]
PREFIX = "/api/v1"
PASSWORD = "synthetic phone password"


@pytest_asyncio.fixture
async def phone():
    ledger = fixtures.TestReviewPersistence()
    await ledger.asyncSetUp()
    origin = get_settings().frontend_url
    email = f"owner-{uuid.uuid4().hex}@example.com"
    address = "2001:db8::" + uuid.uuid4().hex[:4] + ":" + uuid.uuid4().hex[:4]

    async def get_test_db():
        async with ledger.sessions() as db:
            yield db

    try:
        async with ledger.sessions() as db:
            user = await db.get(User, ledger.user_id)
            user.email = email
            user.password_hash = security.hash_password(PASSWORD)
            await db.commit()
        cookie = await security.create_session(
            ledger.user_id, ledger.household_id, "owner", "Synthetic browser"
        )
        app.dependency_overrides[get_db] = get_test_db
        transport = httpx.ASGITransport(app=app, client=(address, 10000))
        async with httpx.AsyncClient(transport=transport, base_url=origin) as client:
            yield SimpleNamespace(
                ledger=ledger,
                origin=origin,
                email=email,
                client=client,
                address=address,
                cookie={security.SESSION_COOKIE: cookie},
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
        await security.destroy_session(cookie if "cookie" in locals() else None)
        # The shared async Redis client must not retain connections to a closed pytest loop.
        await security.redis.aclose()
        await ledger._remove_database()


def bearer(value):
    return {"Authorization": f"Bearer {value}"}


async def web(phone, method, route, **kwargs):
    headers = {
        "Origin": phone.origin,
        "Cookie": f"{security.SESSION_COOKIE}={phone.cookie[security.SESSION_COOKIE]}",
    }
    return await phone.client.request(method, PREFIX + route, headers=headers, **kwargs)


async def pair(phone):
    result = await web(phone, "POST", "/profile/devices/pairing-code")
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    return result.json()["code"]


async def login(phone, code, **overrides):
    return await phone.client.post(
        PREFIX + "/auth/device-login",
        json={
            "email": phone.email,
            "password": PASSWORD,
            "device_name": "Synthetic iPhone",
            "pairing_code": code,
            **overrides,
        },
    )


async def tokens(phone):
    result = await login(phone, await pair(phone))
    assert result.status_code == 200
    assert "set-cookie" not in result.headers
    return result.json()


async def refresh(phone, token):
    return await phone.client.post(PREFIX + "/auth/device-refresh", headers=bearer(token))


async def get_profile(phone, access):
    return await phone.client.get(PREFIX + "/profile", headers=bearer(access))


async def test_pairing_is_private_replaceable_expiring_and_single_use(phone):
    first = await pair(phone)
    replacement = await pair(phone)
    assert first != replacement
    assert (await login(phone, first)).status_code == 401
    async with phone.ledger.sessions() as db:
        stored = await db.get(DevicePairingCode, phone.ledger.user_id)
        assert stored.code_hash == security_digest(stored.user_id, replacement)
        stored.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()
    assert (await login(phone, replacement)).status_code == 401

    code = await pair(phone)
    first_result, second_result = await asyncio.gather(login(phone, code), login(phone, code))
    assert sorted([first_result.status_code, second_result.status_code]) == [200, 401]
    assert (await login(phone, code)).status_code == 401
    async with phone.ledger.sessions() as db:
        assert await db.get(DevicePairingCode, phone.ledger.user_id) is None
        assert await db.scalar(select(func.count()).select_from(DeviceSession)) == 1
        assert (
            await db.scalar(
                select(func.count())
                .select_from(SecurityEvent)
                .where(
                    SecurityEvent.event_type == "auth.phone_pairing_created",
                )
            )
            == 3
        )


def security_digest(user_id, code):
    from app.services.device_sessions import pairing_hash

    return pairing_hash(user_id, code)


async def test_wrong_codes_consume_the_grant_and_wrong_passwords_are_rate_limited(phone):
    code = await pair(phone)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for _ in range(5):
        result = await login(phone, wrong)
        assert result.status_code == 401 and result.json() == {"detail": "Invalid credentials"}
    assert (await login(phone, code)).status_code == 401

    code = await pair(phone)
    for _ in range(4):
        assert (await login(phone, code, password="wrong synthetic password")).status_code == 401
    assert (await login(phone, code, password="wrong synthetic password")).status_code == 429
    assert (await login(phone, code)).status_code == 429
    await security.redis.set(
        security.rate_limit_key("phone-login-ip", ip_address(phone.address).compressed), 30, ex=900
    )
    result = await login(phone, code, email="unknown@example.com")
    assert result.status_code == 429


async def test_mfa_challenge_requires_valid_password_and_code_then_accepts_totp(phone):
    secret = security.generate_mfa_secret()
    async with phone.ledger.sessions() as db:
        user = await db.get(User, phone.ledger.user_id)
        user.mfa_enabled_at = datetime.now(timezone.utc)
        user.mfa_secret_encrypted = security.encrypt_secret(secret)
        await db.commit()
    code = await pair(phone)
    bad = f"{(int(code) + 1) % 1_000_000:06d}"
    wrong = await login(phone, bad)
    unknown = await login(phone, code, email="unknown@example.com")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"detail": "Invalid credentials"}
    assert (await login(phone, code)).status_code == 428
    assert (await login(phone, code, mfa_code="not-a-code")).status_code == 401
    assert (await login(phone, code, mfa_code=security.totp_code(secret))).status_code == 200


async def test_refresh_rotates_and_concurrent_reuse_revokes_both_credentials(phone):
    original = await tokens(phone)
    assert (await get_profile(phone, original["access_token"])).status_code == 200
    async with phone.ledger.sessions() as db:
        row = await db.scalar(select(DeviceSession))
        assert row.access_hash == security.token_hash(original["access_token"])
        assert (
            await db.get(DeviceRefreshToken, security.token_hash(original["refresh_token"]))
            is not None
        )
    responses = await asyncio.gather(*[refresh(phone, original["refresh_token"]) for _ in range(2)])
    assert sorted(result.status_code for result in responses) == [200, 401]
    rotated = next(result.json() for result in responses if result.status_code == 200)
    assert (await get_profile(phone, original["access_token"])).status_code == 401
    assert (await get_profile(phone, rotated["access_token"])).status_code == 401
    assert (await refresh(phone, rotated["refresh_token"])).status_code == 401
    async with phone.ledger.sessions() as db:
        assert (
            await db.scalar(
                select(SecurityEvent).where(
                    SecurityEvent.event_type == "auth.phone_refresh_reuse",
                )
            )
            is not None
        )


@pytest.mark.parametrize("expiry", ["access_expires_at", "last_used_at", "expires_at"])
async def test_access_idle_and_absolute_expiry(phone, expiry):
    issued = await tokens(phone)
    old = datetime.now(timezone.utc) - timedelta(days=8)
    async with phone.ledger.sessions() as db:
        await db.execute(update(DeviceSession).values({expiry: old}))
        await db.commit()
    assert (await get_profile(phone, issued["access_token"])).status_code == 401
    result = await refresh(phone, issued["refresh_token"])
    assert result.status_code == (200 if expiry == "access_expires_at" else 401)


@pytest.mark.parametrize("action", ["web-revoke", "password", "all-devices", "phone-logout"])
async def test_revocation_stops_access_and_refresh(phone, action):
    issued = await tokens(phone)
    listed = (await web(phone, "GET", "/profile/devices")).json()
    assert [row["id"] for row in listed] == [issued["device_id"]]
    assert set(listed[0]) == {"id", "name", "created_at", "last_used_at", "current"}
    assert listed[0]["current"] is False
    if action == "web-revoke":
        result = await web(phone, "DELETE", "/profile/devices/" + issued["device_id"])
    elif action == "password":
        result = await web(
            phone,
            "POST",
            "/profile/password",
            json={
                "current_password": PASSWORD,
                "new_password": "new synthetic phone password",
            },
        )
    elif action == "all-devices":
        result = await web(phone, "POST", "/profile/sessions/revoke-others")
    else:
        result = await phone.client.post(
            PREFIX + "/auth/device-logout", headers=bearer(issued["access_token"])
        )
    assert result.status_code == (200 if action == "all-devices" else 204)
    assert (await get_profile(phone, issued["access_token"])).status_code == 401
    assert (await refresh(phone, issued["refresh_token"])).status_code == 401


async def test_device_scope_and_cookie_origin_boundary(phone):
    issued = await tokens(phone)
    headers = bearer(issued["access_token"])
    for method, route in (
        ("POST", "/system/operator/confirm"),
        ("GET", "/system/backups"),
        ("GET", "/households/api-keys"),
        ("GET", "/plaid/connections"),
        ("POST", "/plaid/webhook"),
        ("POST", "/auth/invites/preview"),
        ("POST", "/households/invites"),
        ("GET", "/households/members"),
        ("POST", "/households/sandboxes"),
        ("GET", "/profile/sessions"),
        ("POST", "/profile/password"),
    ):
        response = await phone.client.request(method, PREFIX + route, headers=headers)
        assert response.status_code == 403, (method, route)

    invalid = await phone.client.post(
        PREFIX + "/auth/device-login",
        json={
            "email": phone.email,
            "password": "synthetic-secret-" * 20,
            "pairing_code": "123456",
        },
    )
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Invalid phone request"}
    payload = {"display_name": "Synthetic device profile"}
    profile = PREFIX + "/profile"
    mixed = {
        **headers,
        "Cookie": f"{security.SESSION_COOKIE}={phone.cookie[security.SESSION_COOKIE]}",
    }
    assert (await phone.client.patch(profile, headers=mixed, json=payload)).status_code == 403
    assert (
        await phone.client.patch(
            profile, headers={**mixed, "Origin": "https://example.com"}, json=payload
        )
    ).status_code == 403
    assert (await phone.client.patch(profile, headers=headers, json=payload)).status_code == 200
    assert (await get_profile(phone, issued["refresh_token"])).status_code == 403
    key, digest, prefix = security.new_api_key()
    async with phone.ledger.sessions() as db:
        db.add(
            ApiKey(
                household_id=phone.ledger.household_id,
                created_by_user_id=phone.ledger.user_id,
                token_hash=digest,
                prefix=prefix,
                name="Synthetic API key",
                can_write=True,
            )
        )
        await db.commit()
    denied = await phone.client.post(PREFIX + "/profile/devices/pairing-code", headers=bearer(key))
    assert denied.status_code == 403
    for method, route in (("POST", "/profile/avatar"), ("DELETE", "/profile/avatar"),
                          ("GET", f"/profile/avatar/{phone.ledger.user_id}")):
        assert (await phone.client.request(method, PREFIX + route, headers=bearer(key))).status_code == 403


async def test_an_app_manages_its_own_device_links(phone):
    first = await tokens(phone)
    app = bearer(first["access_token"])
    devices = PREFIX + "/profile/devices"

    # The app pairs a second device; that device still needs the password.
    code = await phone.client.post(devices + "/pairing-code", headers=app)
    assert code.status_code == 200
    assert code.headers["cache-control"] == "no-store"
    assert (await login(phone, code.json()["code"], password="wrong-password")).status_code == 401
    code = (await phone.client.post(devices + "/pairing-code", headers=app)).json()["code"]
    second = await login(phone, code, device_name="Synthetic Mac")
    assert second.status_code == 200
    second = second.json()

    listed = (await phone.client.get(devices, headers=app)).json()
    assert {row["id"]: row["current"] for row in listed} == {
        first["device_id"]: True, second["device_id"]: False,
    }

    # Revoking the other device ends its access; this app keeps working.
    assert (await phone.client.delete(devices + "/" + second["device_id"], headers=app)).status_code == 204
    assert (await get_profile(phone, second["access_token"])).status_code == 401
    assert (await refresh(phone, second["refresh_token"])).status_code == 401
    assert (await phone.client.delete(devices + "/" + second["device_id"], headers=app)).status_code == 404
    assert (await phone.client.delete(devices + "/" + str(uuid.uuid4()), headers=app)).status_code == 404
    assert [row["id"] for row in (await phone.client.get(devices, headers=app)).json()] == [first["device_id"]]

    # A refresh token is never an access credential for these routes.
    assert (await phone.client.get(devices, headers=bearer(first["refresh_token"]))).status_code == 403


async def test_phone_profile_name_and_avatar_stay_self_scoped(phone):
    issued = await tokens(phone)
    headers = bearer(issued["access_token"])
    before = (await get_profile(phone, issued["access_token"])).json()
    saved = await phone.client.patch(
        PREFIX + "/profile", headers=headers, json={"display_name": "  Phone name  "}
    )
    assert saved.status_code == 200
    assert saved.json()["display_name"] == "Phone name"
    assert saved.json()["theme"] == before["theme"]
    assert (await web(phone, "GET", "/profile")).json()["display_name"] == "Phone name"
    blank = await phone.client.patch(
        PREFIX + "/profile", headers=headers, json={"display_name": "   "}
    )
    assert blank.status_code == 422

    image = io.BytesIO()
    Image.new("RGB", (800, 600), (30, 80, 60)).save(image, format="JPEG")
    uploaded = await phone.client.post(
        PREFIX + "/profile/avatar", headers=headers,
        files={"avatar": ("avatar.jpg", image.getvalue(), "image/jpeg")},
    )
    assert uploaded.status_code == 200
    avatar_url = uploaded.json()["avatar_url"]
    photo = await phone.client.get(avatar_url, headers=headers)
    assert photo.status_code == 200
    assert photo.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(photo.content)) as actual:
        assert max(actual.size) <= 512
    assert (await phone.client.get(avatar_url)).status_code == 401
    assert (await phone.client.get(avatar_url, headers=bearer(issued["refresh_token"]))).status_code == 403
    assert (await phone.client.get(PREFIX + f"/profile/avatar/{uuid.uuid4()}", headers=headers)).status_code == 404
    async with phone.ledger.sessions() as db:
        other = User(email="other-avatar@example.com", display_name="Other household",
                     password_hash=security.hash_password(PASSWORD))
        household = Household(name="Other household")
        db.add_all([other, household])
        await db.flush()
        db.add(HouseholdMember(user_id=other.id, household_id=household.id, role=HouseholdRole.owner))
        await db.commit()
        cookie = await security.create_session(other.id, household.id, "owner")
    try:
        other_headers = {"Origin": phone.origin, "Cookie": f"{security.SESSION_COOKIE}={cookie}"}
        own = await phone.client.post(PREFIX + "/profile/avatar", headers=other_headers,
                                      files={"avatar": ("other.jpg", image.getvalue(), "image/jpeg")})
        assert own.status_code == 200
        assert (await phone.client.get(own.json()["avatar_url"], headers=headers)).status_code == 404
        assert (await phone.client.get(avatar_url, headers=other_headers)).status_code == 404
    finally:
        await security.destroy_session(cookie)
    invalid = await phone.client.post(
        PREFIX + "/profile/avatar", headers=headers,
        files={"avatar": ("bad.jpg", b"not an image", "image/jpeg")},
    )
    assert invalid.status_code == 422
    assert (await phone.client.get(avatar_url, headers=headers)).content == photo.content
    # Only the fixed self-avatar write routes are available to a phone.
    for method in ("POST", "DELETE"):
        denied = await phone.client.request(method, PREFIX + f"/profile/avatar/{uuid.uuid4()}", headers=headers)
        assert denied.status_code == 403
    removed = await phone.client.delete(PREFIX + "/profile/avatar", headers=headers)
    assert removed.status_code == 200
    assert removed.json()["avatar_url"] is None
    assert (await phone.client.get(avatar_url, headers=headers)).status_code == 404
    assert (await get_profile(phone, issued["access_token"])).json()["display_name"] == "Phone name"


async def test_phone_can_read_and_edit_recurring(phone):
    issued = await tokens(phone)
    headers = bearer(issued["access_token"])
    listed = await phone.client.get(PREFIX + "/recurring", headers=headers)
    assert listed.status_code == 200
    assert listed.json() == []
    assert (
        await phone.client.post(PREFIX + "/recurring/detect", headers=headers)
    ).status_code == 202
    # Reaches the handler (404), not the device gate (403).
    assert (
        await phone.client.patch(
            PREFIX + "/recurring/" + str(uuid.uuid4()),
            headers=headers,
            json={"display_name": "Changed"},
        )
    ).status_code == 404


async def test_phone_edits_like_the_web_but_not_import_or_accounts_removal(phone):
    issued = await tokens(phone)
    headers = bearer(issued["access_token"])
    ledger = phone.ledger
    for route in ("/forecast", "/goals", "/rules"):
        assert (await phone.client.get(PREFIX + route, headers=headers)).status_code == 200

    created = await phone.client.post(PREFIX + "/transactions", headers=headers, json={
        "account_id": str(ledger.account_id), "category_id": str(ledger.category_id),
        "merchant_name": "Synthetic farmers market", "amount": "-30.00",
        "posted_date": "2026-11-05",
    })
    assert created.status_code == 201
    transaction = created.json()["id"]

    split = await phone.client.put(
        PREFIX + f"/transactions/{transaction}/split", headers=headers, json={"lines": [
            {"category_id": str(ledger.category_id), "amount": "-20.00"},
            {"category_id": str(ledger.other_category_id), "amount": "-10.00"},
        ]},
    )
    assert split.status_code == 200 and split.json()["is_split"] is True
    unsplit = await phone.client.delete(PREFIX + f"/transactions/{transaction}/split", headers=headers)
    assert unsplit.status_code == 200 and unsplit.json()["is_split"] is False

    rule = await phone.client.post(PREFIX + "/rules", headers=headers, json={
        "name": "Always categorize Synthetic farmers market", "match_type": "contains",
        "merchant_pattern": "Synthetic farmers market", "category_id": str(ledger.category_id),
    })
    assert rule.status_code == 201
    rule_id = rule.json()["id"]
    paused = await phone.client.patch(PREFIX + f"/rules/{rule_id}", headers=headers,
                                      json={"is_active": False})
    assert paused.status_code == 200 and paused.json()["is_active"] is False
    assert (await phone.client.post(PREFIX + "/rules/run", headers=headers)).status_code == 202
    assert (await phone.client.delete(PREFIX + f"/rules/{rule_id}", headers=headers)).status_code == 204

    goal = await phone.client.post(PREFIX + "/goals", headers=headers,
                                   json={"name": "Synthetic", "target_amount": "100.00"})
    assert goal.status_code == 201
    goal_id = goal.json()["id"]
    saved = await phone.client.patch(PREFIX + f"/goals/{goal_id}", headers=headers,
                                     json={"saved_amount": "25.00"})
    assert saved.status_code == 200 and saved.json()["progress_percent"] == 25
    assert (await phone.client.delete(PREFIX + f"/goals/{goal_id}", headers=headers)).status_code == 204

    renamed = await phone.client.patch(PREFIX + f"/accounts/{ledger.account_id}", headers=headers,
                                       json={"name": "Synthetic renamed"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Synthetic renamed"

    bulk = await phone.client.post(PREFIX + "/transactions/bulk", headers=headers,
                                   json={"transaction_ids": [transaction], "action": "exclude"})
    assert bulk.status_code == 200 and bulk.json()["updated"] == 1
    refused = [
        ("POST", "/transactions/import/commit", {}),
        ("DELETE", f"/accounts/{ledger.account_id}", None),
        ("GET", "/households/export?format=csv", None),
    ]
    for method, route, body in refused:
        result = await phone.client.request(method, PREFIX + route, headers=headers, json=body)
        assert result.status_code == 403, (method, route, result.status_code)

    # A hand-entered transaction can be deleted from the phone, as on the web.
    deleted = await phone.client.delete(PREFIX + f"/transactions/{transaction}", headers=headers)
    assert deleted.status_code == 204
    async with ledger.sessions() as db:
        assert await db.scalar(text("SELECT count(*) FROM transactions WHERE id = :id"),
                               {"id": transaction}) == 0
        assert await db.scalar(text("SELECT count(*) FROM accounts WHERE id = :id"),
                               {"id": ledger.account_id}) == 1


async def test_phone_reads_reports_and_manages_categories_and_tags(phone):
    issued = await tokens(phone)
    headers = bearer(issued["access_token"])
    ledger = phone.ledger
    period = "start=2026-10-01&end=2026-11-05"
    for route in (f"/reports/trends?{period}", f"/reports/anomalies?{period}", "/categories/groups",
                  f"/reports/category/{ledger.category_id}"):
        result = await phone.client.get(PREFIX + route, headers=headers)
        assert result.status_code == 200, (route, result.status_code)
    # Where the money went: the same nodes and links the website draws.
    flow = await phone.client.get(PREFIX + f"/reports/cash-flow-sankey?{period}", headers=headers)
    assert flow.status_code == 200
    assert {"total_income", "total_expenses", "nodes", "links"} <= flow.json().keys()

    group_id = (await phone.client.get(PREFIX + "/categories", headers=headers)).json()[0]["group_id"]
    created = await phone.client.post(PREFIX + "/categories", headers=headers, json={
        "name": "Synthetic phone category", "group_id": group_id, "color": "#4f8062",
    })
    assert created.status_code == 201
    category = created.json()["id"]
    edited = await phone.client.patch(PREFIX + f"/categories/{category}", headers=headers,
                                      json={"budget_month_offset": -1, "flex_bucket": "fixed"})
    assert edited.status_code == 200 and edited.json()["budget_month_offset"] == -1
    assert (await phone.client.delete(PREFIX + f"/categories/{category}", headers=headers)).status_code == 204

    tag = await phone.client.post(PREFIX + "/categories/tags", headers=headers, json={"name": "Synthetic tag"})
    assert tag.status_code == 201
    tag_id = tag.json()["id"]
    renamed = await phone.client.patch(PREFIX + f"/categories/tags/{tag_id}", headers=headers,
                                       json={"name": "Synthetic tag renamed"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Synthetic tag renamed"
    assert (await phone.client.delete(PREFIX + f"/categories/tags/{tag_id}", headers=headers)).status_code == 204

    for method, route, body in (
        ("GET", "/households/export?format=csv", None),
    ):
        result = await phone.client.request(method, PREFIX + route, headers=headers, json=body)
        assert result.status_code == 403, (method, route, result.status_code)


async def test_phone_uses_the_assistant_like_the_web(phone, monkeypatch):
    from app.api import conversations as conversations_api

    issued = await tokens(phone)
    headers = bearer(issued["access_token"])
    assert (await phone.client.get(PREFIX + "/system/ai", headers=headers)).status_code == 200
    for route in ("/assistant/threads", "/assistant/memories"):
        assert (await phone.client.get(PREFIX + route, headers=headers)).status_code == 200, route

    async def fake_answer(db, household_id, messages, memory_block=""):
        return {"ok": True, "reply": "Synthetic answer", "suggested_memory": "Synthetic fact"}

    monkeypatch.setattr(conversations_api, "ai_configured", lambda: True)
    monkeypatch.setattr(conversations_api, "answer", fake_answer)
    asked = await phone.client.post(PREFIX + "/assistant/ask", headers=headers,
                                    json={"question": "Synthetic question?"})
    assert asked.status_code == 200, asked.text
    reply = asked.json()
    assert reply["reply"] == "Synthetic answer" and reply["suggested_memory"] == "Synthetic fact"
    thread = reply["thread_id"]
    follow = await phone.client.post(PREFIX + "/assistant/ask", headers=headers,
                                     json={"question": "And then?", "thread_id": thread})
    assert follow.status_code == 200 and follow.json()["thread_id"] == thread
    detail = await phone.client.get(PREFIX + f"/assistant/threads/{thread}", headers=headers)
    assert [m["role"] for m in detail.json()["messages"]] == ["user", "assistant", "user", "assistant"]
    renamed = await phone.client.patch(PREFIX + f"/assistant/threads/{thread}", headers=headers,
                                       json={"title": "Synthetic title"})
    assert renamed.status_code == 200 and renamed.json()["title"] == "Synthetic title"

    memory = await phone.client.post(PREFIX + "/assistant/memories", headers=headers,
                                     json={"fact": "Synthetic fact"})
    assert memory.status_code == 201
    memory_id = memory.json()["id"]
    off = await phone.client.patch(PREFIX + f"/assistant/memories/{memory_id}", headers=headers,
                                   json={"is_active": False})
    assert off.status_code == 200 and off.json()["is_active"] is False
    assert (await phone.client.delete(PREFIX + f"/assistant/memories/{memory_id}", headers=headers)).status_code == 204

    # Approved rule proposals land last, each with its own priority (the column
    # default gave them all 100, and a reorder between equals does nothing).
    async with phone.ledger.sessions() as db:
        category_name = await db.scalar(text("SELECT name FROM categories WHERE id = :id"),
                                        {"id": phone.ledger.category_id})
    priorities = []
    for merchant in ("Synthetic shop one", "Synthetic shop two"):
        async def propose(db, household_id, messages, memory_block="", merchant=merchant):
            return {"ok": True, "reply": "Sure.", "proposal": {
                "action": "create_rule", "merchant": merchant, "category": category_name}}

        monkeypatch.setattr(conversations_api, "answer", propose)
        offered = await phone.client.post(PREFIX + "/assistant/ask", headers=headers,
                                          json={"question": "Remember this shop?"})
        proposal = offered.json()["proposal"]
        assert proposal is not None, offered.json()
        approved = await phone.client.post(PREFIX + f"/assistant/proposals/{proposal['id']}/approve",
                                           headers=headers)
        assert approved.status_code == 200 and approved.json()["status"] == "approved"
        async with phone.ledger.sessions() as db:
            priorities.append(await db.scalar(
                text("SELECT priority FROM categorization_rules WHERE merchant_pattern = :m"), {"m": merchant}))
    assert priorities[0] != 100 and priorities[1] > priorities[0], priorities

    # Through the device gate to the handler: an unknown proposal is 404, not 403.
    for action in ("approve", "reject"):
        result = await phone.client.post(PREFIX + f"/assistant/proposals/{uuid.uuid4()}/{action}", headers=headers)
        assert result.status_code == 404, (action, result.status_code)
    assert (await phone.client.delete(PREFIX + f"/assistant/threads/{thread}", headers=headers)).status_code == 204
    # The old one-shot chat endpoint and AI administration stay off the phone.
    for method, route in (("POST", "/assistant/chat"), ("GET", "/assistant/proposals"),
                          ("GET", "/system/ai/models"), ("PUT", "/system/ai/config")):
        result = await phone.client.request(method, PREFIX + route, headers=headers, json={})
        assert result.status_code == 403, (method, route, result.status_code)


async def test_phone_reviews_suggestions_and_undoes_them(phone):
    issued = await tokens(phone)
    headers = bearer(issued["access_token"])
    ran = await phone.client.post(PREFIX + "/organizer/run", headers=headers)
    assert ran.status_code == 200, ran.text
    listed = await phone.client.get(PREFIX + "/organizer/proposals", headers=headers)
    assert listed.status_code == 200
    assert (await phone.client.get(PREFIX + "/activity/undoable", headers=headers)).status_code == 200
    unknown = str(uuid.uuid4())
    # Through the device gate to the handlers: unknown suggestions conflict, never 403.
    for method, route, body in (
        ("PATCH", f"/organizer/proposals/{unknown}", {"payload": {"planned_amount": "1"}, "expected_revision": "x"}),
        ("POST", "/organizer/proposals/approve", {"proposal_ids": [unknown], "expected_revisions": {unknown: "x"}}),
        ("POST", "/organizer/proposals/reject", {"proposal_ids": [unknown], "expected_revisions": {unknown: "x"}}),
        ("POST", "/activity/undo", {}),
    ):
        result = await phone.client.request(method, PREFIX + route, headers=headers, json=body)
        assert result.status_code == 409, (method, route, result.status_code)


async def test_phone_adds_accounts_earners_groups_and_maps_a_paycheck(phone):
    issued = await tokens(phone)
    headers = bearer(issued["access_token"])
    ledger = phone.ledger
    account = await phone.client.post(PREFIX + "/accounts", headers=headers, json={
        "name": "Synthetic cash", "type": "cash", "kind": "asset", "current_balance": "40.00",
    })
    assert account.status_code == 201 and account.json()["is_manual"] is True
    account_id = account.json()["id"]

    source = await phone.client.post(PREFIX + "/income-sources", headers=headers, json={
        "name": "Synthetic earner", "amount": "1000.00", "cadence": "biweekly", "first_paid_on": "2026-10-30",
    })
    assert source.status_code == 201
    source_id = source.json()["id"]
    changed = await phone.client.patch(PREFIX + f"/income-sources/{source_id}", headers=headers,
                                       json={"amount": "1100.00"})
    assert changed.status_code == 200 and changed.json()["amount"] in ("1100.00", "1100")

    deposit = await phone.client.post(PREFIX + "/transactions", headers=headers, json={
        "account_id": account_id, "merchant_name": "Synthetic payroll", "amount": "1100.00",
        "posted_date": "2026-11-05",
    })
    assert deposit.status_code == 201
    deposit_id = deposit.json()["id"]
    preview = await phone.client.get(
        PREFIX + f"/transactions/{deposit_id}/paycheck-preview?income_source_id={source_id}", headers=headers)
    assert preview.status_code == 200 and preview.json()["matching_count"] == 1
    mapped = await phone.client.put(PREFIX + f"/transactions/{deposit_id}/income-source", headers=headers,
                                    json={"income_source_id": source_id})
    assert mapped.status_code == 200 and mapped.json()["income_source_id"] == source_id
    unmapped = await phone.client.put(PREFIX + f"/transactions/{deposit_id}/income-source", headers=headers,
                                      json={"income_source_id": None})
    assert unmapped.status_code == 200 and unmapped.json()["income_source_id"] is None
    assert (await phone.client.delete(PREFIX + f"/income-sources/{source_id}", headers=headers)).status_code == 204

    group = await phone.client.post(PREFIX + "/categories/groups", headers=headers,
                                    json={"name": "Synthetic group"})
    assert group.status_code == 201
    group_id = group.json()["id"]
    renamed = await phone.client.patch(PREFIX + f"/categories/groups/{group_id}", headers=headers,
                                       json={"name": "Synthetic renamed group", "sort_order": 5})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Synthetic renamed group"
    assert (await phone.client.delete(PREFIX + f"/categories/groups/{group_id}", headers=headers)).status_code == 204
    # Removing an account stays on the website.
    assert (await phone.client.delete(PREFIX + f"/accounts/{account_id}", headers=headers)).status_code == 403
    assert ledger.account_id



async def test_phone_plans_previews_reconciles_and_asks_for_ai_review(phone, monkeypatch):
    issued = await tokens(phone)
    headers = bearer(issued["access_token"])
    account_id = str(phone.ledger.account_id)

    reconcile = await phone.client.get(PREFIX + "/accounts/reconcile", headers=headers)
    assert reconcile.status_code == 200 and "accounts" in reconcile.json()

    created = await phone.client.post(PREFIX + "/obligations", headers=headers, json={
        "name": "Synthetic rent", "amount": "900.00", "cadence": "monthly",
        "start_date": "2026-11-01", "first_due_date": "2026-11-01", "account_id": account_id,
    })
    assert created.status_code == 201
    obligation_id = created.json()["id"]
    listed = await phone.client.get(PREFIX + "/obligations", headers=headers)
    assert [item["id"] for item in listed.json()] == [obligation_id]
    stopped = await phone.client.patch(PREFIX + f"/obligations/{obligation_id}", headers=headers,
                                       json={"is_active": False})
    assert stopped.status_code == 200 and stopped.json()["is_active"] is False

    preview = await phone.client.post(PREFIX + "/rules/preview", headers=headers,
                                      json={"match_type": "contains", "merchant_pattern": "synthetic"})
    assert preview.status_code == 200 and "matched" in preview.json()

    projection = await phone.client.post(PREFIX + "/forecast/budget", headers=headers, json={
        "start_month": today_in(None).strftime("%Y-%m"), "months": 3,
        "starting_balance": {"account_id": account_id}, "basis": "remaining_from_today",
    })
    assert projection.status_code == 200, projection.text
    assert projection.json()["rows"]

    queued: list[str] = []

    async def fake_enqueue(name, *args, **kwargs):
        queued.append(name)

    monkeypatch.setattr(transactions_api, "ai_configured", lambda: True)
    monkeypatch.setattr(transactions_api, "enqueue_job", fake_enqueue)
    review = await phone.client.post(PREFIX + "/transactions/ai-review", headers=headers, json={})
    assert review.status_code == 202, review.text
    assert queued == (["ai_review_household"] if review.json()["queued"] else [])
    progress = await phone.client.get(PREFIX + "/transactions/ai-review/progress", headers=headers)
    assert progress.status_code == 200 and progress.json()["state"] in ("idle", "queued")


async def test_pairing_and_phone_cannot_cross_households_or_users(phone):
    code = await pair(phone)
    async with phone.ledger.sessions() as db:
        other = User(
            email="other@example.com",
            display_name="Synthetic other",
            password_hash=security.hash_password(PASSWORD),
        )
        household = Household(name="Other household")
        db.add_all([other, household])
        await db.flush()
        db.add(
            HouseholdMember(user_id=other.id, household_id=household.id, role=HouseholdRole.owner)
        )
        await db.commit()
        other_cookie = await security.create_session(other.id, household.id, "owner")
    try:
        assert (await login(phone, code, email=other.email)).status_code == 401
        issued = (await login(phone, code)).json()
        foreign = await phone.client.delete(
            PREFIX + "/profile/devices/" + issued["device_id"],
            headers={"Origin": phone.origin, "Cookie": f"{security.SESSION_COOKIE}={other_cookie}"},
        )
        assert foreign.status_code == 404
        result = await phone.client.get(PREFIX + "/auth/me", headers=bearer(issued["access_token"]))
        assert result.json()["household_id"] == str(phone.ledger.household_id)
    finally:
        await security.destroy_session(other_cookie)


async def test_global_revocation_waits_for_a_concurrent_phone_login(phone, monkeypatch):
    issued_in_transaction = asyncio.Event()
    release_login = asyncio.Event()
    original = devices.record_security_event

    async def pause_success(db, event_type, **kwargs):
        if event_type == "auth.phone_login" and kwargs.get("success", True):
            issued_in_transaction.set()
            await release_login.wait()
        return await original(db, event_type, **kwargs)

    monkeypatch.setattr(devices, "record_security_event", pause_success)
    code = await pair(phone)
    login_task = asyncio.create_task(login(phone, code))
    await asyncio.wait_for(issued_in_transaction.wait(), 5)
    revocation = asyncio.create_task(web(phone, "POST", "/profile/sessions/revoke-others"))
    try:
        async with asyncio.timeout(5):
            while not revocation.done():
                async with phone.ledger.sessions() as observer:
                    waiting = await observer.scalar(
                        text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_stat_activity
                            WHERE datname = current_database() AND wait_event_type = 'Lock'
                              AND query LIKE '%FOR NO KEY UPDATE%'
                        )
                    """)
                    )
                if waiting:
                    break
                await asyncio.sleep(0.01)
        assert not revocation.done()
    finally:
        release_login.set()
        signed_in, signed_out = await asyncio.gather(login_task, revocation)
    assert signed_in.status_code == 200 and signed_out.status_code == 200
    issued = signed_in.json()
    assert (await get_profile(phone, issued["access_token"])).status_code == 401
    assert (await refresh(phone, issued["refresh_token"])).status_code == 401
