"""Configured obligations and their exact due dates.

Detected recurring merchants are evidence about history. Planned obligations
are promises the household has explicitly entered, including ones that do not
start until a future month. Keeping the two models separate prevents a stale
merchant pattern from becoming a confident forecast.
"""

import calendar
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Account, Category, ObligationCadence, PlannedObligation
from app.services.budgets import month_start, next_month


MONTH_STEPS = {
    ObligationCadence.monthly: 1,
    ObligationCadence.bimonthly: 2,
    ObligationCadence.quarterly: 3,
    ObligationCadence.annual: 12,
}


def _add_months(value: date, months: int, *, anchor_day: int) -> date:
    index = value.year * 12 + value.month - 1 + months
    year, month_index = divmod(index, 12)
    month = month_index + 1
    day = min(anchor_day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def due_dates(
    obligation: PlannedObligation,
    start: date,
    end: date,
) -> list[date]:
    """Return configured due dates in the half-open range [start, end)."""

    lower = max(start, obligation.start_date, obligation.first_due_date)
    if (
        lower >= end
        or not obligation.is_active
        or (obligation.end_date is not None and lower > obligation.end_date)
    ):
        return []

    cadence = obligation.cadence
    first = obligation.first_due_date
    if cadence in {ObligationCadence.weekly, ObligationCadence.biweekly}:
        step = 7 if cadence == ObligationCadence.weekly else 14
        elapsed = (lower - first).days
        cursor = first if elapsed <= 0 else first + timedelta(days=((elapsed + step - 1) // step) * step)
        results = []
        while cursor < end and (
            obligation.end_date is None or cursor <= obligation.end_date
        ):
            if cursor >= lower:
                results.append(cursor)
            if (date.max - cursor).days < step:
                break
            cursor += timedelta(days=step)
        return results

    step_months = MONTH_STEPS[cadence]
    first_index = first.year * 12 + first.month - 1
    lower_index = lower.year * 12 + lower.month - 1
    elapsed_months = max(0, lower_index - first_index)
    jumps = (elapsed_months + step_months - 1) // step_months
    cursor = _add_months(first, jumps * step_months, anchor_day=first.day)
    results = []
    while cursor < end and (
        obligation.end_date is None or cursor <= obligation.end_date
    ):
        if cursor >= lower:
            results.append(cursor)
        if cursor.year * 12 + cursor.month - 1 + step_months > 9999 * 12 + 11:
            break
        cursor = _add_months(cursor, step_months, anchor_day=first.day)
    return results


def monthly_equivalent(obligation: PlannedObligation) -> Decimal:
    multipliers = {
        ObligationCadence.weekly: Decimal(52) / Decimal(12),
        ObligationCadence.biweekly: Decimal(26) / Decimal(12),
        ObligationCadence.monthly: Decimal(1),
        ObligationCadence.bimonthly: Decimal(1) / Decimal(2),
        ObligationCadence.quarterly: Decimal(1) / Decimal(3),
        ObligationCadence.annual: Decimal(1) / Decimal(12),
    }
    return (Decimal(obligation.amount) * multipliers[obligation.cadence]).quantize(
        Decimal("0.01")
    )


async def month_summary(
    db: AsyncSession,
    household_id: uuid.UUID,
    month: date,
) -> dict:
    first = month_start(month)
    following = next_month(first)
    rows = (
        await db.execute(
            select(PlannedObligation, Category.name, Account.name)
            .outerjoin(Category, Category.id == PlannedObligation.category_id)
            .outerjoin(Account, Account.id == PlannedObligation.account_id)
            .where(
                PlannedObligation.household_id == household_id,
                PlannedObligation.is_active.is_(True),
            )
            .order_by(PlannedObligation.first_due_date, PlannedObligation.name)
        )
    ).all()

    items = []
    due_total = Decimal("0.00")
    future_total = Decimal("0.00")
    baseline_total = Decimal("0.00")
    for obligation, category_name, account_name in rows:
        dates = due_dates(obligation, first, following)
        amount_due = Decimal(obligation.amount) * len(dates)
        due_total += amount_due
        baseline_amount = (
            monthly_equivalent(obligation)
            if obligation.end_date is None or obligation.end_date >= first
            else Decimal("0.00")
        )
        baseline_total += baseline_amount
        # Every supported cadence recurs within a year. A bounded lookup keeps
        # weekly obligations from materialising centuries of dates merely to
        # find the next one.
        search_end = following + timedelta(days=401)
        future_dates = due_dates(obligation, following, search_end)
        next_due = future_dates[0] if future_dates else None
        is_future = not dates and next_due is not None and next_due >= following
        if is_future:
            future_total += Decimal(obligation.amount)
        items.append(
            {
                "id": obligation.id,
                "name": obligation.name,
                "amount": obligation.amount,
                "cadence": obligation.cadence,
                "start_date": obligation.start_date,
                "first_due_date": obligation.first_due_date,
                "end_date": obligation.end_date,
                "category_id": obligation.category_id,
                "category_name": category_name,
                "account_id": obligation.account_id,
                "account_name": account_name,
                "due_dates": dates,
                "due_this_month": amount_due,
                "monthly_equivalent": baseline_amount,
                "next_due": next_due,
                "is_future": is_future,
                "source": "configured_obligation",
            }
        )

    return {
        "items": items,
        "due_this_month": due_total,
        "future_recurring_obligations": future_total,
        "baseline_monthly_obligations": baseline_total,
        "basis": "configured_obligations",
    }
