"""Read-only review queue semantics.

The transaction table records *where* a category suggestion came from, but it
does not record a calibrated probability.  This module deliberately reports a
coarse confidence level derived from that provenance instead of inventing a
model score after the fact.
"""

import uuid

from sqlalchemy import and_, func, select

from app.models import Account, Category, Transaction
from app.services.splits import countable


CONFIDENCE_BASIS = "categorization_source_heuristic"

_SOURCE_CONFIDENCE = {
    "manual": "high",
    "split": "high",
    "household_rule": "high",
    "merchant_memory": "high",
    "provider_category": "medium",
    "ai": "medium",
    "keyword_model": "low",
}


def confidence_for_source(source: str | None) -> str:
    """Return an explainable level, never a made-up probability."""
    return _SOURCE_CONFIDENCE.get(source, "unknown")


def review_reason(source: str | None, category_name: str | None) -> str:
    """Explain why this unapproved transaction still needs a person."""
    if not category_name:
        return "No category has been suggested; choose one before approving."

    reasons = {
        "manual": (
            f"A person selected {category_name}, but this transaction is still marked unreviewed."
        ),
        "split": (
            f"A split assigned {category_name}, but this transaction is still marked unreviewed."
        ),
        "household_rule": (
            f"A household rule suggested {category_name}; confirm that the rule fits this transaction."
        ),
        "merchant_memory": (
            f"A past household choice suggested {category_name}; confirm or "
            "choose another category."
        ),
        "provider_category": (
            f"The bank's category suggested {category_name}; confirm or choose another category."
        ),
        "ai": (f"The local AI suggested {category_name}; confirm or choose another category."),
        "keyword_model": (
            f"A merchant-keyword match suggested {category_name}; confirm or "
            "choose another category."
        ),
    }
    return reasons.get(
        source,
        f"An unrecognized categorization source suggested {category_name}; "
        "confirm or choose another category.",
    )


def review_queue_scope(household_id: uuid.UUID):
    """The one definition of an actionable bank transaction awaiting review."""
    return and_(
        Transaction.household_id == household_id,
        Transaction.reviewed.is_(False),
        Transaction.pending.is_(False),
        Transaction.is_transfer.is_(False),
        Transaction.excluded_from_budget.is_(False),
        # `countable()` removes split containers. The explicit parent test
        # removes their lines as well, leaving one actionable bank row only.
        countable(),
        Transaction.parent_transaction_id.is_(None),
    )


def review_queue_count_query(household_id: uuid.UUID):
    return select(func.count(Transaction.id)).where(review_queue_scope(household_id))


def review_queue_items_query(household_id: uuid.UUID, *, limit: int, offset: int):
    return (
        select(
            Transaction.id,
            Transaction.merchant_name,
            Transaction.original_description,
            Transaction.amount,
            Transaction.posted_date,
            Account.id,
            Account.name,
            Category.id,
            Category.name,
            Transaction.categorization_source,
        )
        .join(
            Account,
            and_(
                Account.id == Transaction.account_id,
                Account.household_id == Transaction.household_id,
            ),
        )
        .outerjoin(
            Category,
            and_(
                Category.id == Transaction.category_id,
                Category.household_id == Transaction.household_id,
            ),
        )
        .where(review_queue_scope(household_id))
        .order_by(
            Transaction.posted_date.desc(),
            Transaction.created_at.desc(),
            Transaction.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )
