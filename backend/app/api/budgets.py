from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import (
    Budget,
    BudgetLine,
    BudgetMode,
    Category,
    CategoryGroup,
    Household,
    Transaction,
)
from app.schemas import BudgetUpsert
from app.security import AuthContext, current_auth
from app.services.budgets import budget_revision, month_start, revision_for, upsert_budget
from app.services.cards import statement_obligations
from app.services.clock import today_in
from app.services.income import (
    adaptive_income_breakdown,
    adaptive_income_components,
    month_breakdown,
)
from app.services.obligations import month_summary as obligation_month_summary
from app.services.security_audit import record_security_event
from app.services.spending_scope import budget_month_of, is_spending

router = APIRouter(prefix="/budgets", tags=["budgets"])


def _require_editor(auth: AuthContext) -> None:
    if auth.role == "viewer":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "View-only household members cannot change budgets",
        )


def budget_income_fields(
    income: dict,
    saved_expected_income: Decimal | None = None,
    actual_categorized_income: Decimal = Decimal("0.00"),
    one_time_income: Decimal = Decimal("0.00"),
    one_time_income_label: str | None = None,
    adaptive_breakdown: dict | None = None,
) -> dict:
    """Keep recurring plans stable while letting completed income raise them."""

    exact = income["exact"] is True
    if exact:
        baseline = income["month_total"]
        source = "counted_paydays"
    elif saved_expected_income is not None:
        baseline = saved_expected_income
        source = "saved_budget_estimate"
    else:
        baseline = income["month_total"]
        source = "annualized_estimate"
    recurring = Decimal(baseline)
    one_time = Decimal(one_time_income or 0)
    planned_floor = recurring + one_time
    if adaptive_breakdown is None:
        adaptive_breakdown = {
            **adaptive_income_components(
                paycheck_overage=Decimal("0.00"),
                unmatched_categorized_income=Decimal(actual_categorized_income or 0),
                unmapped_recurring_income=recurring,
                one_time_income=one_time,
            ),
            "actual_categorized_income": Decimal(actual_categorized_income or 0),
            "matched_paycheck_income": Decimal("0.00"),
            "unmatched_categorized_income": Decimal(actual_categorized_income or 0),
            "mapped_income_source_count": 0,
            "matched_paycheck_transaction_count": 0,
        }
    actual = Decimal(adaptive_breakdown["actual_categorized_income"])
    adaptive = Decimal(adaptive_breakdown["adaptive_income_adjustment"])
    month_expected = planned_floor + adaptive
    if one_time > 0:
        source = f"{source}_plus_one_time_income"
    if adaptive > 0:
        source = f"{source}_plus_actual_income"
    return {
        "recurring_month_income": recurring,
        "one_time_income": one_time,
        "one_time_income_label": one_time_income_label,
        "baseline_month_expected_income": planned_floor,
        "actual_categorized_income": actual,
        "adaptive_income_adjustment": adaptive,
        "paycheck_overage": adaptive_breakdown["paycheck_overage"],
        "other_categorized_income": adaptive_breakdown["other_categorized_income"],
        "unmapped_recurring_income_floor": adaptive_breakdown[
            "unmapped_recurring_income_floor"
        ],
        "matched_paycheck_income": adaptive_breakdown["matched_paycheck_income"],
        "unmatched_categorized_income": adaptive_breakdown[
            "unmatched_categorized_income"
        ],
        "mapped_income_source_count": adaptive_breakdown[
            "mapped_income_source_count"
        ],
        "matched_paycheck_transaction_count": adaptive_breakdown[
            "matched_paycheck_transaction_count"
        ],
        "month_expected_income": month_expected,
        "annualized_monthly_average": income["average_total"],
        "saved_income_estimate": saved_expected_income,
        "month_expected_income_is_exact": exact,
        "month_expected_income_source": source,
    }


