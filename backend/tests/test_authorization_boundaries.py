"""Behavioral guards for operator provisioning, login, and sandbox actions.

Every identity and provider response is synthetic. These route-level tests use
mocked storage/provider boundaries; they never contact a bank or a live ledger.
"""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI

from app import security
from app.api import auth as auth_api
from app.api import households, plaid as plaid_api, system
from app.database import get_db
from app.models import Household, HouseholdMember, HouseholdRole, User
from app.schemas import UserResponse
from app.security import current_auth
from app.services import plaid_service


@pytest.fixture
def boundary_app(monkeypatch):
    db = MagicMock()
    for method in ("scalar", "scalars", "get", "execute", "flush", "commit", "rollback"):
        setattr(db, method, AsyncMock())
    db.scalar.return_value = None
    db.execute.return_value = SimpleNamespace(rowcount=0)
    db.add.side_effect = lambda row: setattr(row, "id", row.id or uuid.uuid4())
    home = Household(id=uuid.uuid4(), name="Synthetic home", is_sandbox=False)
    db.get.return_value = home
    user = User(
        id=uuid.uuid4(), email="operator@example.com", display_name="Synthetic owner",
        password_hash="synthetic-hash", is_active=True,
    )
    auth = SimpleNamespace(
        user=user, household_id=home.id, role="owner", session_id="synthetic-session",
        via_api_key=False,
    )
    monkeypatch.setattr(security.settings, "operator_emails", "operator@example.com")
    monkeypatch.setattr(households, "require_invite_capacity", AsyncMock())
    monkeypatch.setattr(auth_api, "enforce_rate_limit", AsyncMock(return_value="rate-key"))
    monkeypatch.setattr(auth_api, "clear_rate_limit", AsyncMock())
    monkeypatch.setattr(auth_api, "hash_password", lambda _: "synthetic-hash")
    monkeypatch.setattr(auth_api, "verify_password", lambda *_: True)
    monkeypatch.setattr(auth_api, "create_session", AsyncMock(return_value="synthetic-token"))
    monkeypatch.setattr(auth_api, "_set_cookie", AsyncMock())
    monkeypatch.setattr(auth_api, "_default_categories", AsyncMock())
    monkeypatch.setattr(auth_api, "ensure_profile", AsyncMock())
    monkeypatch.setattr(auth_api, "user_response", lambda item, _: UserResponse(
        id=item.id, email=item.email, display_name=item.display_name,
    ))
    for module in (auth_api, households, plaid_api):
        monkeypatch.setattr(module, "record_security_event", AsyncMock())
    switch = AsyncMock()
    monkeypatch.setattr(households, "switch_session_household", switch)
    app = FastAPI()
    for router in (auth_api.router, households.router, plaid_api.router):
        app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[current_auth] = lambda: auth
    return SimpleNamespace(app=app, db=db, auth=auth, home=home, switch=switch)


async def request(state, method, path, **kwargs):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=state.app), base_url="http://test"
    ) as client:
        return await client.request(method, path, **kwargs)


def registration(**changes):
    return {
        "email": "Operator@Example.com", "display_name": "Synthetic user",
        "password": "synthetic-long-password", "household_name": "Synthetic home",
        **changes,
    }


@pytest.mark.asyncio
async def test_unregistered_operator_cannot_be_provisioned_by_an_invitation(boundary_app):
    state = boundary_app
    result = await request(state, "POST", "/households/invites", json={
        "email": "Operator@Example.com", "role": "owner",
    })
    assert result.status_code == 403
    state.db.add.assert_not_called()
    state.db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_operator_can_receive_an_invite_for_authenticated_acceptance(boundary_app):
    state = boundary_app
    state.db.scalar.side_effect = [None, state.auth.user.id]
    result = await request(state, "POST", "/households/invites", json={
        "email": "operator@example.com", "role": "member",
    })
    assert result.status_code == 200
    assert result.json()["invite_token"]


