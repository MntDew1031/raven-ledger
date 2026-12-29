"""Bounded, read-only monthly scenario forecasting with source labels."""

import uuid
from datetime import date
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import Date, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Account,
    AccountKind,
    AccountType,
    Budget,
    BudgetLine,
    Category,
    Household,
    Transaction,
)
from app.schemas import BudgetForecastRequest
from app.services.budgets import next_month
from app.services.cards import statement_obligations
from app.services.clock import today_in
from app.services.income import adaptive_income_breakdown, month_breakdown
from app.services.obligations import month_summary
from app.services.spending_scope import budget_month_of, is_spending


def parse_month(value: str, field: str) -> date:
    try:
        parsed = date.fromisoformat(f"{value}-01")
    except ValueError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{field} must use YYYY-MM format",
        ) from None
    if parsed.strftime("%Y-%m") != value:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{field} must use YYYY-MM format",
        )
    return parsed


async def _budget_for_month(
    db: AsyncSession,
    household_id: uuid.UUID,
    month: date,
) -> tuple[Budget | None, bool]:
    exact = await db.scalar(
        select(Budget).where(
            Budget.household_id == household_id,
            Budget.month == month,
        )
    )
    if exact is not None:
        return exact, True
    latest = await db.scalar(
        select(Budget)
        .where(
            Budget.household_id == household_id,
            Budget.month < month,
        )
        .order_by(Budget.month.desc())
        .limit(1)
    )
    return latest, False


