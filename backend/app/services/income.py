"""
Turning what people are actually paid into a monthly figure.

The budget used to hold one "expected monthly income" number. Alex is paid
$2,000 every two weeks and Jordan $1,500 every two weeks; a single field cannot
say that, and it cannot survive either of them getting a raise without somebody
re-deriving the total by hand.

**The arithmetic is the whole point of this module.** Being paid every two
weeks is not the same as being paid twice a month:

    biweekly  →  26 payments a year  →  amount × 26 / 12
    semimonthly → 24 payments a year →  amount × 2

Alex's $2,000 bi-weekly is $4,333.33 a month, not $4,000. Doubling it
under-counts by $333.33 every month — and hides the fact that two months a year
carry a third paycheque, which is exactly the money a household is most likely
to plan badly. Their combined figure is $7,583.33, against $7,000 if you
multiply by two.

Rounding is deliberate: each source is converted, then rounded to the cent, and
only then summed. Summing exact fractions and rounding once produces a total
that does not equal the sum of the figures printed beside it, which reads as a
bug every time somebody checks the addition.
"""

import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import IncomeSource, IncomeSourceMatch, PayCadence, Transaction
from app.services import memory
from app.services.spending_scope import is_income, liability_account_ids

# Payments per year for each cadence. Weekly and bi-weekly are the two that
# people — and budgeting apps — routinely get wrong.
PAYMENTS_PER_YEAR: dict[PayCadence, Decimal] = {
    PayCadence.weekly: Decimal(52),
    PayCadence.biweekly: Decimal(26),
    PayCadence.semimonthly: Decimal(24),
    PayCadence.monthly: Decimal(12),
    PayCadence.annual: Decimal(1),
}

CADENCE_LABELS: dict[PayCadence, str] = {
    PayCadence.weekly: "every week",
    PayCadence.biweekly: "every 2 weeks",
    PayCadence.semimonthly: "twice a month",
    PayCadence.monthly: "monthly",
    PayCadence.annual: "yearly",
}


