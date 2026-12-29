import uuid
import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException

from app.models import Budget, BudgetLine, BudgetMode, Category, Household, Transaction
from app.schemas import BudgetUpsert
from app.services.spending_scope import budget_month_of, is_spending


def budget_revision(budget: Budget | None, lines=()) -> str:
    """Compare the entire saved plan, including an explicitly absent plan."""
    if budget is None:
        return "absent"

    def saved_fields(item):
        return {
            column.name: (
                str(value.normalize()) if isinstance(value, Decimal) else value
            )
            for column in item.__table__.columns
            if column.name not in {"created_at", "updated_at"}
            for value in [getattr(item, column.name)]
        }

    state = {
        "budget": saved_fields(budget),
        "lines": [saved_fields(line) for line in sorted(lines, key=lambda line: str(line.category_id))],
    }
    return hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()


async def revision_for(db: AsyncSession, budget: Budget | None) -> str:
    lines = (
        (await db.scalars(select(BudgetLine).where(BudgetLine.budget_id == budget.id))).all()
        if budget is not None else ()
    )
    return budget_revision(budget, lines)


def month_start(value: date) -> date:
    return value.replace(day=1)


def previous_month(value: date) -> date:
    return (month_start(value) - timedelta(days=1)).replace(day=1)


def next_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


async def _rollover_amount(
    db: AsyncSession,
    household_id: uuid.UUID,
    category_id: uuid.UUID,
    month: date,
) -> Decimal:
    prior_budget = await db.scalar(
        select(Budget).where(
            Budget.household_id == household_id,
            Budget.month == previous_month(month),
        )
    )
    if not prior_budget:
        return Decimal("0")
    prior_line = await db.scalar(
        select(BudgetLine).where(
            BudgetLine.budget_id == prior_budget.id,
            BudgetLine.category_id == category_id,
            BudgetLine.rollover_enabled.is_(True),
        )
    )
    if not prior_line:
        return Decimal("0")

    spent = await db.scalar(
        select(func.coalesce(func.sum(func.abs(Transaction.amount)), 0))
        .outerjoin(
            Category,
            (Category.id == Transaction.category_id)
            & (Category.household_id == household_id),
        )
        .where(
            Transaction.household_id == household_id,
            Transaction.category_id == category_id,
            is_spending(household_id),
            cast(budget_month_of(category=Category), Date) == previous_month(month),
        )
    )
    return max(
        Decimal("0"),
        prior_line.planned_amount + prior_line.rollover_amount - Decimal(spent),
    )


async def upsert_budget(
    db: AsyncSession, household_id: uuid.UUID, payload: BudgetUpsert
) -> Budget:
    # Serialize budget creation and line replacement with organizer approval,
    # including the case where there is not yet a budget/line row to lock.
    # NO KEY UPDATE permits normal transaction saves to insert rows whose
    # household foreign key requires KEY SHARE, avoiding a reverse-lock cycle.
    await db.execute(
        select(Household.id).where(Household.id == household_id).with_for_update(key_share=True)
    )
    month = month_start(payload.month)
    budget = await db.scalar(
        select(Budget).where(
            Budget.household_id == household_id,
            Budget.month == month,
        ).with_for_update().execution_options(populate_existing=True)
    )
    existing = {
        line.category_id: line
        for line in (
            await db.scalars(
                select(BudgetLine).where(BudgetLine.budget_id == budget.id)
                .order_by(BudgetLine.id).with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
    } if budget is not None else {}
    if payload.expected_revision is not None and payload.expected_revision != budget_revision(budget, existing.values()):
        raise HTTPException(409, "This budget changed in another session. Review the saved plan before saving your edits.")
    if budget is None:
        budget = Budget(
            household_id=household_id, month=month,
            mode=BudgetMode.category, flex_amount=Decimal("0.00"),
        )
        db.add(budget)
        await db.flush()

    budget.expected_income = payload.expected_income
    budget.additional_income = payload.additional_income
    budget.additional_income_label = payload.additional_income_label
    budget.extra_paycheque = payload.extra_paycheque
    incoming_ids: set[uuid.UUID] = set()
    for item in payload.lines:
        incoming_ids.add(item.category_id)
        line = existing.get(item.category_id)
        if line is None:
            line = BudgetLine(
                budget_id=budget.id,
                category_id=item.category_id,
            )
            db.add(line)
        line.planned_amount = item.planned_amount
        line.rollover_enabled = item.rollover_enabled
        line.rollover_amount = (
            await _rollover_amount(db, household_id, item.category_id, month)
            if item.rollover_enabled
            else Decimal("0")
        )
        line.non_monthly_target = item.non_monthly_target
        line.non_monthly_due_date = item.non_monthly_due_date
        line.is_temporary = item.is_temporary
        line.known_cost = item.known_cost
        line.expected_date = item.expected_date
        line.notes = item.notes

    for category_id, line in existing.items():
        if category_id not in incoming_ids:
            await db.delete(line)
    await db.flush()
    return budget
