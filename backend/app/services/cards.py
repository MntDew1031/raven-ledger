"""
What the cards will take out of this month, and whether they have taken it yet.

**A budget month and a statement month are not the same month, and the gap is
real money.** Alex's cards close mid-month; a card that closes on the 8th
bills July's spending and collects it in August. The budget counted that
spending in July — correctly, that is when it happened — and then said nothing
at all about the cash that has to leave in August to settle it. His words: "a
card that has a statement date of the 8th, that month of spending from July
will have to be paid August."

This module answers one question per card: *how much leaves this month, and has
it gone?* It deliberately does not touch the budget's own arithmetic. Every one
of those charges is already counted as spending in the month it was made, and
adding the statement total to `spent` would count the same money twice. It sits
beside the budget, not inside it — which is exactly how he asked for it.

The household pays each card the day the statement arrives, so the statement's
closing date is also its payment date. Completed payments in that closing
cycle reduce the statement; a partial payment does not settle the whole bill.
"""

import calendar
import uuid
from collections import defaultdict, deque
from datetime import date
from decimal import Decimal

from sqlalchemy import Date, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Account,
    AccountKind,
    AccountType,
    Budget,
    BudgetLine,
    Category,
    Transaction,
)
from app.services.spending_scope import budget_month_of, is_spending
from app.services.splits import countable


AVOID_DOUBLE_COUNTING_NOTICE = (
    "Do not add card payments or card spending to budget actuals: "
    "category_spending_already_reserved and new_unbudgeted_card_spending are "
    "already included there. Only card_payment_unfunded may be subtracted from "
    "remaining funds without double counting."
)


def statement_close(day: int, month: date) -> date:
    """
    The date a statement closes in a given month.

    Clamped to the length of the month, because a card that closes on the 31st
    still closes in February — on the 28th, or the 29th. Left uncorrected this
    raises `ValueError` in exactly two months a year, which is the worst
    possible frequency for a bug: rare enough to ship, certain enough to hit.
    """
    return date(month.year, month.month, min(day, calendar.monthrange(month.year, month.month)[1]))


def amount_owed(balance: Decimal | None) -> Decimal:
    """
    What a card owes, from a balance stored negative.

    Clamped at zero: a card in credit — a refund larger than the balance — owes
    nothing. Left unclamped it would return a negative amount and quietly
    reduce what the *other* cards owe, so one refunded card would understate
    the total across all seven.
    """
    return max(Decimal("0.00"), -Decimal(balance or 0))


def card_order(row: dict) -> tuple:
    """
    Sort key for the panel: dated cards first, unpaid before paid, then by
    close date.

    A card with no statement day has `closes_on` of None, and comparing that
    against a date raises `TypeError` — so this exists as a named function
    mostly so the None case can be tested rather than discovered in his
    browser.
    """
    return (
        row["closes_on"] is None,
        row["paid"],
        row["closes_on"] or date.max,
    )


def card_reserve_semantics(
    *,
    category_spending_already_reserved: Decimal,
    card_payment_due_this_month: Decimal,
    card_payment_unfunded: Decimal,
    new_unbudgeted_card_spending: Decimal,
) -> dict:
    """Name each card total by the budget decision it can safely support.

    These are additive aliases, not replacement arithmetic. In particular,
    both kinds of current-month card spending are already present in budget
    actuals. `card_payment_unfunded` is the only amount a caller may subtract
    again: it is the still-outstanding part of a statement attributed to a
    different budget month.
    """
    return {
        "category_spending_already_reserved": category_spending_already_reserved,
        "card_payment_due_this_month": card_payment_due_this_month,
        "card_payment_unfunded": card_payment_unfunded,
        "new_unbudgeted_card_spending": new_unbudgeted_card_spending,
        "avoid_double_counting_notice": AVOID_DOUBLE_COUNTING_NOTICE,
    }


