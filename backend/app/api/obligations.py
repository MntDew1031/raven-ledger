"""Explicit planned obligations, never inferred transaction patterns."""

import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Account, Category, PlannedObligation
from app.schemas import (
    PlannedObligationCreate,
    PlannedObligationResponse,
    PlannedObligationUpdate,
)
from app.security import AuthContext, current_auth
from app.services.obligations import month_summary
from app.services.security_audit import record_security_event

router = APIRouter(prefix="/obligations", tags=["obligations"])


def _require_editor(auth: AuthContext) -> None:
    if auth.role == "viewer":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "View-only household members cannot change obligations",
        )


async def _validate_links(
    db: AsyncSession,
    household_id: uuid.UUID,
    *,
    category_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
) -> None:
    if category_id is not None:
        found = await db.scalar(
            select(Category.id).where(
                Category.id == category_id,
                Category.household_id == household_id,
            )
        )
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    if account_id is not None:
        found = await db.scalar(
            select(Account.id).where(
                Account.id == account_id,
                Account.household_id == household_id,
                Account.is_hidden.is_(False),
            )
        )
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found")


async def _render(db: AsyncSession, item: PlannedObligation) -> PlannedObligationResponse:
    category_name = (
        await db.scalar(select(Category.name).where(Category.id == item.category_id))
        if item.category_id
        else None
    )
    account_name = (
        await db.scalar(select(Account.name).where(Account.id == item.account_id))
        if item.account_id
        else None
    )
    return PlannedObligationResponse.model_validate(
        {
            **{field: getattr(item, field) for field in PlannedObligationCreate.model_fields},
            "id": item.id,
            "category_name": category_name,
            "account_name": account_name,
        }
    )


@router.get("", response_model=list[PlannedObligationResponse])
async def list_obligations(
    include_inactive: bool = False,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    query = select(PlannedObligation).where(
        PlannedObligation.household_id == auth.household_id
    )
    if not include_inactive:
        query = query.where(PlannedObligation.is_active.is_(True))
    items = (
        await db.scalars(query.order_by(PlannedObligation.first_due_date, PlannedObligation.name))
    ).all()
    return [await _render(db, item) for item in items]


@router.get("/month/{month}")
async def obligations_for_month(
    month: date,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    return await month_summary(db, auth.household_id, month)


@router.post("", response_model=PlannedObligationResponse, status_code=201)
async def create_obligation(
    payload: PlannedObligationCreate,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    _require_editor(auth)
    await _validate_links(
        db,
        auth.household_id,
        category_id=payload.category_id,
        account_id=payload.account_id,
    )
    item = PlannedObligation(household_id=auth.household_id, **payload.model_dump())
    db.add(item)
    await db.flush()
    await record_security_event(
        db,
        "finance.obligation_created",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={"obligation_id": item.id},
    )
    await db.commit()
    await db.refresh(item)
    return await _render(db, item)


@router.patch("/{obligation_id}", response_model=PlannedObligationResponse)
async def update_obligation(
    obligation_id: uuid.UUID,
    payload: PlannedObligationUpdate,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    _require_editor(auth)
    item = await db.scalar(
        select(PlannedObligation).where(
            PlannedObligation.id == obligation_id,
            PlannedObligation.household_id == auth.household_id,
        )
    )
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Obligation not found")
    changes = payload.model_dump(exclude_unset=True)
    category_id = changes.get("category_id", item.category_id)
    account_id = changes.get("account_id", item.account_id)
    await _validate_links(
        db,
        auth.household_id,
        category_id=category_id,
        account_id=account_id,
    )
    start_date = changes.get("start_date", item.start_date)
    first_due_date = changes.get("first_due_date", item.first_due_date)
    end_date = changes.get("end_date", item.end_date)
    if first_due_date < start_date:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "first_due_date must be on or after start_date",
        )
    if end_date is not None and end_date < first_due_date:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "end_date must be on or after first_due_date",
        )
    for field, value in changes.items():
        setattr(item, field, value)
    await record_security_event(
        db,
        "finance.obligation_updated",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={"obligation_id": item.id, "fields": ",".join(sorted(changes))},
    )
    await db.commit()
    await db.refresh(item)
    return await _render(db, item)
