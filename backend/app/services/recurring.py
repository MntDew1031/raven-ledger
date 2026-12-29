"""
Recurring merchant detection.

Finds bills, subscriptions, and paychecks by looking for merchants whose
transactions repeat on a steady cadence with steady amounts. Detection is
deterministic and re-runs safely: results are upserted by merchant, and a
person's decision to mute an item survives every re-run.
"""

import statistics
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Household, RecurringItem, Transaction
from app.services.clock import today_in

# Cadence bands in days: median gap → label.
CADENCE_BANDS: list[tuple[int, int, str]] = [
    (6, 8, "weekly"),
    (12, 17, "biweekly"),
    (26, 35, "monthly"),
    (55, 70, "bimonthly"),
    (80, 100, "quarterly"),
    (340, 400, "yearly"),
]

MIN_OCCURRENCES = 3
# Look back far enough to catch yearly items with three occurrences.
LOOKBACK_DAYS = 3 * 400
MAX_TRANSACTIONS = 5000
# Tolerances: a bill drifting a few days or a utility varying in amount is
# still recurring; a merchant you merely visit often is not.
GAP_TOLERANCE_FRACTION = 0.35
GAP_TOLERANCE_MIN_DAYS = 5
AMOUNT_TOLERANCE_FRACTION = 0.30
CONSISTENCY_REQUIRED = 0.7

CADENCE_DAYS: dict[str, int] = {
    "weekly": 7,
    "biweekly": 14,
    "monthly": 30,
    "bimonthly": 60,
    "quarterly": 91,
    "yearly": 365,
}


@dataclass(frozen=True)
class RecurringDetection:
    cadence: str
    next_due: date
    average_amount: Decimal
    confidence: Decimal

    # Keep the original three-value service contract for callers that unpacked
    # detections before confidence was added.
    def __iter__(self) -> Iterator[str | date | Decimal]:
        yield self.cadence
        yield self.next_due
        yield self.average_amount

    def __getitem__(self, index: int) -> str | date | Decimal:
        return (self.cadence, self.next_due, self.average_amount)[index]


def classify_cadence(median_gap_days: float) -> str | None:
    for low, high, label in CADENCE_BANDS:
        if low <= median_gap_days <= high:
            return label
    return None


def evaluate_group(dates: list[date], amounts: list[Decimal]) -> RecurringDetection | None:
    """
    Decide whether one merchant's history is recurring.

    Returns the detected cadence and a bounded confidence score, or None.

    Confidence is deliberately evidence-based rather than a claim that the
    merchant will definitely recur. Schedule consistency and amount
    consistency carry equal weight; additional observations strengthen the
    result up to six occurrences.
    """
    if len(dates) < MIN_OCCURRENCES:
        return None
    ordered = sorted(dates)
    gaps = [(later - earlier).days for earlier, later in zip(ordered, ordered[1:])]
    # Same-day duplicates (split shipments, partial charges) are not gaps.
    gaps = [gap for gap in gaps if gap > 0]
    if len(gaps) < MIN_OCCURRENCES - 1:
        return None
    median_gap = statistics.median(gaps)
    cadence = classify_cadence(median_gap)
    if cadence is None:
        return None
    tolerance = max(GAP_TOLERANCE_MIN_DAYS, median_gap * GAP_TOLERANCE_FRACTION)
    steady_gaps = sum(1 for gap in gaps if abs(gap - median_gap) <= tolerance)
    cadence_consistency = steady_gaps / len(gaps)
    if cadence_consistency < CONSISTENCY_REQUIRED:
        return None

    magnitudes = [abs(amount) for amount in amounts]
    median_amount = statistics.median(magnitudes)
    if median_amount == 0:
        return None
    steady_amounts = sum(
        1
        for amount in magnitudes
        if abs(amount - median_amount) / median_amount <= AMOUNT_TOLERANCE_FRACTION
    )
    amount_consistency = steady_amounts / len(magnitudes)
    if amount_consistency < CONSISTENCY_REQUIRED:
        return None

    next_due = ordered[-1] + timedelta(days=round(median_gap))
    evidence_score = min(1.0, (len(ordered) - 2) / 4)
    confidence = min(
        1.0,
        max(
            0.0,
            cadence_consistency * 0.4 + amount_consistency * 0.4 + evidence_score * 0.2,
        ),
    )
    return RecurringDetection(
        cadence=cadence,
        next_due=next_due,
        average_amount=Decimal(str(median_amount)).quantize(Decimal("0.01")),
        confidence=Decimal(str(confidence)).quantize(Decimal("0.001")),
    )


