"""Storage and authentication for a phone's household-bound credentials."""

import hashlib
import hmac
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    DevicePairingCode,
    DeviceRefreshToken,
    DeviceSession,
    Household,
    HouseholdMember,
    User,
)
from app.security import (
    DEVICE_ACCESS_PREFIX,
    DEVICE_REFRESH_PREFIX,
    AuthContext,
    new_token,
    settings,
    token_hash,
)

ACCESS_LIFETIME = timedelta(minutes=10)
IDLE_LIFETIME = timedelta(days=7)
ABSOLUTE_LIFETIME = timedelta(days=30)
PAIRING_LIFETIME = timedelta(minutes=10)
MAX_PAIRING_ATTEMPTS = 5


def pairing_hash(user_id: uuid.UUID, code: str) -> str:
    # A six-digit code can be brute-forced offline unless the hash is keyed.
    return hmac.new(
        settings.secret_key.encode(),
        f"raven:device-pairing:{user_id}:{code}".encode(),
        hashlib.sha256,
    ).hexdigest()


def invalid_device() -> HTTPException:
    return HTTPException(401, "Phone session is invalid or expired")


def device_is_active(device: DeviceSession, now: datetime) -> bool:
    return now < device.expires_at and now < device.last_used_at + IDLE_LIFETIME


async def lock_user(db: AsyncSession, user_id: uuid.UUID) -> None:
    # PostgreSQL FOR NO KEY UPDATE serializes login and revocation while permitting audit FKs.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))


async def device_member(db: AsyncSession, user_id: uuid.UUID, household_id: uuid.UUID):
    return await db.scalar(
        select(HouseholdMember)
        .join(Household, Household.id == HouseholdMember.household_id)
        .where(
            HouseholdMember.user_id == user_id,
            HouseholdMember.household_id == household_id,
            Household.is_sandbox.is_(False),
        )
    )


async def issue_tokens(db: AsyncSession, device: DeviceSession, now: datetime) -> dict:
    access = DEVICE_ACCESS_PREFIX + new_token()
    refresh = DEVICE_REFRESH_PREFIX + new_token()
    device.access_hash = token_hash(access)
    device.access_expires_at = min(now + ACCESS_LIFETIME, device.expires_at)
    device.last_used_at = now
    await db.flush()
    db.add(DeviceRefreshToken(token_hash=token_hash(refresh), device_id=device.id))
    return {
        "device_id": device.id,
        "access_token": access,
        "refresh_token": refresh,
        "access_expires_at": device.access_expires_at,
    }


async def revoke_user_devices(db: AsyncSession, user_id: uuid.UUID) -> int:
    # Pairing, login, and global revocation share the same user-row lock.
    await lock_user(db, user_id)
    await db.execute(delete(DevicePairingCode).where(DevicePairingCode.user_id == user_id))
    result = await db.execute(delete(DeviceSession).where(DeviceSession.user_id == user_id))
    return result.rowcount


async def authenticate_device(db: AsyncSession, presented: str) -> AuthContext:
    digest = token_hash(presented)
    device = await db.scalar(select(DeviceSession).where(DeviceSession.access_hash == digest))
    now = datetime.now(timezone.utc)
    if device is None or now >= device.access_expires_at or not device_is_active(device, now):
        raise invalid_device()

    user = await db.get(User, device.user_id)
    member = await device_member(db, device.user_id, device.household_id)
    if user is None or not user.is_active or member is None:
        raise invalid_device()

    # Persist activity without updating the same row for every parallel read.
    if now - device.last_used_at >= timedelta(minutes=1):
        await db.execute(
            update(DeviceSession)
            .where(
                DeviceSession.id == device.id,
                DeviceSession.access_hash == digest,
                DeviceSession.last_used_at < now,
            )
            .values(last_used_at=now)
        )
        await db.commit()
    return AuthContext(
        user=user,
        household_id=device.household_id,
        role=member.role.value,
        session_id=f"phone:{device.id}",
        device_id=device.id,
    )