async def build(
    db: AsyncSession,
    household_id: uuid.UUID,
    payload: BudgetForecastRequest,
) -> dict:
    start = parse_month(payload.start_month, "start_month")
    account = await db.scalar(
        select(Account).where(
            Account.id == payload.starting_balance.account_id,
            Account.household_id == household_id,
            Account.is_hidden.is_(False),
        )
    )
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Starting account not found")
    if account.kind != AccountKind.asset:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Starting balance must use an asset account",
        )

    as_of = None
    completed_income = Decimal("0.00")
    completed_spending: dict[uuid.UUID | None, Decimal] = {}
    opening_card_reserve = Decimal("0.00")
    if payload.basis == "remaining_from_today":
        if account.type not in {AccountType.checking, AccountType.savings, AccountType.cash}:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "remaining_from_today needs a checking, savings or cash starting balance")
        household = await db.get(Household, household_id)
        as_of = today_in(household.timezone if household else None)
        if start != as_of.replace(day=1):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "remaining_from_today must start in the household's current month",
            )
        if payload.include_categories:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "remaining_from_today uses the whole household plan, including card reserves",
            )
        completed_spending = {
            category_id: Decimal(amount)
            for category_id, amount in (await db.execute(
                select(
                    Transaction.category_id,
                    func.sum(func.abs(Transaction.amount)),
                ).outerjoin(Category, Category.id == Transaction.category_id).where(
                    Transaction.household_id == household_id,
                    cast(budget_month_of(category=Category), Date) == start,
                    Transaction.posted_date <= as_of,
                    Transaction.pending.is_(False),
                    is_spending(household_id),
                ).group_by(Transaction.category_id)
            )).all()
        }
        cards = await statement_obligations(db, household_id, start, as_of)
        opening_card_reserve = Decimal(cards["balance_total"])

    included = set(payload.include_categories)
    if included:
        found = set(
            (
                await db.scalars(
                    select(Category.id).where(
                        Category.household_id == household_id,
                        Category.id.in_(included),
                    )
                )
            ).all()
        )
        if found != included:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "include_categories contains a category outside this household",
            )

    events: dict[date, list[dict]] = {}
    forecast_end = start
    for _ in range(payload.months):
        forecast_end = next_month(forecast_end)
    for item in payload.events:
        event_month = parse_month(item.month, "events.month")
        if item.occurs_on is not None and item.occurs_on.replace(day=1) != event_month:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "Scenario event date must be in its event month")
        if as_of is not None and event_month == start:
            if item.occurs_on is None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                    "Current-month scenario events need occurs_on for remaining_from_today")
            if item.occurs_on <= as_of:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                    "Scenario events must be after the recorded starting balance date")
        if not start <= event_month < forecast_end:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "Every scenario event must fall inside the forecast range",
            )
        events.setdefault(event_month, []).append(
            {
                "label": item.label,
                "amount": item.amount,
                "source": "user-provided scenario",
                **({"occurs_on": item.occurs_on} if item.occurs_on is not None else {}),
            }
        )

    running = Decimal(account.current_balance)
    rows = []
    lines_by_budget = {}
    month = start
    for _ in range(payload.months):
        budget, exact_budget = await _budget_for_month(db, household_id, month)
        breakdown = await month_breakdown(
            db,
            household_id,
            month,
            budget.extra_paycheque if exact_budget and budget else None,
        )
        uses_saved_recurring_income = (
            budget is not None
            and exact_budget
            and breakdown["exact"] is not True
        )
        recurring_income = (
            Decimal(budget.expected_income)
            if uses_saved_recurring_income
            else Decimal(breakdown["month_total"])
        )
        recurring_income_source = (
            "saved budget" if uses_saved_recurring_income else "estimated"
        )
        one_time_income = (
            Decimal(budget.additional_income or 0)
            if exact_budget and budget is not None
            else Decimal("0.00")
        )
        planned_income = recurring_income + one_time_income
        adaptive = await adaptive_income_breakdown(
            db, household_id, month, breakdown, one_time_income,
            **({"as_of_date": as_of} if as_of is not None else {}),
        )
        if as_of is not None and month == start:
            completed_income = Decimal(adaptive["actual_received_income"])
        recorded_income = Decimal(adaptive["actual_categorized_income"])
        adaptive_income = Decimal(adaptive["adaptive_income_adjustment"])
        expected_income = planned_income + adaptive_income
        income_sources = [recurring_income_source]
        if one_time_income > 0 and "saved budget" not in income_sources:
            income_sources.append("saved budget")
        if adaptive_income > 0:
            income_sources.append("recorded")
        income_source = " + ".join(income_sources)

        obligation_data = await month_summary(db, household_id, month)
        obligation_items = [
            item
            for item in obligation_data["items"]
            if not included or item["category_id"] in included
        ]
        obligation_due = sum(
            (Decimal(item["due_this_month"]) for item in obligation_items),
            Decimal("0.00"),
        )
        obligation_baseline_by_category: dict[uuid.UUID, Decimal] = {}
        for item in obligation_items:
            category_id = item["category_id"]
            if category_id is None:
                continue
            obligation_baseline_by_category[category_id] = (
                obligation_baseline_by_category.get(category_id, Decimal("0.00"))
                + Decimal(item["monthly_equivalent"])
            )

        discretionary = Decimal("0.00")
        plan_rows = []
        if budget is not None:
            # Unsaved future months reuse the same saved plan. Read its lines
            # once per request; temporary costs still use their destination month.
            if budget.id not in lines_by_budget:
                lines_by_budget[budget.id] = (
                    await db.scalars(
                        select(BudgetLine).where(BudgetLine.budget_id == budget.id)
                    )
                ).all()
            lines = lines_by_budget[budget.id]
            for line in lines:
                if included and line.category_id not in included:
                    continue
                # Temporary costs are selected by destination month below.
                # Looking only at the chosen budget would lose a line saved in
                # September for October when October has its own budget.
                if line.is_temporary:
                    continue
                # A planned obligation replaces only the matching portion of
                # a category line, not unrelated spending in that category.
                amount = max(
                    Decimal("0.00"),
                    Decimal(line.planned_amount)
                    - obligation_baseline_by_category.get(
                        line.category_id, Decimal("0.00")
                    ),
                )
                discretionary += amount
                plan_rows.append(
                    {
                        "category_id": line.category_id,
                        "amount": amount,
                        "temporary": line.is_temporary,
                    }
                )

        temporary_lines = (
            await db.scalars(
                select(BudgetLine)
                .join(Budget, Budget.id == BudgetLine.budget_id)
                .where(
                    Budget.household_id == household_id,
                    BudgetLine.is_temporary.is_(True),
                    or_(
                        (
                            (BudgetLine.expected_date >= month)
                            & (BudgetLine.expected_date < next_month(month))
                        ),
                        (
                            BudgetLine.expected_date.is_(None)
                            & (Budget.month == month)
                        ),
                    ),
                )
            )
        ).all()
        for line in temporary_lines:
            if included and line.category_id not in included:
                continue
            amount = Decimal(
                line.known_cost
                if line.known_cost is not None
                else line.planned_amount
            )
            discretionary += amount
            plan_rows.append(
                {
                    "category_id": line.category_id,
                    "amount": amount,
                    "temporary": True,
                }
            )

        scenario_events = events.get(month, [])
        event_total = sum(
            (Decimal(item["amount"]) for item in scenario_events),
            Decimal("0.00"),
        )
        remaining_income = expected_income
        remaining_spending = obligation_due + discretionary
        card_reserve = Decimal("0.00")
        if as_of is not None and month == start:
            remaining_income = max(Decimal("0.00"), expected_income - completed_income)
            planned_by_category: dict[uuid.UUID | None, Decimal] = {}
            for item in obligation_items:
                key = item["category_id"]
                planned_by_category[key] = planned_by_category.get(key, Decimal("0")) + Decimal(item["due_this_month"])
            for item in plan_rows:
                key = item["category_id"]
                planned_by_category[key] = planned_by_category.get(key, Decimal("0")) + Decimal(item["amount"])
            remaining_spending = sum(
                (max(Decimal("0"), amount - completed_spending.get(key, Decimal("0")))
                 for key, amount in planned_by_category.items()), Decimal("0.00"),
            )
            card_reserve = opening_card_reserve
        net = remaining_income - remaining_spending + event_total - card_reserve
        running += net
        rows.append(
            {
                "month": month,
                "expected_income": expected_income,
                "recurring_income": recurring_income,
                "one_time_income": one_time_income,
                "recorded_income": recorded_income,
                "recurring_obligations_due": obligation_due,
                "obligations": obligation_items,
                "one_time_events": scenario_events,
                "one_time_event_total": event_total,
                "planned_discretionary_spending": discretionary,
                "planned_categories": plan_rows,
                "net_contribution": net,
                "remaining_expected_income": remaining_income,
                "remaining_planned_spending": remaining_spending,
                "opening_card_reserve": card_reserve,
                "completed_income": completed_income if month == start and as_of is not None else Decimal("0"),
                "completed_budget_spending": sum(completed_spending.values()) if month == start and as_of is not None else Decimal("0"),
                "running_balance": running,
                "sources": {
                    "expected_income": income_source,
                    "recurring_income": recurring_income_source,
                    "one_time_income": (
                        "saved budget" if exact_budget else "estimated"
                    ),
                    "recorded_income": "recorded",
                    "recurring_obligations_due": "configured obligation",
                    "one_time_events": "user-provided scenario",
                    "planned_discretionary_spending": (
                        "saved budget" if exact_budget else "estimated"
                    ),
                    "net_contribution": "estimated",
                    "running_balance": "estimated",
                },
                "budget_month_used": budget.month if budget else None,
            }
        )
        month = next_month(month)

    return {
        "read_only": True,
        "basis": payload.basis,
        "as_of_date": as_of,
        "start_month": start,
        "months": payload.months,
        "starting_balance": {
            "account_id": account.id,
            "account_name": account.name,
            "amount": account.current_balance,
            "source": "recorded",
        },
        "included_categories": list(included),
        "rows": rows,
        "ending_balance": running,
        "basis_notice": (
            "Starts with the selected account's current recorded balance as of "
            f"{as_of}. Applies the whole household's remaining plan, not a reconciled "
            "bank-account cash flow. Completed posted income and completed effective-"
            "budget-month spending are removed from the first month's plan. All "
            "recorded credit-card balances are reserved once up front, including "
            "unbilled balances; they are not all necessarily due this month. "
            "Category overspending never reduces another category's remaining plan. "
            "Future income, balances and dates are estimates. Scenario events must "
            "represent additional future cash flows."
        ) if as_of is not None else (
            "The current recorded account balance is used as the scenario opening "
            "balance, then full monthly plans are applied. Already-posted activity "
            "is not deducted from those plans; this is not a remaining-cash "
            "projection. Future income "
            "and copied plans are estimates; scenario events are caller-provided."
        ),
    }
