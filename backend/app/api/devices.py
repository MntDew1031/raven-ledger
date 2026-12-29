"""Pair phones from web sessions and manage phone credentials."""

import secrets
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import DevicePairingCode, DeviceRefreshToken, DeviceSession, User
from app.security import (
    DEVICE_REFRESH_PREFIX,
    SESSION_COOKIE,
    AuthContext,
    authorization_bearer,
    client_ip,
    current_auth,
    enforce_rate_limit,
    hash_password,
    new_token,
    token_hash,
    verify_password,
    verify_user_mfa,
)
from app.services.device_sessions import (
    ABSOLUTE_LIFETIME,
    IDLE_LIFETIME,
    MAX_PAIRING_ATTEMPTS,
    PAIRING_LIFETIME,
    device_is_active,
    device_member,
    invalid_device,
    issue_tokens,
    lock_user,
    pairing_hash,
)
from app.services.security_audit import identifier_fingerprint, record_security_event


class PrivateInputRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                # FastAPI's default detail can echo malformed passwords and codes.
                raise HTTPException(422, "Invalid phone request") from None

        return handle


router = APIRouter(tags=["phone sessions"], route_class=PrivateInputRoute)
DUMMY_PASSWORD_HASH = hash_password(new_token())


class DeviceLogin(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256, repr=False)
    pairing_code: str = Field(pattern=r"^[0-9]{6}$", repr=False)
    device_name: str = Field(min_length=1, max_length=80)
    mfa_code: str | None = Field(default=None, max_length=32, repr=False)


class PairingResponse(BaseModel):
    code: str
    expires_at: datetime


