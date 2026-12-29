"""
Putting a bulk action back.

The organizer can change thirty things in one tap, a bulk edit as many, and
running rules more. With no way back, the safe move is to hesitate before
pressing the button — which is exactly the friction those features exist to
remove. An undo is what makes "apply all" a reasonable thing to do.

**How it works, and why it is deliberately dumb.** Every reversible action
writes down each field it touched and the value that field held *before*.
Undoing sets those values back. There is no attempt to work out an inverse
operation, because inverses go wrong in ways that are hard to see: the opposite
of "categorize as Dining" is not "uncategorize", it is "restore whatever was
there, which might have been Groceries, or nothing".

Three rules:

- **A whole transaction, or none of it.** Approving twenty proposals is one
  action; each unchanged transaction is restored as a unit.
- **Only the most recent, and only for a while.** An undo that reaches back
  past later edits would silently discard them. Anything older than
  `UNDO_WINDOW_HOURS` is history rather than a mistake.
- **A row edited since is skipped, not overwritten.** If somebody has changed a
  transaction by hand since the action, their edit wins and the undo reports
  what it left alone.
"""

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import ActivityLog, Category, Transaction

# Long enough to cover "I pressed that and then looked at the result", short
# enough that undoing cannot reach back past a week of later work.
UNDO_WINDOW_HOURS = 24

# Fields an undo is allowed to restore. Anything not listed here cannot be
# reversed by this mechanism, which is safer than reflecting over arbitrary
# attribute names taken from stored JSON.
RESTORABLE = frozenset(
    {
        "category_id",
        "categorization_source",
        "is_transfer",
        "excluded_from_budget",
        "reviewed",
        "amount",
        "merchant_name",
        "notes",
    }
)


def record(
    household_id: uuid.UUID,
    user_id: uuid.UUID | None,
    kind: str,
    summary: str,
    changes: list[dict],
) -> ActivityLog:
    """
    Build the log entry for an action.

    `changes` is a list of
    `{"transaction_id": str, "field": str, "before": <json value>}`.
    Capture those values *before* applying the action, then call `seal` after
    applying it and before committing. Unsealed entries cannot be restored.
    """
    return ActivityLog(
        household_id=household_id,
        user_id=user_id,
        kind=kind,
        summary=summary[:300],
        changes=[
            entry
            for entry in changes
            if entry.get("field") in RESTORABLE and entry.get("transaction_id")
        ],
    )


def capture(transaction: Transaction, fields: list[str]) -> list[dict]:
    """Snapshot the current value of the fields an action is about to change."""
    out: list[dict] = []
    for field in fields:
        if field not in RESTORABLE:
            continue
        value = getattr(transaction, field, None)
        if isinstance(value, uuid.UUID):
            value = str(value)
        elif hasattr(value, "isoformat"):
            value = value.isoformat()
        elif value is not None and not isinstance(value, (str, int, float, bool)):
            value = str(value)
        out.append(
            {
                "transaction_id": str(transaction.id),
                "field": field,
                "before": value,
            }
        )
    return out


def _post_action_version(transaction: Transaction) -> str:
    # Equality, never clock ordering: PostgreSQL now() is transaction start
    # time, so a later human commit can carry an earlier updated_at. Tag links
    # are included explicitly because relationship edits may not stamp it.
    state = {
        "columns": {
            column.name: getattr(transaction, column.name)
            for column in Transaction.__table__.columns
        },
        "tag_ids": sorted(str(tag.id) for tag in transaction.tags),
    }
    encoded = json.dumps(state, sort_keys=True, separators=(",", ":"), default=str)
    return "v1:" + hashlib.sha256(encoded.encode()).hexdigest()


def _group_changes(changes: list[dict]) -> tuple[dict[uuid.UUID, list[dict]], int]:
    grouped: dict[uuid.UUID, list[dict]] = {}
    invalid = 0
    for change in changes:
        try:
            identifier = uuid.UUID(str(change["transaction_id"]))
        except (KeyError, TypeError, ValueError, AttributeError):
            invalid += 1
            continue
        grouped.setdefault(identifier, []).append(change)
    return grouped, invalid


async def _locked_targets(
    db: AsyncSession, household_id: uuid.UUID, ids
) -> dict[uuid.UUID, Transaction]:
    rows = (
        await db.scalars(
            select(Transaction).where(
                Transaction.id.in_(ids), Transaction.household_id == household_id,
            ).order_by(Transaction.id).with_for_update()
            .options(selectinload(Transaction.tags))
            .execution_options(populate_existing=True)
        )
    ).all()
    return {row.id: row for row in rows}