def unbudgeted_card_spending_query(household_id: uuid.UUID, month: date, card_ids: list[uuid.UUID]):
    """Current budget-month card spending without a positive saved line.

    A missing budget makes the funded-category subquery empty, so all card
    spending is honestly reported as unbudgeted. Uncategorized outflows also
    remain visible; `NULL NOT IN (...)` is not true in SQL, hence the explicit
    `IS NULL` branch.
    """
    month_first = month.replace(day=1)
    funded_category_ids = (
        select(BudgetLine.category_id)
        .join(Budget, Budget.id == BudgetLine.budget_id)
        .where(
            Budget.household_id == household_id,
            Budget.month == month_first,
            (BudgetLine.planned_amount + BudgetLine.rollover_amount) > 0,
        )
    )
    return (
        select(func.coalesce(func.sum(func.abs(Transaction.amount)), 0))
        .outerjoin(
            Category,
            (Category.id == Transaction.category_id) & (Category.household_id == household_id),
        )
        .where(
            Transaction.household_id == household_id,
            Transaction.account_id.in_(card_ids),
            budget_month_of(category=Category) == func.date_trunc("month", cast(month_first, Date)),
            is_spending(household_id),
            or_(
                Transaction.category_id.is_(None),
                Transaction.category_id.not_in(funded_category_ids),
            ),
        )
    )


def _previous_month(value: date) -> date:
    if value.month == 1:
        return date(value.year - 1, 12, 1)
    return date(value.year, value.month - 1, 1)


def allocate_card_history(entries: list, opening_balance: Decimal, owed: Decimal) -> tuple[list, Decimal]:
    """Match equal same-posted-date payments, then apply other credits FIFO.

    Reserve one charge per transfer payment before FIFO so a same-day rent
    payment cannot settle unrelated older spending instead. A nearby payment
    may pay older debt, so different posted dates always retain FIFO behavior.
    Ties use transaction ID; arrival order does not decide same-day funding.
    """
    charges: dict[tuple[Decimal, date], deque[int]] = defaultdict(deque)
    ordered = sorted(enumerate(entries), key=lambda pair: (pair[1].posted_date, str(pair[1].id)))
    for index, entry in ordered:
        if entry.amount < 0 and not entry.is_transfer:
            charges[(-Decimal(entry.amount), entry.posted_date)].append(index)
    matched_charges, matched_payments = set(), set()
    for index, entry in ordered:
        if entry.amount <= 0 or not entry.is_transfer:
            continue
        candidates = charges.get((Decimal(entry.amount), entry.posted_date))
        if candidates:
            matched_charges.add(candidates.popleft())
            matched_payments.add(index)
    lots: list[dict] = []
    unpaid: deque[dict] = deque()
    credits: deque[list] = deque()
    if opening_balance > 0:
        credits.append([opening_balance, False])
    if opening_balance < 0:
        lots.append({"date": date.min, "budget_month": None, "remaining": -opening_balance,
                     "paid": Decimal("0"), "id": None})
        unpaid.append(lots[-1])
    for index, entry in enumerate(entries):
        if index in matched_payments:
            continue
        amount = Decimal(entry.amount)
        if amount < 0:
            matched = index in matched_charges
            remaining = Decimal("0") if matched else -amount
            prepaid_payments = -amount if matched else Decimal("0")
            while credits and remaining > 0:
                applied = min(credits[0][0], remaining)
                remaining -= applied
                credits[0][0] -= applied
                if credits[0][1]:
                    prepaid_payments += applied
                if credits[0][0] == 0:
                    credits.popleft()
            lots.append({"date": entry.posted_date, "budget_month": entry.budget_month,
                         "remaining": remaining, "paid": prepaid_payments,
                         "id": entry.id})
            if lots[-1]["remaining"] > 0:
                unpaid.append(lots[-1])
        else:
            available = amount
            while unpaid and available > 0:
                lot = unpaid[0]
                applied = min(lot["remaining"], available)
                lot["remaining"] -= applied
                if entry.is_transfer:
                    lot["paid"] += applied
                available -= applied
                if lot["remaining"] == 0:
                    unpaid.popleft()
            if available > 0:
                credits.append([available, entry.is_transfer])
    difference = owed - sum((lot["remaining"] for lot in lots), Decimal("0"))
    if difference > 0:
        lots.insert(0, {"date": date.min, "budget_month": None, "remaining": difference,
                        "paid": Decimal("0"), "id": None})
    elif difference < 0:
        correction = -difference
        for lot in unpaid:
            applied = min(lot["remaining"], correction)
            lot["remaining"] -= applied
            correction -= applied
            if correction == 0:
                break
    return list(lots), difference