def best_stream(dates: list[date], amounts: list[Decimal]) -> tuple[RecurringDetection, list[int]] | None:
    """
    The steadiest recurring stream among one merchant's charges, and which
    charges belong to it.

    A merchant's history is often more than one thing: a monthly internet bill
    plus a $2.50 fee, Prime plus ordinary Amazon orders. Judged as one group, the
    extras set the "latest" amount, move the due date, or break the cadence
    entirely. So each plausible stream is judged on its own:

    - every set of identical charges (a subscription bills the same cents), and
    - every band of charges within the amount tolerance of one of them (a
      utility varies), and
    - the whole history, as before.

    The best stream is the most consistent one, then the best evidenced. The
    evidence term in the confidence is what keeps three identical months of a
    varying bill from beating its full year.
    """
    if len(dates) < MIN_OCCURRENCES:
        return None
    magnitudes = [abs(amount) for amount in amounts]
    candidates: set[tuple[int, ...]] = {tuple(range(len(dates)))}
    for anchor in set(magnitudes):
        candidates.add(tuple(i for i, value in enumerate(magnitudes) if value == anchor))
        if anchor:
            candidates.add(tuple(
                i for i, value in enumerate(magnitudes)
                if abs(value - anchor) / anchor <= AMOUNT_TOLERANCE_FRACTION
            ))
    best: tuple[tuple[Decimal, int], RecurringDetection, list[int]] | None = None
    for members in candidates:
        if len(members) < MIN_OCCURRENCES:
            continue
        outcome = evaluate_group([dates[i] for i in members], [amounts[i] for i in members])
        if outcome is None:
            continue
        rank = (outcome.confidence, len(members))
        if best is None or rank > best[0]:
            best = (rank, outcome, list(members))
    return None if best is None else (best[1], best[2])


def observation_status(
    cadence: str,
    last_seen: date,
    next_due: date,
    today: date,
) -> tuple[str, bool]:
    """Describe how current a detected pattern is without changing cadence."""
    interval_days = CADENCE_DAYS.get(
        cadence,
        max(1, (next_due - last_seen).days),
    )
    is_stale = today >= next_due + timedelta(days=interval_days)
    if is_stale:
        return "stale", True
    if today > next_due:
        return "overdue", False
    return "current", False


async def detect_recurring(db: AsyncSession, household_id: uuid.UUID) -> dict:
    household = await db.get(Household, household_id)
    today = today_in(household.timezone if household else None)
    since = today - timedelta(days=LOOKBACK_DAYS)
    transactions = (
        await db.scalars(
            select(Transaction)
            .where(
                Transaction.household_id == household_id,
                Transaction.posted_date >= since,
                Transaction.is_transfer.is_(False),
                Transaction.pending.is_(False),
                # Recurrence is a property of the bank charge. Split lines
                # repeat their parent's merchant and date, so counting them
                # would turn one monthly bill into several.
                Transaction.parent_transaction_id.is_(None),
            )
            .order_by(Transaction.posted_date.desc())
            .limit(MAX_TRANSACTIONS)
        )
    ).all()

    groups: dict[tuple[str, str], list[Transaction]] = {}
    for item in transactions:
        key = item.normalized_merchant or ""
        if not key:
            continue
        direction = "inflow" if item.amount > 0 else "outflow"
        groups.setdefault((key, direction), []).append(item)

    found = 0
    for (merchant_key, direction), everything in groups.items():
        stream = best_stream(
            [item.posted_date for item in everything],
            [item.amount for item in everything],
        )
        if stream is None:
            continue
        outcome, chosen = stream
        # Only the charges in the stream: a fee or a one-off order at the same
        # merchant must not become the "latest" amount or move the due date.
        members = [everything[i] for i in chosen]
        latest = max(members, key=lambda item: item.posted_date)
        statement = (
            insert(RecurringItem)
            .values(
                household_id=household_id,
                merchant_key=merchant_key,
                display_name=(latest.merchant_name or latest.original_description)[:255],
                direction=direction,
                cadence=outcome.cadence,
                average_amount=outcome.average_amount,
                last_amount=latest.amount,
                occurrences=len(members),
                last_seen=latest.posted_date,
                next_due=outcome.next_due,
                confidence=outcome.confidence,
                category_id=latest.category_id,
                account_id=latest.account_id,
            )
            .on_conflict_do_update(
                index_elements=["household_id", "merchant_key", "direction"],
                # A mute (is_active=False) is a human decision: never undo it.
                set_={
                    "display_name": (latest.merchant_name or latest.original_description)[:255],
                    "cadence": outcome.cadence,
                    "average_amount": outcome.average_amount,
                    "last_amount": latest.amount,
                    "occurrences": len(members),
                    "last_seen": latest.posted_date,
                    "next_due": outcome.next_due,
                    "confidence": outcome.confidence,
                    "category_id": latest.category_id,
                    "account_id": latest.account_id,
                },
            )
        )
        await db.execute(statement)
        found += 1
    await db.commit()
    return {"detected": found, "scanned": len(transactions)}