async def seal(db: AsyncSession, entry: ActivityLog) -> None:
    """Bind captured before-values to the exact, database-normalized result.

    Called inside the action's transaction while its target locks are held.
    Flush then reload: the ORM may still hold, for example, -12.345 after
    PostgreSQL has stored -12.35. Only the persisted state is a valid fence.
    """
    await db.flush()
    grouped, invalid = _group_changes(entry.changes)
    rows = await _locked_targets(db, entry.household_id, grouped)
    if invalid or rows.keys() != grouped.keys():
        raise ValueError("Cannot record Undo for missing or out-of-household targets")
    versions = {identifier: _post_action_version(row) for identifier, row in rows.items()}
    entry.changes = [
        {**change, "after_version": versions[uuid.UUID(str(change["transaction_id"]))]}
        for change in entry.changes
    ]


def _restore_values(changes: list[dict]) -> dict:
    """Decode the entire row's change set before assigning even its first field."""
    values = {}
    for change in changes:
        field = change.get("field")
        if field not in RESTORABLE or "before" not in change:
            raise ValueError("Unsupported Undo field")
        value = change["before"]
        if field == "category_id" and value is not None:
            value = uuid.UUID(str(value))
        elif field == "amount":
            if isinstance(value, bool):
                raise ValueError("Invalid Undo amount")
            value = Decimal(str(value))
            if (
                not value.is_finite() or abs(value) >= Decimal("10000000000000000")
                or value != value.quantize(Decimal("0.01"))
            ):
                raise ValueError("Invalid Undo amount")
        elif field in {"is_transfer", "excluded_from_budget", "reviewed"}:
            if not isinstance(value, bool):
                raise ValueError("Invalid Undo flag")
        elif value is not None:
            limit = Transaction.__table__.c[field].type.length
            if not isinstance(value, str) or (limit is not None and len(value) > limit):
                raise ValueError("Invalid Undo text")
        if field in values and values[field] != value:
            raise ValueError("Conflicting Undo values")
        values[field] = value
    return values


async def undoable(
    db: AsyncSession, household_id: uuid.UUID, now: datetime | None = None,
    *, lock: bool = False,
) -> ActivityLog | None:
    """
    The most recent action that can still be put back.

    Only the latest: undoing something older would silently discard everything
    done after it.
    """
    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(hours=UNDO_WINDOW_HOURS)
    query = (
        select(ActivityLog)
        .where(
            ActivityLog.household_id == household_id,
            ActivityLog.undone_at.is_(None),
            ActivityLog.created_at >= cutoff,
        )
        .order_by(ActivityLog.created_at.desc(), ActivityLog.id.desc())
        .limit(1)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def apply_undo(
    db: AsyncSession, entry: ActivityLog
) -> dict[str, int]:
    """
    Put the recorded values back.

    A transaction edited by hand since the action is left alone: their change
    is newer and more deliberate than the one being reversed.
    """
    grouped, invalid = _group_changes(entry.changes)
    rows = await _locked_targets(db, entry.household_id, grouped)
    ready = {}
    restored, skipped, unverifiable = 0, invalid, invalid
    # Validate every row before mutating any. Multiple captured fields share a
    # single fence, so restoring the first cannot invalidate its siblings.
    for identifier, changes in grouped.items():
        transaction = rows.get(identifier)
        if transaction is None:
            # Deleted since. Nothing to put back.
            skipped += len(changes)
            continue
        if any(
            not isinstance(change.get("after_version"), str)
            or not change["after_version"].startswith("v1:")
            for change in changes
        ):
            # Records from the preceding 24 hours may predate fences. Never
            # infer a post-action state from today's values or old timestamps.
            skipped += len(changes)
            unverifiable += len(changes)
            continue
        version = _post_action_version(transaction)
        if any(change["after_version"] != version for change in changes):
            skipped += len(changes)
            continue
        try:
            ready[identifier] = _restore_values(changes)
        except (ValueError, TypeError, InvalidOperation):
            skipped += len(changes)
            unverifiable += len(changes)

    # A formerly used category can have been deleted without changing the
    # current transaction. Check and retain its FK target before any writes,
    # rather than failing halfway through a batch or linking another ledger.
    category_ids = {values["category_id"] for values in ready.values() if values.get("category_id")}
    categories = set((await db.scalars(
        select(Category.id).where(
            Category.id.in_(category_ids), Category.household_id == entry.household_id,
        ).order_by(Category.id).with_for_update(read=True, key_share=True)
    )).all()) if category_ids else set()
    applicable = {}
    for identifier, values in ready.items():
        if values.get("category_id") and values["category_id"] not in categories:
            skipped += len(grouped[identifier])
            continue
        applicable[identifier] = values
    for identifier, values in applicable.items():
        for field, value in values.items():
            setattr(rows[identifier], field, value)
        restored += len(grouped[identifier])

    entry.undone_at = datetime.now(timezone.utc)
    return {"restored": restored, "skipped": skipped, "skipped_unverifiable": unverifiable}
