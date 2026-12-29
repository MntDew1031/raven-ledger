import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Account,
    AccountKind,
    NetWorthAccountSnapshot,
    NetWorthSnapshot,
)


async def record_net_worth_snapshot(
    db: AsyncSession,
    household_id: uuid.UUID,
    snapshot_date: date | None = None,
) -> None:
    effective_date = snapshot_date or date.today()
    accounts = (
        await db.scalars(select(Account).where(Account.household_id == household_id))
    ).all()
    # Balances are signed: a positive card balance is a credit, not debt.
    # Keep credits in assets rather than netting them against other debts.
    assets = sum(
        (
            (
                Decimal(account.current_balance)
                if account.kind == AccountKind.asset
                else max(Decimal(account.current_balance), Decimal("0.00"))
            )
            for account in accounts
            if not account.is_hidden
        ),
        Decimal("0.00"),
    )
    liabilities = sum(
        (
            max(-Decimal(account.current_balance), Decimal("0.00"))
            for account in accounts
            if not account.is_hidden and account.kind == AccountKind.liability
        ),
        Decimal("0.00"),
    )
    statement = insert(NetWorthSnapshot).values(
        household_id=household_id,
        snapshot_date=effective_date,
        assets=assets,
        liabilities=liabilities,
        net_worth=assets - liabilities,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[
            NetWorthSnapshot.household_id,
            NetWorthSnapshot.snapshot_date,
        ],
        set_={
            "assets": statement.excluded.assets,
            "liabilities": statement.excluded.liabilities,
            "net_worth": statement.excluded.net_worth,
        },
    )
    await db.execute(statement)
    # One aggregate row and its account evidence are one snapshot. Replacing
    # the same day's detail keeps retries/idempotent syncs from duplicating it.
    await db.execute(
        delete(NetWorthAccountSnapshot).where(
            NetWorthAccountSnapshot.household_id == household_id,
            NetWorthAccountSnapshot.snapshot_date == effective_date,
        )
    )
    db.add_all(
        [
            NetWorthAccountSnapshot(
                household_id=household_id,
                snapshot_date=effective_date,
                account_id=account.id,
                account_name=account.name,
                kind=account.kind,
                account_type=account.type,
                balance=account.current_balance,
                contribution=Decimal(account.current_balance),
                is_manual=account.is_manual,
                included=not account.is_hidden,
            )
            for account in accounts
        ]
    )