async def statement_obligations(
    db: AsyncSession, household_id: uuid.UUID, month: date, today: date
) -> dict:
    """
    Every card, what it wants this month, and what is owed across all of them.

    **Every card appears, whether or not it has a statement day.** Grouping all
    active credit cards by owner (for example Alex / Jordan / Shared) lets the
    household see the combined card balance alongside rent in one view. Showing
    only cards with a configured statement day would understate that total.

    A card without a statement day still contributes its balance; it simply has
    no cycle figures. That distinction is kept rather than papered over — a
    wrong due date is worse than an absent one, because it puts a confident
    number on the budget page that nobody can trace.

    **`balance_total` is never added to the budget's own arithmetic**, for the
    same reason the statement totals are not: every charge is already counted as
    spending in the month it was made. This is a statement of what is owed, and
    it sits beside the plan rather than inside it.
    """
    cards = (
        await db.scalars(
            select(Account).where(
                Account.household_id == household_id,
                Account.kind == AccountKind.liability,
                # Cards only. `kind == liability` also includes student
                # loans, car loans and mortgages, so filtering on
                # `AccountType.credit` keeps loans out of the card statement
                # footnote.
                Account.type == AccountType.credit,
                Account.is_hidden.is_(False),
            )
        )
    ).all()

    month_first = month.replace(day=1)
    rows = []
    due_total = Decimal("0.00")
    unpaid_total = Decimal("0.00")
    unbudgeted_total = Decimal("0.00")
    category_spending_already_reserved = Decimal("0.00")

    card_ids = [card.id for card in cards]
    new_unbudgeted_card_spending = Decimal("0.00")
    if card_ids:
        new_unbudgeted_card_spending = Decimal(
            await db.scalar(unbudgeted_card_spending_query(household_id, month_first, card_ids))
            or 0
        )

    history_by_card: dict[uuid.UUID, list] = {card_id: [] for card_id in card_ids}
    if card_ids:
        history = (await db.execute(
            select(
                Transaction.id, Transaction.account_id, Transaction.amount,
                Transaction.posted_date, Transaction.is_transfer,
                budget_month_of(category=Category).label("budget_month"),
                is_spending(household_id).label("is_spending"),
            ).outerjoin(Category, Category.id == Transaction.category_id).where(
                Transaction.household_id == household_id,
                Transaction.account_id.in_(card_ids),
                Transaction.posted_date <= today,
                Transaction.pending.is_(False),
                countable(),
            ).order_by(Transaction.posted_date, Transaction.created_at, Transaction.id)
        )).all()
        for entry in history:
            history_by_card[entry.account_id].append(entry)

    balance_total = Decimal("0.00")
    for card in cards:
        # A card's balance is stored negative; what is owed is its magnitude.
        # A card in credit (a refund past the balance) owes nothing rather than
        # a negative amount, which would quietly reduce the total owed on the
        # others.
        owed = amount_owed(card.current_balance)
        balance_total += owed

        if card.statement_day is None:
            # No cycle to report, but it still counts towards what is owed.
            rows.append(
                {
                    "account_id": card.id,
                    "name": card.name,
                    "owner_name": card.owner_name,
                    "statement_day": None,
                    "closes_on": None,
                    "covers_from": None,
                    "amount": Decimal("0.00"),
                    "paid": False,
                    "paid_amount": Decimal("0.00"),
                    "outstanding": Decimal("0.00"),
                    "unbudgeted": Decimal("0.00"),
                    "provisional": False,
                    "current_balance": Decimal(card.current_balance or 0),
                    "balance_owed": owed,
                }
            )
            continue

        closes = statement_close(card.statement_day, month_first)
        opens = statement_close(card.statement_day, _previous_month(month_first))

        entries = history_by_card[card.id]
        cycle = [entry for entry in entries if opens < entry.posted_date <= closes]
        amount = max(Decimal("0"), -sum(
            (Decimal(entry.amount) for entry in cycle if not entry.is_transfer), Decimal("0"),
        ))
        ledger_total = sum((Decimal(entry.amount) for entry in entries), Decimal("0"))
        opening = card.opening_balance
        estimated = opening is None
        if opening is None:
            opening = Decimal(card.current_balance or 0) - ledger_total
        lots, discrepancy = allocate_card_history(entries, Decimal(opening), owed)
        selected = [lot for lot in lots if lot["date"] <= closes]
        outstanding = sum((lot["remaining"] for lot in selected), Decimal("0"))
        statement_outstanding = sum(
            (lot["remaining"] for lot in selected if lot["date"] > opens), Decimal("0"),
        )
        prior_outstanding = outstanding - statement_outstanding
        unbudgeted = sum(
            (lot["remaining"] for lot in selected
             if lot["budget_month"] is None or lot["budget_month"].date() != month_first),
            Decimal("0"),
        )
        paid_amount = sum(
            (lot["paid"] for lot in lots if opens < lot["date"] <= closes), Decimal("0"),
        )
        category_spending_already_reserved += sum(
            (-Decimal(entry.amount) for entry in cycle
             if entry.is_spending and entry.budget_month.date() == month_first), Decimal("0"),
        )
        settled = closes <= today and amount > 0 and outstanding == 0

        due_total += amount
        unpaid_total += outstanding
        unbudgeted_total += unbudgeted
        rows.append(
            {
                "account_id": card.id,
                "name": card.name,
                "statement_day": card.statement_day,
                "closes_on": closes,
                "covers_from": opens,
                "amount": amount,
                "paid": settled,
                "paid_amount": paid_amount,
                "statement_outstanding": statement_outstanding,
                "prior_statement_outstanding": prior_outstanding,
                "allocation_estimated": estimated or discrepancy != 0,
                "allocation_basis": "exact_payment_then_oldest_charges",
                "reconciliation_difference": discrepancy,
                "allocation_notice": (
                    "Transfer payments match equal charges on the same posted date first; "
                    "other credits reduce oldest charges first. Outstanding includes "
                    "earlier unpaid cycles. Missing opening balances or inconsistent "
                    "history make this an estimate. Closing day is the assumed payment "
                    "date; no bank due date is configured."
                ),
                "outstanding": outstanding,
                "unbudgeted": unbudgeted,
                # The cycle has not finished yet, so the figure is what has
                # been charged so far and will grow. Saying so is the
                # difference between an estimate and a wrong number.
                "provisional": closes > today,
                "current_balance": Decimal(card.current_balance or 0),
                "balance_owed": owed,
                # Whose card, so the panel can group Alex / Jordan / Shared the
                # way his spreadsheet did. None means shared.
                "owner_name": card.owner_name,
            }
        )

    # Unconfigured cards last, then unpaid before paid, then by close date.
    # `closes_on` is None for those, which no comparison would survive.
    rows.sort(key=card_order)
    return {
        "cards": rows,
        "due_total": due_total,
        "unpaid_total": unpaid_total,
        # **The only one of these three totals that may be subtracted from what
        # is left of the plan.** `due_total` and `unpaid_total` both include
        # charges this month has already counted as spending; this one holds
        # back only what the plan has not seen.
        "unbudgeted_total": unbudgeted_total,
        # What is owed across every card right now — the figure his spreadsheet
        # totalled. Never folded into the budget: see the docstring.
        "balance_total": balance_total,
        # Cards still missing a statement day, so the panel can say what it
        # cannot date rather than quietly leaving it out.
        "unconfigured": sum(1 for row in rows if row["statement_day"] is None),
        **card_reserve_semantics(
            category_spending_already_reserved=(category_spending_already_reserved),
            card_payment_due_this_month=due_total,
            card_payment_unfunded=unbudgeted_total,
            new_unbudgeted_card_spending=new_unbudgeted_card_spending,
        ),
    }