@pytest.mark.asyncio
async def test_nonoperator_invitation_is_unchanged(boundary_app):
    result = await request(boundary_app, "POST", "/households/invites", json={
        "email": "partner@example.com", "role": "member",
    })
    assert result.status_code == 200


@pytest.mark.asyncio
async def test_first_user_can_still_bootstrap_the_configured_operator(boundary_app):
    state = boundary_app
    state.db.scalar.return_value = False
    result = await request(state, "POST", "/auth/register", json=registration())
    assert result.status_code == 201
    assert result.json()["user"]["email"] == "operator@example.com"
    state.db.commit.assert_awaited_once()


def login_storage(state, *, mfa=False):
    state.auth.user.mfa_enabled_at = datetime.now(timezone.utc) if mfa else None
    state.db.scalar.return_value = state.auth.user
    state.db.scalars.return_value = SimpleNamespace(first=lambda: HouseholdMember(
        household_id=state.home.id, user_id=state.auth.user.id, role=HouseholdRole.owner,
    ))


@pytest.mark.asyncio
async def test_login_has_a_normalized_account_counter_independent_of_network(boundary_app, monkeypatch):
    state = boundary_app
    login_storage(state)
    calls = []

    async def limit(bucket, identifier, **options):
        calls.append((bucket, identifier, options))
        return f"rate-{bucket}"

    monkeypatch.setattr(auth_api, "enforce_rate_limit", limit)
    for email, ip in [("Operator@Example.com", "192.0.2.1"), ("operator@example.com", "192.0.2.2")]:
        result = await request(state, "POST", "/auth/login", json={
            "email": email, "password": "synthetic-password",
        }, headers={"cf-connecting-ip": ip})
        assert result.status_code == 200
    account_calls = [call for call in calls if call[0] == "login-account"]
    assert len(account_calls) == 2
    assert account_calls[0][1] == account_calls[1][1] == "operator@example.com"
    assert account_calls[0][2]["limit"] <= 20
    assert "operator@example.com" not in security.rate_limit_key("login-account", "operator@example.com")
    assert auth_api.clear_rate_limit.await_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("mfa_code, expected_status", [(None, 428), ("123456", 401)])
async def test_mfa_challenge_and_failure_do_not_clear_account_attempts(boundary_app, monkeypatch, mfa_code, expected_status):
    state = boundary_app
    login_storage(state, mfa=True)
    monkeypatch.setattr(auth_api, "verify_user_mfa", lambda *_: (False, False))
    result = await request(state, "POST", "/auth/login", json={
        "email": "operator@example.com", "password": "synthetic-password", "mfa_code": mfa_code,
    })
    assert result.status_code == expected_status
    buckets = [call.args[0] for call in auth_api.enforce_rate_limit.await_args_list]
    assert "login-account" in buckets
    auth_api.clear_rate_limit.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_mfa_login_clears_both_counters(boundary_app, monkeypatch):
    state = boundary_app
    login_storage(state, mfa=True)
    monkeypatch.setattr(auth_api, "verify_user_mfa", lambda *_: (True, False))
    result = await request(state, "POST", "/auth/login", json={
        "email": "operator@example.com", "password": "synthetic-password", "mfa_code": "123456",
    })
    assert result.status_code == 200
    assert auth_api.clear_rate_limit.await_count == 2


@pytest.mark.asyncio
async def test_exhausted_account_limit_stops_before_password_lookup(boundary_app, monkeypatch):
    state = boundary_app
    counters = SimpleNamespace(incr=AsyncMock(return_value=21), ttl=AsyncMock(return_value=800))
    monkeypatch.setattr(security, "redis", counters)
    monkeypatch.setattr(auth_api, "enforce_rate_limit", security.enforce_rate_limit)
    result = await request(state, "POST", "/auth/login", json={
        "email": "operator@example.com", "password": "synthetic-password",
    }, headers={"cf-connecting-ip": "192.0.2.3", "x-forwarded-for": "192.0.2.4"})
    assert result.status_code == 429
    assert result.headers["retry-after"] == "800"
    state.db.scalar.assert_not_awaited()
    key = counters.incr.await_args.args[0]
    assert key.startswith("rate:login-account:")
    assert "operator@example.com" not in key


