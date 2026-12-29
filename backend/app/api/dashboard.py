from datetime import date

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Household, NetWorthSnapshot
from app.schemas import DashboardSummary
from app.security import AuthContext, current_auth
from app.services.clock import today_in
from app.services.net_worth_change import build as build_net_worth_change
from app.services.reporting import dashboard_summary

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/summary", response_model=DashboardSummary)
async def summary(
    month: date | None = None,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    `month` defaults to the household's current month.

    It must not be a function default: Python evaluates those once at import,
    which would freeze the dashboard to whenever the container happened to
    start.
    """
    household = await db.get(Household, auth.household_id)
    effective = month or today_in(household.timezone if household else None)
    result = await dashboard_summary(db, auth.household_id, effective)
    return result.model_copy(update={
        "as_of_date": today_in(household.timezone if household else None),
    })


@router.get("/net-worth")
async def net_worth_history(
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    # Select the newest retained window first. Limiting an ascending query
    # returns the household's oldest history forever once it passes 730 rows.
    # Reverse the bounded result so charts still receive chronological data.
    newest_first = (
        await db.scalars(
            select(NetWorthSnapshot)
            .where(NetWorthSnapshot.household_id == auth.household_id)
            .order_by(NetWorthSnapshot.snapshot_date.desc())
            .limit(730)
        )
    ).all()
    return list(reversed(newest_first))


@router.get("/net-worth/change")
async def net_worth_change(
    start: date | None = None,
    end: date | None = None,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Explain recognition separately from balance movement when evidence exists."""

    if start is not None and end is not None and start > end:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "start must be on or before end",
        )
    return await build_net_worth_change(
        db,
        auth.household_id,
        start=start,
        end=end,
    )