async def _month_context(
    db: AsyncSession,
    household_id,
    month: date,
    override,
    saved_expected_income: Decimal | None = None,
    one_time_income: Decimal = Decimal("0.00"),
    one_time_income_label: str | None = None,
):
    """
    The two things a budget month needs that are not stored on it.

    Both are computed rather than saved, for the same reason: a stored copy of
    a derived figure is a second source of truth that starts drifting the day
    somebody edits a pay date or a transaction.
    """
    household = await db.get(Household, household_id)
    today = today_in(household.timezone if household else None)
    income = await month_breakdown(db, household_id, month, override)
    adaptive = await adaptive_income_breakdown(
        db, household_id, month, income, one_time_income
    )
    return {
        "income": income,
        **budget_income_fields(
            income,
            saved_expected_income,
            adaptive["actual_categorized_income"],
            one_time_income,
            one_time_income_label,
            adaptive,
        ),
        "cards": await statement_obligations(db, household_id, month, today),
        "obligations": await obligation_month_summary(db, household_id, month),
    }


@router.get("/{month}")
async def get_budget(
    month: date,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    first = month_start(month)
    budget = await db.scalar(
        select(Budget).where(
            Budget.household_id == auth.household_id,
            Budget.month == first,
        )
    )
    if not budget:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Budget not found")
    line_rows = (await db.execute(
        select(
            BudgetLine,
            Category.name.label("category_name"),
            CategoryGroup.id.label("category_group_id"),
            CategoryGroup.name.label("category_group_name"),
        )
        .join(Category, Category.id == BudgetLine.category_id)
        .join(CategoryGroup, CategoryGroup.id == Category.group_id)
        .where(BudgetLine.budget_id == budget.id)
    )).all()
    revision = budget_revision(budget, [row[0] for row in line_rows])
    lines = [
        {
            "id": line.id,
            "category_id": line.category_id,
            "category_name": category_name,
            "category_group_id": category_group_id,
            "category_group_name": category_group_name,
            "planned_amount": line.planned_amount,
            "rollover_enabled": line.rollover_enabled,
            "rollover_amount": line.rollover_amount,
            "non_monthly_target": line.non_monthly_target,
            "non_monthly_due_date": line.non_monthly_due_date,
            "is_temporary": line.is_temporary,
            "known_cost": line.known_cost,
            "expected_date": line.expected_date,
            "notes": line.notes,
        }
        for line, category_name, category_group_id, category_group_name in line_rows
    ]
    context = await _month_context(
        db,
        auth.household_id,
        first,
        budget.extra_paycheque,
        budget.expected_income,
        budget.additional_income,
        budget.additional_income_label,
    )
    return {
        "id": budget.id,
        "revision": revision,
        "month": budget.month,
        "mode": BudgetMode.category,
        # Kept for older web clients. Agent-facing clients should use the
        # explicit fields from `budget_income_fields` below.
        "expected_income": budget.expected_income,
        "additional_income": budget.additional_income,
        "additional_income_label": budget.additional_income_label,
        "flex_amount": Decimal("0.00"),
        "extra_paycheque": budget.extra_paycheque,
        "lines": lines,
        **context,
    }


@router.get("/{month}/status")
async def get_budget_status(
    month: date,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Return a normalized, explicitly labeled budget-versus-actual view."""

    first = month_start(month)
    budget = await db.scalar(
        select(Budget).where(
            Budget.household_id == auth.household_id,
            Budget.month == first,
        )
    )
    context = await _month_context(
        db,
        auth.household_id,
        first,
        budget.extra_paycheque if budget else None,
        budget.expected_income if budget else None,
        budget.additional_income if budget else Decimal("0.00"),
        budget.additional_income_label if budget else None,
    )

    categories = (
        await db.execute(
            select(Category, CategoryGroup)
            .join(CategoryGroup, CategoryGroup.id == Category.group_id)
            .where(
                Category.household_id == auth.household_id,
                CategoryGroup.is_income.is_(False),
                Category.excluded_from_budget.is_(False),
            )
            .order_by(CategoryGroup.sort_order, Category.name)
        )
    ).all()
    line_by_category = {}
    if budget:
        lines = (
            await db.scalars(select(BudgetLine).where(BudgetLine.budget_id == budget.id))
        ).all()
        line_by_category = {line.category_id: line for line in lines}

    effective = budget_month_of(category=Category)
    actual_rows = await db.execute(
        select(
            Transaction.category_id,
            func.coalesce(func.sum(func.abs(Transaction.amount)), 0).label("actual"),
        )
        .outerjoin(
            Category,
            and_(
                Category.id == Transaction.category_id,
                Category.household_id == auth.household_id,
            ),
        )
        .where(
            Transaction.household_id == auth.household_id,
            effective == first,
            is_spending(auth.household_id),
        )
        .group_by(Transaction.category_id)
    )
    actual_by_category = {category_id: Decimal(actual or 0) for category_id, actual in actual_rows}
    uncategorized_actual = actual_by_category.pop(None, Decimal("0.00"))

    rows = []
    for category, group in categories:
        line = line_by_category.get(category.id)
        planned = Decimal(line.planned_amount if line else 0)
        rollover = Decimal(line.rollover_amount if line else 0)
        available = planned + rollover
        actual = actual_by_category.get(category.id, Decimal("0.00"))
        remaining = available - actual
        if category.is_archived and not line and actual == 0:
            continue
        rows.append(
            {
                "category_id": category.id,
                "category_name": category.name,
                "category_group_id": group.id,
                "category_group_name": group.name,
                "planned": planned,
                "rollover": rollover,
                "available": available,
                "actual": actual,
                "remaining": remaining,
                "over_by": max(Decimal("0.00"), -remaining),
                "effective_budget_month": first,
                "is_complete_for_month": False,
            }
        )

    household = await db.get(Household, auth.household_id)
    current_month = today_in(household.timezone if household else None).replace(day=1)
    is_complete = first < current_month
    for row in rows:
        row["is_complete_for_month"] = is_complete

    category_planned = sum((row["planned"] for row in rows), Decimal("0.00"))
    rollover = sum((row["rollover"] for row in rows), Decimal("0.00"))
    actual = sum((row["actual"] for row in rows), uncategorized_actual)
    overspent = sum((row["over_by"] for row in rows), uncategorized_actual)
    plan_target = category_planned
    available = category_planned + rollover
    adaptive_income = Decimal(context["month_expected_income"])

    return {
        "saved": budget is not None,
        "revision": await revision_for(db, budget),
        "budget_id": budget.id if budget else None,
        "month": first,
        "mode": BudgetMode.category,
        "is_complete_for_month": is_complete,
        "basis": {
            "actual": "effective_budget_month",
            "actual_income": "posted_date_settled_categorized_income",
            "planned": "saved_budget" if budget else "no_saved_budget",
            "projected_left_over": ("adaptive_expected_income_minus_plan_minus_overspending"),
        },
        "income": {
            "recurring_month_income": context["recurring_month_income"],
            "one_time_income": context["one_time_income"],
            "one_time_income_label": context["one_time_income_label"],
            "actual_categorized_income": context["actual_categorized_income"],
            "adaptive_income_adjustment": context["adaptive_income_adjustment"],
            "paycheck_overage": context["paycheck_overage"],
            "other_categorized_income": context["other_categorized_income"],
            "unmapped_recurring_income_floor": context[
                "unmapped_recurring_income_floor"
            ],
            "matched_paycheck_income": context["matched_paycheck_income"],
            "unmatched_categorized_income": context[
                "unmatched_categorized_income"
            ],
            "mapped_income_source_count": context["mapped_income_source_count"],
            "matched_paycheck_transaction_count": context[
                "matched_paycheck_transaction_count"
            ],
            "month_expected_income": adaptive_income,
            "annualized_monthly_average": context["annualized_monthly_average"],
        },
        "totals": {
            "planned": plan_target,
            "category_planned": category_planned,
            "rollover": rollover,
            "available": available,
            "actual": actual,
            "uncategorized_actual": uncategorized_actual,
            "remaining": available - actual,
            "overspent": overspent,
            "unallocated_income": max(Decimal("0.00"), adaptive_income - plan_target),
            "projected_left_over": adaptive_income - plan_target - overspent,
            "due_this_month": context["obligations"]["due_this_month"],
            "future_recurring_obligations": context["obligations"][
                "future_recurring_obligations"
            ],
            "baseline_monthly_plan": plan_target,
        },
        "obligations": context["obligations"],
        "categories": rows,
    }


@router.get("/{month}/context")
async def month_context(
    month: date,
    extra_paycheque: bool | None = None,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    The same two figures for a month with **no budget saved yet**.

    Without this the first month a household plans has no income figure and no
    card obligations until they press save, which is precisely the month they
    most need to see both.
    """
    first = month_start(month)
    budget = await db.scalar(
        select(Budget).where(
            Budget.household_id == auth.household_id,
            Budget.month == first,
        )
    )
    context = await _month_context(
        db,
        auth.household_id,
        first,
        extra_paycheque,
        budget.expected_income if budget else None,
        budget.additional_income if budget else Decimal("0.00"),
        budget.additional_income_label if budget else None,
    )
    return {**context, "revision": await revision_for(db, budget)}


@router.get("/{month}/explanation")
async def explain_budget(
    month: date,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Read-only sources: spending follows budget month; income follows posting."""
    first = month_start(month)
    summary = await get_budget_status(month=first, auth=auth, db=db)
    budget = await db.scalar(select(Budget).where(Budget.household_id == auth.household_id, Budget.month == first))
    income = await month_breakdown(db, auth.household_id, first, budget.extra_paycheque if budget else None)
    income_detail = await adaptive_income_breakdown(
        db, auth.household_id, first, income,
        budget.additional_income if budget else Decimal("0.00"),
        include_transactions=True,
    )
    effective = budget_month_of(category=Category)
    query = (
        select(Transaction, Category.name.label("category_name"), effective.label("effective_budget_month"))
        .outerjoin(Category, and_(Category.id == Transaction.category_id, Category.household_id == auth.household_id))
        .where(Transaction.household_id == auth.household_id, effective == first, is_spending(auth.household_id))
    )
    count = await db.scalar(select(func.count()).select_from(query.subquery()))
    transactions = (await db.execute(query.order_by(Transaction.posted_date.desc(), Transaction.id).offset(offset).limit(limit))).all()
    return {
        "month": first,
        "revision": summary["revision"],
        "basis": summary["basis"],
        "income": summary["income"],
        "income_sources": income["sources"],
        "income_transactions": income_detail["transactions"],
        "totals": summary["totals"],
        "categories": summary["categories"],
        "spending_transaction_count": count,
        "offset": offset,
        "limit": limit,
        "spending_transactions": [
            {
                "id": transaction.id,
                "name": transaction.merchant_name or transaction.original_description,
                "amount": abs(transaction.amount),
                "posted_date": transaction.posted_date,
                "effective_budget_month": effective_month,
                "category_id": transaction.category_id,
                "category_name": category_name or "Uncategorized",
            }
            for transaction, category_name, effective_month in transactions
        ],
    }


@router.put("/{month}")
async def save_budget(
    month: date,
    payload: BudgetUpsert,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    _require_editor(auth)
    if month_start(month) != month_start(payload.month):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Path and payload months must match",
        )
    incoming_categories = {line.category_id for line in payload.lines}
    household_categories = set(
        (
            await db.scalars(
                select(Category.id).where(
                    Category.household_id == auth.household_id,
                    Category.id.in_(incoming_categories),
                )
            )
        ).all()
    )
    if household_categories != incoming_categories:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Budget contains an invalid household category",
        )
    budget = await upsert_budget(db, auth.household_id, payload)
    await record_security_event(
        db,
        "finance.budget_saved",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={
            "budget_id": budget.id,
            "month": budget.month.isoformat(),
            "mode": BudgetMode.category.value,
            "lines": len(payload.lines),
        },
    )
    # Capture the version while the household lock still protects our write.
    result = {"id": budget.id, "month": budget.month, "mode": BudgetMode.category, "revision": await revision_for(db, budget)}
    await db.commit()
    return result