class DeviceInfo(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    last_used_at: datetime
    # The signed-in app's own link, so it can offer Sign out instead of Revoke.
    current: bool = False


class DeviceTokens(BaseModel):
    device_id: uuid.UUID
    access_token: str
    refresh_token: str
    access_expires_at: datetime


def person_session(auth: AuthContext = Depends(current_auth)) -> AuthContext:
    """A browser or a signed-in app; never a tool's API key.

    An app may list, pair and revoke device links. Pairing stays safe from an
    app because the new device still needs the account password, two-step code
    and this one-time code; a stolen app session alone cannot add a device.
    """
    if auth.via_api_key:
        raise HTTPException(403, "A signed-in person is required")
    return auth


@router.post("/profile/devices/pairing-code", response_model=PairingResponse)
async def create_pairing_code(
    request: Request,
    auth: AuthContext = Depends(person_session),
    db: AsyncSession = Depends(get_db),
):
    await enforce_rate_limit("phone-pairing", str(auth.user.id), limit=5, window_seconds=600)
    await lock_user(db, auth.user.id)
    if await device_member(db, auth.user.id, auth.household_id) is None:
        raise HTTPException(403, "Open your household ledger to pair a phone")
    now = datetime.now(timezone.utc)
    previous = await db.get(DevicePairingCode, auth.user.id)
    code = f"{secrets.randbelow(1_000_000):06d}"
    digest = pairing_hash(auth.user.id, code)
    while previous and secrets.compare_digest(previous.code_hash, digest):
        code = f"{secrets.randbelow(1_000_000):06d}"
        digest = pairing_hash(auth.user.id, code)
    expires = now + PAIRING_LIFETIME
    if previous is None:
        previous = DevicePairingCode(user_id=auth.user.id)
        db.add(previous)
    previous.household_id = auth.household_id
    previous.code_hash = digest
    previous.expires_at = expires
    previous.attempts = 0
    # Expired devices can never be used, and their refresh history can be removed.
    await db.execute(
        delete(DeviceSession).where(
            DeviceSession.user_id == auth.user.id,
            or_(DeviceSession.expires_at <= now, DeviceSession.last_used_at <= now - IDLE_LIFETIME),
        )
    )
    await record_security_event(
        db,
        "auth.phone_pairing_created",
        request=request,
        user_id=auth.user.id,
        household_id=auth.household_id,
    )
    await db.commit()
    return PairingResponse(code=code, expires_at=expires)


@router.post("/auth/device-login", response_model=DeviceTokens)
async def device_login(
    payload: DeviceLogin,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    if SESSION_COOKIE in request.cookies:
        raise HTTPException(403, "Phone sign-in requires a request without browser cookies")
    email = str(payload.email).strip().lower()
    await enforce_rate_limit("phone-login-ip", client_ip(request), limit=30, window_seconds=900)
    await enforce_rate_limit("phone-login-account", email, limit=10, window_seconds=900)
    user = await db.scalar(select(User).where(User.email == email).with_for_update(key_share=True))
    password_ok = await run_in_threadpool(
        verify_password,
        payload.password,
        user.password_hash if user else DUMMY_PASSWORD_HASH,
    )
    now = datetime.now(timezone.utc)
    pairing = await db.get(DevicePairingCode, user.id) if user else None
    active_pairing = pairing is not None and now < pairing.expires_at
    paired = active_pairing and secrets.compare_digest(
        pairing.code_hash, pairing_hash(user.id, payload.pairing_code)
    )
    eligible = bool(
        user
        and user.is_active
        and password_ok
        and paired
        and await device_member(
            db,
            user.id,
            pairing.household_id,
        )
    )
    recovery_used = False
    if eligible and user.mfa_enabled_at:
        if not payload.mfa_code:
            # Reveal the challenge only after password and browser pairing both pass.
            raise HTTPException(428, "Two-step code required")
        eligible, recovery_used = verify_user_mfa(user, payload.mfa_code)
        eligible = eligible and bool(user.mfa_secret_encrypted)

    if not eligible:
        if active_pairing:
            pairing.attempts += 1
            if pairing.attempts >= MAX_PAIRING_ATTEMPTS:
                await db.delete(pairing)
        await record_security_event(
            db,
            "auth.phone_login",
            request=request,
            success=False,
            user_id=user.id if user else None,
            details={"identifier": identifier_fingerprint(email)},
        )
        await db.commit()
        raise HTTPException(401, "Invalid credentials")

    device = DeviceSession(
        id=uuid.uuid4(),
        user_id=user.id,
        household_id=pairing.household_id,
        name=payload.device_name.strip() or "iPhone",
        created_at=now,
        expires_at=now + ABSOLUTE_LIFETIME,
    )
    await db.delete(pairing)
    db.add(device)
    tokens = await issue_tokens(db, device, now)
    await record_security_event(
        db,
        "auth.phone_login",
        request=request,
        user_id=user.id,
        household_id=device.household_id,
        details={"device": device.id, "recovery_code_used": recovery_used},
    )
    await db.commit()
    return tokens


@router.post("/auth/device-refresh", response_model=DeviceTokens)
async def refresh_device(request: Request, db: AsyncSession = Depends(get_db)):
    presented = authorization_bearer(request)
    if (
        SESSION_COOKIE in request.cookies
        or not presented
        or not presented.startswith(DEVICE_REFRESH_PREFIX)
    ):
        raise invalid_device()
    digest = token_hash(presented)
    device_id = await db.scalar(
        select(DeviceRefreshToken.device_id).where(
            DeviceRefreshToken.token_hash == digest,
        )
    )
    if device_id is None:
        raise invalid_device()
    device = await db.get(DeviceSession, device_id, with_for_update=True)
    if device is None:
        raise invalid_device()
    refresh = await db.get(DeviceRefreshToken, digest)
    if refresh is None:
        raise invalid_device()
    now = datetime.now(timezone.utc)
    if refresh.rotated_at is not None:
        await record_security_event(
            db,
            "auth.phone_refresh_reuse",
            request=request,
            success=False,
            user_id=device.user_id,
            household_id=device.household_id,
            details={"device": device.id},
        )
        await db.delete(device)
        await db.commit()
        raise invalid_device()
    user = await db.get(User, device.user_id)
    if (
        not device_is_active(device, now)
        or not user
        or not user.is_active
        or await device_member(db, device.user_id, device.household_id) is None
    ):
        raise invalid_device()
    refresh.rotated_at = now
    tokens = await issue_tokens(db, device, now)
    await db.commit()
    return tokens


@router.get("/profile/devices", response_model=list[DeviceInfo])
async def list_devices(
    auth: AuthContext = Depends(person_session),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    rows = (
        await db.scalars(
            select(DeviceSession)
            .where(
                DeviceSession.user_id == auth.user.id,
                DeviceSession.expires_at > now,
                DeviceSession.last_used_at > now - IDLE_LIFETIME,
            )
            .order_by(DeviceSession.last_used_at.desc())
        )
    ).all()
    return [
        DeviceInfo(
            id=row.id, name=row.name, created_at=row.created_at,
            last_used_at=row.last_used_at, current=row.id == auth.device_id,
        )
        for row in rows
    ]


async def revoke_device(
    db: AsyncSession, request: Request, auth: AuthContext, device_id: uuid.UUID
):
    result = await db.execute(
        delete(DeviceSession)
        .where(DeviceSession.id == device_id, DeviceSession.user_id == auth.user.id)
        .returning(DeviceSession.household_id)
    )
    household_id = result.scalar_one_or_none()
    if household_id is None:
        raise HTTPException(404, "Phone session not found")
    await record_security_event(
        db,
        "auth.phone_revoked",
        request=request,
        user_id=auth.user.id,
        household_id=household_id,
        details={"device": device_id},
    )
    await db.commit()


@router.delete("/profile/devices/{device_id}", status_code=204)
async def revoke_device_from_web(
    device_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(person_session),
    db: AsyncSession = Depends(get_db),
):
    await revoke_device(db, request, auth, device_id)


@router.post("/auth/device-logout", status_code=204)
async def device_logout(
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    if auth.device_id is None:
        raise HTTPException(403, "A phone session is required")
    await revoke_device(db, request, auth, auth.device_id)