def monthly_equivalent(amount: Decimal, cadence: PayCadence) -> Decimal:
    """One source's pay expressed as a monthly figure, rounded to the cent."""
    per_year = PAYMENTS_PER_YEAR.get(cadence, Decimal(12))
    return (Decimal(amount) * per_year / Decimal(12)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def extra_paycheque_months(cadence: PayCadence) -> int:
    """
    How many months a year carry an extra payment.

    Being paid every two weeks means two months of the year hold three
    paycheques rather than two; weekly means four months hold five. Worth
    surfacing, because that money is the most commonly mis-planned in a
    household budget — it arrives looking like a windfall and is in fact
    already counted in the monthly average above.
    """
    if cadence == PayCadence.biweekly:
        return 2
    if cadence == PayCadence.weekly:
        return 4
    return 0


async def monthly_total(db: AsyncSession, household_id: uuid.UUID) -> Decimal:
    """
    Expected monthly income from every active source.

    Rounded per source before summing, so the total equals the sum of the
    figures shown next to each name.
    """
    sources = (
        await db.scalars(
            select(IncomeSource).where(
                IncomeSource.household_id == household_id,
                IncomeSource.is_active.is_(True),
            )
        )
    ).all()
    return sum(
        (monthly_equivalent(item.amount, item.cadence) for item in sources),
        Decimal("0.00"),
    )


async def settled_categorized_income(
    db: AsyncSession,
    household_id: uuid.UUID,
    month: date,
) -> Decimal:
    """Income explicitly categorized and fully posted in one calendar month.

    Uncategorized deposits are intentionally omitted: categorizing the row is
    the person's affirmative signal that a Venmo, deposited check, or similar
    inflow is income rather than a transfer or refund. Pending rows are not
    complete and cannot raise a month's spendable plan yet.
    """

    start = month.replace(day=1)
    total = await db.scalar(
        select(func.coalesce(func.sum(Transaction.amount), 0)).where(
            Transaction.household_id == household_id,
            Transaction.posted_date >= start,
            Transaction.posted_date < _next_month(start),
            Transaction.pending.is_(False),
            Transaction.category_id.is_not(None),
            is_income(household_id),
        )
    )
    return Decimal(total or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _money(value: Decimal) -> Decimal:
    return Decimal(value or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def adaptive_income_components(
    *,
    paycheck_overage: Decimal,
    unmatched_categorized_income: Decimal,
    unmapped_recurring_income: Decimal,
    one_time_income: Decimal,
) -> dict[str, Decimal]:
    """Explain the income above a month's exact configured paycheck plan.

    A matched paycheck contributes only the part above its configured
    per-check amount. For sources that have not been mapped yet, their exact
    monthly plan is reserved from the remaining categorized-income pool so
    ordinary pay cannot be added a second time. Explicit one-time income is
    reserved for the same reason.
    """

    overage = max(Decimal("0.00"), _money(paycheck_overage))
    unmatched = max(Decimal("0.00"), _money(unmatched_categorized_income))
    unmapped_floor = max(Decimal("0.00"), _money(unmapped_recurring_income))
    one_time = max(Decimal("0.00"), _money(one_time_income))
    other = max(Decimal("0.00"), unmatched - unmapped_floor - one_time)
    return {
        "paycheck_overage": overage,
        "other_categorized_income": _money(other),
        "unmapped_recurring_income_floor": unmapped_floor,
        "adaptive_income_adjustment": _money(overage + other),
    }


async def adaptive_income_breakdown(
    db: AsyncSession,
    household_id: uuid.UUID,
    month: date,
    income: dict,
    one_time_income: Decimal = Decimal("0.00"),
    mapping_overrides: dict[str, IncomeSource | None] | None = None,
    include_transactions: bool = False,
    as_of_date: date | None = None,
) -> dict:
    """Attribute completed monthly income without guessing paycheck identity."""

    start = month.replace(day=1)
    mappings = (
        await db.execute(
            select(IncomeSourceMatch, IncomeSource)
            .join(
                IncomeSource,
                (IncomeSource.id == IncomeSourceMatch.income_source_id)
                & (IncomeSource.household_id == IncomeSourceMatch.household_id),
            )
            .where(
                IncomeSourceMatch.household_id == household_id,
                IncomeSource.is_active.is_(True),
            )
        )
    ).all()
    mapping_by_key = {match.merchant_key: source for match, source in mappings}
    for key, source in (mapping_overrides or {}).items():
        if source is None:
            mapping_by_key.pop(key, None)
        else:
            mapping_by_key[key] = source
    mapped_source_ids = {source.id for source in mapping_by_key.values()}

    transactions_query = (
        select(Transaction, is_income(household_id).label("counts_as_income"))
        .where(
            Transaction.household_id == household_id,
            Transaction.posted_date >= start,
            Transaction.posted_date < _next_month(start),
            Transaction.pending.is_(False),
            Transaction.amount > 0,
            Transaction.excluded_from_budget.is_(False),
            Transaction.is_transfer.is_(False),
            Transaction.account_id.not_in(liability_account_ids(household_id)),
            Transaction.is_split.is_(False),
        )
    )
    if as_of_date is not None:
        transactions_query = transactions_query.where(Transaction.posted_date <= as_of_date)
    rows = (await db.execute(transactions_query)).all()

    paycheck_overage = Decimal("0.00")
    matched_paycheck_income = Decimal("0.00")
    unmatched_categorized = Decimal("0.00")
    actual_categorized = Decimal("0.00")
    matched_transaction_count = 0
    actual_received_income = Decimal("0.00")
    transactions = []
    for transaction, counts_as_income in rows:
        categorized_income = bool(counts_as_income) and transaction.category_id is not None
        if categorized_income:
            actual_categorized += Decimal(transaction.amount)
        source = (
            mapping_by_key.get(memory.merchant_key(transaction))
            if transaction.parent_transaction_id is None
            else None
        )
        if source is not None or counts_as_income:
            actual_received_income += Decimal(transaction.amount)
        if source is not None:
            amount = Decimal(transaction.amount)
            matched_paycheck_income += amount
            paycheck_overage += max(Decimal("0.00"), amount - Decimal(source.amount))
            matched_transaction_count += 1
        elif categorized_income:
            unmatched_categorized += Decimal(transaction.amount)
        if include_transactions and (source is not None or categorized_income):
            transactions.append({
                "id": transaction.id, "posted_date": transaction.posted_date,
                "amount": _money(transaction.amount),
                "name": transaction.merchant_name or transaction.original_description,
                "income_source_id": source.id if source else None,
                "income_source_name": source.name if source else None,
                "configured_paycheck_amount": _money(source.amount) if source else None,
                "paycheck_overage": _money(max(Decimal("0"), transaction.amount - source.amount)) if source else Decimal("0.00"),
                "categorized_income": categorized_income,
                "classification": "mapped_paycheck" if source else "other_categorized_income",
            })

    unmapped_floor = sum(
        (
            Decimal(row["month_amount"])
            for row in income["sources"]
            if row["id"] not in mapped_source_ids
        ),
        Decimal("0.00"),
    )
    components = adaptive_income_components(
        paycheck_overage=paycheck_overage,
        unmatched_categorized_income=unmatched_categorized,
        unmapped_recurring_income=unmapped_floor,
        one_time_income=one_time_income,
    )
    return {
        **components,
        **({"transactions": transactions} if include_transactions else {}),
        "actual_categorized_income": _money(actual_categorized),
        "actual_received_income": _money(actual_received_income),
        "matched_paycheck_income": _money(matched_paycheck_income),
        "unmatched_categorized_income": _money(unmatched_categorized),
        "mapped_income_source_count": len(mapped_source_ids),
        "matched_paycheck_transaction_count": matched_transaction_count,
    }


def payments_in_month(
    cadence: PayCadence,
    first_paid_on: date | None,
    month: date,
) -> int | None:
    """
    How many times this source actually pays during `month`.

    **This is the number Alex asked for and the one the budget was not using.**
    A monthly average is the right figure for a year and the wrong figure for a
    month: $2,000.00 every two weeks averages $4,333.33, but ten months of the
    year hold two cheques ($4,000.00) and two hold three ($6,000.00). Budgeting
    the average in a two-cheque month plans $333.33 that will not arrive.

    Returns `None` when it cannot be known — no anchor date, or a cadence where
    the question does not arise — and the caller falls back to the average.

    Semimonthly and monthly are exact by definition and need no anchor: twice a
    month is twice in every month, whatever the calendar does.
    """
    if cadence == PayCadence.semimonthly:
        return 2
    if cadence == PayCadence.monthly:
        return 1
    if cadence == PayCadence.annual:
        # Only in its own month, and only if we know which one that is.
        if first_paid_on is None:
            return None
        return 1 if first_paid_on.month == month.month else 0
    if first_paid_on is None:
        return None

    step = 7 if cadence == PayCadence.weekly else 14
    start = month.replace(day=1)
    end = _next_month(start)

    # Walk to the first payment on or after the first of the month. Modular
    # arithmetic rather than a loop from the anchor, so an anchor twenty years
    # ago costs the same as one last week — and it works backwards, for an
    # anchor that is the *next* pay date rather than a past one.
    delta = (start - first_paid_on).days
    offset = delta % step
    first_in_month = start if offset == 0 else start + timedelta(days=step - offset)

    count = 0
    cursor = first_in_month
    while cursor < end:
        count += 1
        cursor += timedelta(days=step)
    return count


def _next_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def baseline_payments(cadence: PayCadence) -> int:
    """
    The number of payments a month holds when it is *not* an extra-cheque
    month. Used to describe the two states of the override in words rather
    than making somebody work out which is which.
    """
    if cadence == PayCadence.weekly:
        return 4
    if cadence == PayCadence.biweekly:
        return 2
    if cadence == PayCadence.semimonthly:
        return 2
    if cadence == PayCadence.monthly:
        return 1
    return 0


async def month_breakdown(
    db: AsyncSession,
    household_id: uuid.UUID,
    month: date,
    override: bool | None = None,
) -> dict:
    """
    What this household is actually paid in one specific month.

    `override` is the tri-state the budget stores: `None` uses the calendar,
    `True` forces the extra cheque, `False` forces the baseline. A person needs
    that when a payment lands a day either side of a month boundary and the
    bank disagrees with the arithmetic.
    """
    sources = (
        await db.scalars(
            select(IncomeSource).where(
                IncomeSource.household_id == household_id,
                IncomeSource.is_active.is_(True),
            )
        )
    ).all()

    mapped_source_ids = set(
        (
            await db.scalars(
                select(IncomeSourceMatch.income_source_id).where(
                    IncomeSourceMatch.household_id == household_id
                )
            )
        ).all()
    )
    rows: list[dict] = []
    total = Decimal("0.00")
    exact = True
    has_extra = False
    for item in sources:
        counted = payments_in_month(
            item.cadence, item.first_paid_on, month
        )
        base = baseline_payments(item.cadence)
        # The person's Two/Three choice is authoritative even without a pay
        # date. The anchor powers Auto; an explicit count does not need one.
        if override is not None and extra_paycheque_months(item.cadence):
            counted = base + 1 if override else base
        if counted is None:
            # No anchor: the average is the honest answer, and the month total
            # is flagged as an estimate rather than quietly presented as fact.
            exact = False
            amount = monthly_equivalent(item.amount, item.cadence)
            payments = None
        else:
            payments = counted
            if counted > base:
                has_extra = True
            amount = (Decimal(item.amount) * counted).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        total += amount
        rows.append(
            {
                "id": item.id,
                "name": item.name,
                "amount": Decimal(item.amount),
                "cadence": item.cadence.value,
                "payments": payments,
                "baseline_payments": base,
                "month_amount": amount,
                "monthly_average": monthly_equivalent(item.amount, item.cadence),
                "has_paycheck_identity": item.id in mapped_source_ids,
            }
        )

    return {
        "month_total": total,
        "average_total": sum(
            (row["monthly_average"] for row in rows), Decimal("0.00")
        ),
        "sources": rows,
        # False when any source lacks an anchor date, so the UI can say the
        # figure is an average rather than a count.
        "exact": exact,
        "has_extra_paycheque": has_extra,
        "override": override,
    }
