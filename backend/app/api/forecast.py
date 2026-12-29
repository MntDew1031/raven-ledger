"""Safe to spend, and the next sixty days."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Household
from app.schemas import BudgetForecastRequest
from app.security import AuthContext, current_auth
from app.services import forecast
from app.services.budget_forecast import build as build_budget_forecast
from app.services.clock import today_in

router = APIRouter(prefix="/forecast", tags=["forecast"])


@router.get("")
async def read_forecast(
    days: int = Query(default=forecast.FORECAST_DAYS, ge=7, le=180),
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    Cash on hand walked forward against known paydays and known bills.

    Answers the two questions a monthly budget cannot: what is safe to spend
    before the next money arrives, and how low does the balance get.
    """
    household = await db.get(Household, auth.household_id)
    return await forecast.build(
        db, auth.household_id,
        today_in(household.timezone if household else None), days=days,
    )


@router.post("/budget")
async def forecast_budget(
    payload: BudgetForecastRequest,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Evaluate a bounded monthly scenario without saving or changing it."""

    return await build_budget_forecast(db, auth.household_id, payload)
