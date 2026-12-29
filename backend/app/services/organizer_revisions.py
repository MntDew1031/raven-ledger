"""Opaque proposal revisions and exact snapshots for human-approved changes.

Snapshots are equality checks, not timestamp ordering: PostgreSQL's now() is
the start of a transaction, which may be earlier than a competing commit.
Only digests of target state are stored in proposal payloads.
"""

import hashlib
import json
from decimal import Decimal

from sqlalchemy import Numeric

from app.models import AiProposal, Budget, BudgetLine, Transaction


def _digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _columns(item) -> dict | None:
    if item is None:
        return None
    values = {}
    for column in item.__table__.columns:
        value = getattr(item, column.name)
        # SQLAlchemy adds a column's declared scale when reading it back.
        # 0.8 and Decimal('0.800') must describe the same stored state.
        if value is not None and isinstance(column.type, Numeric):
            value = str(Decimal(str(value)).normalize())
        values[column.name] = value
    return values


def proposal_revision(item: AiProposal) -> str:
    return _digest(_columns(item))


def transaction_version(item: Transaction) -> str:
    return _digest(_columns(item))


def transaction_versions(*items: Transaction) -> dict[str, str]:
    return {str(item.id): transaction_version(item) for item in items}


def budget_target_version(budget: Budget | None, line: BudgetLine | None) -> str:
    return _digest({"budget": _columns(budget), "line": _columns(line)})