@pytest.mark.asyncio
async def test_existing_operator_can_accept_a_household_invite(boundary_app, monkeypatch):
    state = boundary_app
    invite = SimpleNamespace(household_id=uuid.uuid4(), role=HouseholdRole.member)
    monkeypatch.setattr(households, "load_open_invite", AsyncMock(return_value=invite))
    result = await request(state, "POST", "/households/invites/accept", json={
        "token": "synthetic-existing-user-token",
    })
    assert result.status_code == 204
    assert invite.accepted_at is not None


@pytest.mark.asyncio
async def test_operator_step_up_is_limited_by_user_as_well_as_ip(boundary_app, monkeypatch):
    state = boundary_app
    state.app.include_router(system.router)
    limiter = AsyncMock(return_value="synthetic-rate")
    monkeypatch.setattr(system, "enforce_rate_limit", limiter)
    monkeypatch.setattr(system, "verify_password", lambda *_: False)
    monkeypatch.setattr(system, "record_security_event", AsyncMock())
    result = await request(state, "POST", "/system/operator/confirm", json={"password": "synthetic-wrong"})
    assert result.status_code == 403
    first = limiter.await_args_list[0]
    assert first.args == ("operator-confirm-user", str(state.auth.user.id))


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["viewer", "member"])
@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_sandbox_nonowners_cannot_mutate_or_switch_sessions(boundary_app, role, method):
    state = boundary_app
    state.home.is_sandbox = True
    state.auth.role = role
    membership = HouseholdMember(
        household_id=state.home.id, user_id=state.auth.user.id, role=HouseholdRole(role),
    )
    state.db.scalar.return_value = membership
    result = await request(state, method, f"/households/sandboxes/{state.home.id}",
                           **({"json": {"name": "New name"}} if method == "PATCH" else {}))
    assert result.status_code == 403
    state.switch.assert_not_awaited()
    state.db.commit.assert_not_awaited()
    assert state.home.name == "Synthetic home"


@pytest.mark.asyncio
async def test_sandbox_owner_is_checked_on_target_not_current_household(boundary_app):
    state = boundary_app
    target = Household(id=uuid.uuid4(), name="Experiment", is_sandbox=True)
    state.auth.role = "viewer"  # Current ledger role is not the target role.
    state.db.get.return_value = target
    state.db.scalar.return_value = HouseholdMember(
        household_id=target.id, user_id=state.auth.user.id, role=HouseholdRole.owner,
    )
    result = await request(state, "PATCH", f"/households/sandboxes/{target.id}", json={"name": "Renamed"})
    assert result.status_code == 200
    assert result.json()["name"] == "Renamed"
    assert result.json()["role"] == "owner"


@pytest.mark.asyncio
async def test_nonmember_cannot_delete_a_sandbox(boundary_app):
    state = boundary_app
    state.home.is_sandbox = True
    state.db.scalar.return_value = None
    result = await request(state, "DELETE", f"/households/sandboxes/{state.home.id}")
    assert result.status_code == 403
    state.switch.assert_not_awaited()
    state.db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_can_delete_another_sandbox_without_switching(boundary_app):
    state = boundary_app
    target = Household(id=uuid.uuid4(), name="Disposable", is_sandbox=True)
    state.db.get.return_value = target
    state.db.scalar.return_value = HouseholdMember(
        household_id=target.id, user_id=state.auth.user.id, role=HouseholdRole.owner,
    )
    result = await request(state, "DELETE", f"/households/sandboxes/{target.id}")
    assert result.status_code == 204
    state.switch.assert_not_awaited()
    state.db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_ledger_cannot_be_deleted_by_sandbox_endpoint(boundary_app):
    state = boundary_app
    state.auth.household_id = uuid.uuid4()
    result = await request(state, "DELETE", f"/households/sandboxes/{state.home.id}")
    assert result.status_code == 409
    state.switch.assert_not_awaited()
    state.db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/link-token", "/exchange", "/connections/{id}/sync", "/connections/{id}/link-token", "/connections/{id}/updated"])
