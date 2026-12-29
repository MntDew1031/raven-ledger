"""Explain aggregate net-worth movement using per-account snapshot evidence."""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import NetWorthAccountSnapshot, NetWorthSnapshot


async def _snapshot_on_or_before(
    db: AsyncSession,
    household_id: uuid.UUID,
    before: date | None,
    *,
    earlier_than: date | None = None,
) -> NetWorthSnapshot | None:
    query = select(NetWorthSnapshot).where(
        NetWorthSnapshot.household_id == household_id
    )
    if before is not None:
        query = query.where(NetWorthSnapshot.snapshot_date <= before)
    if earlier_than is not None:
        query = query.where(NetWorthSnapshot.snapshot_date < earlier_than)
    return await db.scalar(query.order_by(NetWorthSnapshot.snapshot_date.desc()).limit(1))


async def _account_rows(
    db: AsyncSession,
    household_id: uuid.UUID,
    snapshot_date: date,
) -> list[NetWorthAccountSnapshot]:
    return (
        await db.scalars(
            select(NetWorthAccountSnapshot).where(
                NetWorthAccountSnapshot.household_id == household_id,
                NetWorthAccountSnapshot.snapshot_date == snapshot_date,
            )
        )
    ).all()


def _render(row: NetWorthAccountSnapshot, change: Decimal) -> dict:
    return {
        "account_id": row.account_id,
        "account_name": row.account_name,
        "kind": row.kind,
        "account_type": row.account_type,
        "is_manual": row.is_manual,
        "net_worth_change": change,
    }


async def build(
    db: AsyncSession,
    household_id: uuid.UUID,
    *,
    start: date | None = None,
    end: date | None = None,
) -> dict:
    finish = await _snapshot_on_or_before(db, household_id, end)
    if finish is None:
        return {
            "breakdown_available": False,
            "start": None,
            "end": None,
            "warning": "No net-worth snapshots are available.",
        }
    beginning = (
        await _snapshot_on_or_before(db, household_id, start)
        if start is not None
        else await _snapshot_on_or_before(
            db,
            household_id,
            None,
            earlier_than=finish.snapshot_date,
        )
    )
    if beginning is None:
        return {
            "breakdown_available": False,
            "start": None,
            "end": finish.snapshot_date,
            "warning": "A prior net-worth snapshot is required for comparison.",
        }

    before_rows = await _account_rows(db, household_id, beginning.snapshot_date)
    after_rows = await _account_rows(db, household_id, finish.snapshot_date)
    total_change = Decimal(finish.net_worth) - Decimal(beginning.net_worth)
    if not before_rows or not after_rows:
        return {
            "breakdown_available": False,
            "start": beginning.snapshot_date,
            "end": finish.snapshot_date,
            "summary": {
                "assets_change": Decimal(finish.assets) - Decimal(beginning.assets),
                "liabilities_change": Decimal(finish.liabilities)
                - Decimal(beginning.liabilities),
                "net_worth_change": total_change,
            },
            "warning": (
                "One or both snapshots predate account-level evidence; the "
                "aggregate change is known but its cause cannot be reconstructed."
            ),
        }

    before = {row.account_id: row for row in before_rows if row.included}
    after = {row.account_id: row for row in after_rows if row.included}
    newly_included = []
    excluded = []
    existing = []
    new_total = Decimal("0.00")
    excluded_total = Decimal("0.00")
    existing_total = Decimal("0.00")
    manual_total = Decimal("0.00")
    synced_total = Decimal("0.00")

    for account_id, row in after.items():
        prior = before.get(account_id)
        if prior is None:
            change = Decimal(row.contribution)
            newly_included.append(_render(row, change))
            new_total += change
        else:
            change = Decimal(row.contribution) - Decimal(prior.contribution)
            existing.append(
                {
                    **_render(row, change),
                    "starting_contribution": prior.contribution,
                    "ending_contribution": row.contribution,
                    "change_source": "manual edit" if row.is_manual else "sync or market",
                }
            )
            existing_total += change
        if row.is_manual:
            manual_total += change
        elif prior is not None:
            synced_total += change

    for account_id, row in before.items():
        if account_id in after:
            continue
        change = -Decimal(row.contribution)
        excluded.append(_render(row, change))
        excluded_total += change
        if row.is_manual:
            manual_total += change

    return {
        "breakdown_available": True,
        "start": beginning.snapshot_date,
        "end": finish.snapshot_date,
        "summary": {
            "assets_change": Decimal(finish.assets) - Decimal(beginning.assets),
            "liabilities_change": Decimal(finish.liabilities)
            - Decimal(beginning.liabilities),
            "net_worth_change": total_change,
            "existing_account_balance_change": existing_total,
            "newly_included_account_effect": new_total,
            "excluded_account_effect": excluded_total,
            "recognition_change": new_total + excluded_total,
            "manual_account_effect": manual_total,
            "sync_or_market_effect": synced_total,
        },
        "newly_included_accounts": newly_included,
        "excluded_accounts": excluded,
        "existing_account_balance_changes": existing,
        "notice": (
            "Newly included or excluded accounts are bookkeeping recognition "
            "changes, not spending. Synced-account changes may combine market "
            "movement, interest, and provider balance updates."
        ),
    }
