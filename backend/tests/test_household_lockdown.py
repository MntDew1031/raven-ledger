"""Exercise real household membership writes through the HTTP routes."""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy import func, select

from app.api import auth, households
from app.config import get_settings
from app.database import get_db
from app.models import HouseholdMember, User
from app.security import current_auth
import test_review_persistence as fixtures

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("RAVEN_TEST_DATABASE_URL"), reason="requires disposable PostgreSQL"
    ),
]


@pytest_asyncio.fixture
async def ledger(monkeypatch):
    fixture = fixtures.TestReviewPersistence()
    await fixture.asyncSetUp()
    try:
        monkeypatch.setattr(get_settings(), "household_member_limit", 2)
        monkeypatch.setattr(auth, "enforce_rate_limit", AsyncMock())
        app = FastAPI()
        app.include_router(auth.router)
        app.include_router(households.router)
        async with fixture.sessions() as db:
            owner = await db.get(User, fixture.user_id)
            first, second = [
                User(
                    email=f"invitee-{i}@example.com",
                    display_name=f"Invitee {i}",
                    password_hash="unused",
                )
                for i in range(2)
            ]
            db.add_all([first, second])
            await db.commit()

        async def database():
            async with fixture.sessions() as db:
                yield db

        def signed_in(request: Request):
            user = {item.email: item for item in (owner, first, second)}[
                request.headers["X-Test-User"]
            ]
            return SimpleNamespace(user=user, household_id=fixture.household_id, role="owner")

        app.dependency_overrides[get_db] = database
        app.dependency_overrides[current_auth] = signed_in
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield SimpleNamespace(
                client=client, fixture=fixture, owner=owner, first=first, second=second
            )
    finally:
        await fixture._remove_database()


async def invite(ledger, user):
    return await ledger.client.post(
        "/households/invites",
        json={"email": user.email},
        headers={"X-Test-User": ledger.owner.email},
    )


async def accept(ledger, user, token, *, legacy=False):
    return await ledger.client.post(
        f"/households/invites/{token}/accept" if legacy else "/households/invites/accept",
        json={"token": token},
        headers={"X-Test-User": user.email},
    )


async def test_closed_registration_rejects_even_a_valid_invite(ledger):
    created = await invite(ledger, SimpleNamespace(email="third@example.com"))
    assert created.status_code == 200
    status = await ledger.client.get("/auth/registration")
    assert status.json() == {"open": False, "reason": "closed"}
    for token in (None, created.json()["invite_token"]):
        response = await ledger.client.post(
            "/auth/register",
            json={
                "email": "third@example.com",
                "display_name": "Third person",
                "password": "synthetic test password",
                "household_name": "Synthetic household",
                "invite_token": token,
            },
        )
        assert response.status_code == 403
    async with ledger.fixture.sessions() as db:
        assert not await db.scalar(select(User.id).where(User.email == "third@example.com"))


async def test_full_household_rejects_new_and_outstanding_invites(ledger):
    first = (await invite(ledger, ledger.first)).json()["invite_token"]
    second = (await invite(ledger, ledger.second)).json()["invite_token"]
    assert (await accept(ledger, ledger.first, first)).status_code == 204
    refused = await invite(ledger, ledger.second)
    assert refused.status_code == 409
    assert refused.json() == {"detail": "Household full"}
    for legacy in (False, True):
        refused = await accept(ledger, ledger.second, second, legacy=legacy)
        assert refused.status_code == 409
        assert refused.json() == {"detail": "Household full"}


async def test_two_redemptions_cannot_take_the_same_remaining_seat(ledger):
    tokens = [
        (await invite(ledger, user)).json()["invite_token"]
        for user in (ledger.first, ledger.second)
    ]
    replies = await asyncio.wait_for(
        asyncio.gather(
            accept(ledger, ledger.first, tokens[0]),
            accept(ledger, ledger.second, tokens[1], legacy=True),
        ),
        timeout=10,
    )
    assert sorted(reply.status_code for reply in replies) == [204, 409]
    async with ledger.fixture.sessions() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(HouseholdMember)
                .where(HouseholdMember.household_id == ledger.fixture.household_id)
            )
            == 2
        )


async def test_expiration_migration_preserves_accepted_invites(ledger):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.models import HouseholdInvite

    for user in (ledger.first, ledger.second):
        assert (await invite(ledger, user)).status_code == 200
    old = datetime.now(timezone.utc) - timedelta(days=1)
    async with ledger.fixture.sessions() as db:
        rows = {row.invited_email: row for row in (await db.scalars(select(HouseholdInvite))).all()}
        rows[ledger.first.email].accepted_at = old
        accepted_expiry = rows[ledger.first.email].expires_at
        await db.commit()

    migration = import_module("migrations.versions.20261105_01_expire_household_invites")

    def upgrade(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

    async with ledger.fixture.engine.begin() as connection:
        await connection.run_sync(upgrade)

    async with ledger.fixture.sessions() as db:
        rows = {row.invited_email: row for row in (await db.scalars(select(HouseholdInvite))).all()}
        assert rows[ledger.first.email].accepted_at == old
        assert rows[ledger.first.email].expires_at == accepted_expiry
        assert rows[ledger.second.email].expires_at <= datetime.now(timezone.utc)