async def test_sandboxes_cannot_start_or_sync_bank_connections(boundary_app, monkeypatch, route):
    state = boundary_app
    state.home.is_sandbox = True
    connection = SimpleNamespace(id=uuid.uuid4(), institution_name="Synthetic bank", encrypted_access_token="unused")
    state.db.scalar.return_value = connection
    token = MagicMock(return_value="synthetic-token")
    exchange = AsyncMock(return_value=connection)
    enqueue = AsyncMock()
    monkeypatch.setattr(plaid_api, "create_link_token", token)
    monkeypatch.setattr(plaid_api, "create_update_link_token", token)
    monkeypatch.setattr(plaid_api, "exchange_public_token", exchange)
    monkeypatch.setattr(plaid_api, "enqueue_job", enqueue)
    body = {"public_token": "synthetic-public-token", "institution_name": "Synthetic bank"}
    result = await request(state, "POST", "/plaid" + route.format(id=connection.id), json=body)
    assert result.status_code == 403
    token.assert_not_called()
    exchange.assert_not_awaited()
    enqueue.assert_not_awaited()
    state.db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_ledger_can_still_start_plaid_link(boundary_app, monkeypatch):
    state = boundary_app
    token = MagicMock(return_value="synthetic-token")
    monkeypatch.setattr(plaid_api, "create_link_token", token)
    result = await request(state, "POST", "/plaid/link-token")
    assert result.status_code == 200
    token.assert_called_once_with(state.auth.user.id)


@pytest.mark.asyncio
async def test_sandbox_webhook_does_not_enqueue_a_bank_sync(boundary_app, monkeypatch):
    state = boundary_app
    state.home.is_sandbox = True
    state.db.scalar.return_value = SimpleNamespace(id=uuid.uuid4(), household_id=state.home.id)
    monkeypatch.setattr(plaid_api, "verify_webhook", lambda *_: True)
    enqueue = AsyncMock()
    monkeypatch.setattr(plaid_api, "enqueue_job", enqueue)
    result = await request(state, "POST", "/plaid/webhook", json={
        "item_id": "synthetic-item", "webhook_type": "TRANSACTIONS",
    })
    assert result.status_code == 202
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["ITEM_LOGIN_REQUIRED", "PENDING_EXPIRATION", "PENDING_DISCONNECT"])
async def test_item_attention_webhook_preserves_reconnect_reason(boundary_app, monkeypatch, code):
    state = boundary_app
    connection = SimpleNamespace(id=uuid.uuid4(), household_id=state.home.id, status="healthy", error_code=None)
    state.db.scalar.return_value = connection
    monkeypatch.setattr(plaid_api, "verify_webhook", lambda *_: True)
    payload = {"item_id": "synthetic-item", "webhook_type": "ITEM",
        "webhook_code": "ERROR" if code == "ITEM_LOGIN_REQUIRED" else code}
    if code == "ITEM_LOGIN_REQUIRED":
        payload["error"] = {"error_code": code}
    result = await request(state, "POST", "/plaid/webhook", json=payload)
    assert result.status_code == 202
    assert (connection.status, connection.error_code) == ("error", code)
    state.db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_sync_request_does_not_erase_bank_reauthentication_error(boundary_app, monkeypatch):
    state = boundary_app
    connection = SimpleNamespace(id=uuid.uuid4(), household_id=state.home.id, status="error", error_code="ITEM_LOGIN_REQUIRED")
    state.db.scalar.return_value = connection
    enqueue = AsyncMock()
    monkeypatch.setattr(plaid_api, "enqueue_job", enqueue)
    result = await request(state, "POST", f"/plaid/connections/{connection.id}/sync")
    assert result.status_code == 409
    assert connection.error_code == "ITEM_LOGIN_REQUIRED"
    state.db.commit.assert_not_awaited()
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_mode_completion_retains_connection_and_queues_sync(boundary_app, monkeypatch):
    state = boundary_app
    connection = SimpleNamespace(id=uuid.uuid4(), household_id=state.home.id, status="error", error_code="ITEM_LOGIN_REQUIRED")
    state.db.scalar.return_value = connection
    enqueue = AsyncMock()
    monkeypatch.setattr(plaid_api, "enqueue_job", enqueue)
    result = await request(state, "POST", f"/plaid/connections/{connection.id}/updated")
    assert result.status_code == 202
    assert (connection.status, connection.error_code) == ("syncing", None)
    enqueue.assert_awaited_once_with("sync_plaid_item", str(connection.id))


