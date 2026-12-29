"""Undo must target the action the person was actually shown."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.api import activity
from app.database import get_db
from app.security import current_auth


@pytest.fixture
def undo_app(monkeypatch):
    db = AsyncMock()
    auth = SimpleNamespace(household_id=uuid.uuid4(), role="member")
    latest = SimpleNamespace(id=uuid.uuid4(), summary="The action currently shown")
    lookup = AsyncMock(return_value=latest)
    apply = AsyncMock(return_value={"restored": 1, "skipped": 0})
    monkeypatch.setattr(activity.undo, "undoable", lookup)
    monkeypatch.setattr(activity.undo, "apply_undo", apply)
    app = FastAPI()
    app.include_router(activity.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[current_auth] = lambda: auth
    return app, db, auth, latest, lookup, apply


@pytest.mark.asyncio
async def test_stale_display_cannot_undo_a_newer_household_action(undo_app):
    app, db, _, _, _, apply = undo_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/activity/undo", json={"expected_entry_id": str(uuid.uuid4())}
        )
    assert result.status_code == 409
    apply.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_matching_action_is_undone_once(undo_app):
    app, db, auth, latest, lookup, apply = undo_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/activity/undo", json={"expected_entry_id": str(latest.id)}
        )
    assert result.status_code == 200
    assert result.json()["summary"] == latest.summary
    lookup.assert_awaited_once_with(db, auth.household_id, lock=True)
    apply.assert_awaited_once_with(db, latest)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_expired_action_has_no_side_effects(undo_app):
    app, db, _, latest, lookup, apply = undo_app
    lookup.return_value = None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/activity/undo", json={"expected_entry_id": str(latest.id)}
        )
    assert result.status_code == 409
    apply.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_viewer_cannot_undo_even_with_a_matching_id(undo_app):
    app, db, auth, latest, lookup, apply = undo_app
    auth.role = "viewer"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/activity/undo", json={"expected_entry_id": str(latest.id)}
        )
    assert result.status_code == 403
    lookup.assert_not_awaited()
    apply.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_action_id_is_rejected(undo_app):
    app, _, _, _, lookup, apply = undo_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/activity/undo", json={"expected_entry_id": "not-an-id"}
        )
    assert result.status_code == 422
    lookup.assert_not_awaited()
    apply.assert_not_awaited()
