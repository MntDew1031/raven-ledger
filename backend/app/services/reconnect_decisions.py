"""Compare stored decisions without treating bank or row identities as choices."""

HUMAN_DECISION_FIELDS = (
    "category_id", "budget_month", "notes", "reviewed", "categorization_source",
    "excluded_from_budget", "is_transfer", "paid_by_user_id", "amount_overridden",
    "amount", "currency", "is_split",
)


def transaction_decisions(row) -> tuple:
    """Relationships must be loaded; missing evidence must not compare as empty."""
    return (
        # Confirming a category makes its rule/manual provenance irrelevant to the choice.
        tuple(None if field == "categorization_source" and row.reviewed else getattr(row, field)
              for field in HUMAN_DECISION_FIELDS),
        tuple(sorted(str(tag.id) for tag in row.tags)),
        tuple(sorted((transaction_decisions(line) for line in row.splits), key=repr)) if row.is_split else (),
    )