@pytest.mark.asyncio
async def test_owner_can_remove_a_legacy_bank_connection_from_a_sandbox(boundary_app, monkeypatch):
    state = boundary_app
    state.home.is_sandbox = True
    connection = SimpleNamespace(id=uuid.uuid4(), institution_name="Synthetic bank")
    state.db.scalar.return_value = connection
    remove = AsyncMock()
    monkeypatch.setattr(plaid_api, "remove_connection", remove)
    result = await request(state, "DELETE", f"/plaid/connections/{connection.id}?force_local=true")
    assert result.status_code == 204
    remove.assert_awaited_once_with(state.db, connection, remove_remote=False)


@pytest.mark.asyncio
async def test_sandbox_cannot_disconnect_a_real_provider_item(boundary_app, monkeypatch):
    state = boundary_app
    state.home.is_sandbox = True
    connection = SimpleNamespace(id=uuid.uuid4(), institution_name="Synthetic bank")
    state.db.scalar.return_value = connection
    remove = AsyncMock()
    monkeypatch.setattr(plaid_api, "remove_connection", remove)
    result = await request(state, "DELETE", f"/plaid/connections/{connection.id}")
    assert result.status_code == 403
    remove.assert_not_awaited()
    state.db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_ledger_can_disconnect_a_provider_item(boundary_app, monkeypatch):
    state = boundary_app
    connection = SimpleNamespace(id=uuid.uuid4(), institution_name="Synthetic bank")
    state.db.scalar.return_value = connection
    remove = AsyncMock()
    monkeypatch.setattr(plaid_api, "remove_connection", remove)
    result = await request(state, "DELETE", f"/plaid/connections/{connection.id}")
    assert result.status_code == 204
    remove.assert_awaited_once_with(state.db, connection, remove_remote=True)


@pytest.mark.asyncio
async def test_disconnect_service_guards_sandbox_before_provider_access(monkeypatch):
    db = MagicMock()
    db.scalar = AsyncMock(return_value=True)
    connection = SimpleNamespace(id=uuid.uuid4(), household_id=uuid.uuid4())
    provider = MagicMock()
    monkeypatch.setattr(plaid_service, "plaid_client", provider)
    with pytest.raises(plaid_service.SandboxBankSyncDisabled):
        await plaid_service.remove_connection(db, connection)
    provider.assert_not_called()


@pytest.mark.asyncio
async def test_disconnect_service_allows_sandbox_local_cleanup(monkeypatch):
    db = MagicMock()
    db.scalar = AsyncMock(return_value=True)
    db.scalars = AsyncMock(return_value=SimpleNamespace(all=lambda: []))
    db.delete = AsyncMock()
    db.commit = AsyncMock()
    connection = SimpleNamespace(id=uuid.uuid4(), household_id=uuid.uuid4())
    provider = MagicMock()
    monkeypatch.setattr(plaid_service, "plaid_client", provider)
    await plaid_service.remove_connection(db, connection, remove_remote=False)
    provider.assert_not_called()
    db.delete.assert_awaited_once_with(connection)
    db.commit.assert_awaited_once()
