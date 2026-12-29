"""Credit-card reserve labels agree with real PostgreSQL budget attribution.

Set ``RAVEN_TEST_DATABASE_URL`` to a disposable PostgreSQL server. The test
creates and drops its own randomly named database; it never opens the Raven
household database.
"""

import os
import unittest
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models import (
    Account,
    AccountKind,
    AccountType,
    Budget,
    BudgetLine,
    BudgetMode,
    Category,
    CategoryGroup,
    Household,
    Transaction,
)
from app.services.cards import statement_obligations


@unittest.skipUnless(
    os.environ.get("RAVEN_TEST_DATABASE_URL"),
    "requires an explicitly configured disposable PostgreSQL server",
)
class TestCardReservePersistence(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        supplied = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.database_name = f"raven_card_test_{uuid.uuid4().hex}"
        self.admin = create_async_engine(supplied, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        async with self.admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{self.database_name}"'))
        self.engine = create_async_engine(
            supplied.set(database=self.database_name), poolclass=NullPool
        )
        self.addAsyncCleanup(self._remove_database)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            raw = await connection.get_raw_connection()
            schema = Path(__file__).resolve().parents[2] / "database" / "schema.sql"
            await raw.driver_connection.execute(schema.read_text())

    async def _remove_database(self):
        await self.engine.dispose()
        assert self.database_name.startswith("raven_card_test_")
        async with self.admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{self.database_name}" WITH (FORCE)'))
        await self.admin.dispose()

    async def test_cross_month_statement_is_not_subtracted_twice(self):
        household_id = uuid.uuid4()
        card_id = uuid.uuid4()
        group_id = uuid.uuid4()
        funded_id = uuid.uuid4()
        zero_line_id = uuid.uuid4()
        shifted_id = uuid.uuid4()
        budget_id = uuid.uuid4()

        async with self.sessions() as db:
            db.add(Household(id=household_id, name="Synthetic card household"))
            await db.flush()
            db.add_all(
                [
                    Account(
                        id=card_id,
                        household_id=household_id,
                        name="Fixture Card",
                        type=AccountType.credit,
                        kind=AccountKind.liability,
                        statement_day=8,
                        current_balance=Decimal("-335.00"),
                    ),
                    CategoryGroup(
                        id=group_id,
                        household_id=household_id,
                        name="Spending",
                    ),
                    Budget(
                        id=budget_id,
                        household_id=household_id,
                        month=date(2026, 8, 1),
                    ),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    Category(
                        id=funded_id,
                        household_id=household_id,
                        group_id=group_id,
                        name="Funded",
                    ),
                    Category(
                        id=zero_line_id,
                        household_id=household_id,
                        group_id=group_id,
                        name="Zero line",
                    ),
                    Category(
                        id=shifted_id,
                        household_id=household_id,
                        group_id=group_id,
                        name="Shifted back",
                        budget_month_offset=-1,
                    ),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    BudgetLine(
                        budget_id=budget_id,
                        category_id=funded_id,
                        planned_amount=Decimal("300.00"),
                    ),
                    BudgetLine(
                        budget_id=budget_id,
                        category_id=zero_line_id,
                        planned_amount=Decimal("0.00"),
                        rollover_amount=Decimal("25.00"),
                    ),
                    Transaction(
                        household_id=household_id,
                        account_id=card_id,
                        category_id=funded_id,
                        posted_date=date(2026, 7, 20),
                        amount=Decimal("-100.00"),
                        original_description="Earlier budget month",
                    ),
                    Transaction(
                        household_id=household_id,
                        account_id=card_id,
                        category_id=funded_id,
                        posted_date=date(2026, 8, 2),
                        amount=Decimal("-200.00"),
                        original_description="Funded current spending",
                    ),
                    Transaction(
                        household_id=household_id,
                        account_id=card_id,
                        category_id=zero_line_id,
                        posted_date=date(2026, 8, 3),
                        amount=Decimal("-25.00"),
                        original_description="Zero-line spending",
                    ),
                    Transaction(
                        household_id=household_id,
                        account_id=card_id,
                        posted_date=date(2026, 8, 4),
                        amount=Decimal("-10.00"),
                        original_description="Uncategorized spending",
                    ),
                    Transaction(
                        household_id=household_id,
                        account_id=card_id,
                        category_id=shifted_id,
                        posted_date=date(2026, 9, 2),
                        amount=Decimal("-50.00"),
                        original_description="Posted later, budgeted in August",
                    ),
                ]
            )
            await db.commit()

        async with self.sessions() as db:
            response = await statement_obligations(
                db, household_id, date(2026, 8, 1), date(2026, 8, 9)
            )

        self.assertEqual(response["due_total"], Decimal("335.00"))
        self.assertEqual(response["unpaid_total"], Decimal("335.00"))
        self.assertEqual(response["unbudgeted_total"], Decimal("100.00"))
        self.assertEqual(response["category_spending_already_reserved"], Decimal("235.00"))
        self.assertEqual(response["card_payment_due_this_month"], Decimal("335.00"))
        self.assertEqual(response["card_payment_unfunded"], Decimal("100.00"))
        self.assertEqual(response["new_unbudgeted_card_spending"], Decimal("60.00"))
        self.assertIn(
            "Only card_payment_unfunded",
            response["avoid_double_counting_notice"],
        )

    async def test_legacy_flex_amount_cannot_fund_card_spending_without_category_lines(self):
        household_id = uuid.uuid4()
        card_id = uuid.uuid4()
        category_id = uuid.uuid4()
        group_id = uuid.uuid4()

        async with self.sessions() as db:
            db.add(Household(id=household_id, name="Synthetic flex household"))
            await db.flush()
            db.add_all(
                [
                    Account(
                        id=card_id,
                        household_id=household_id,
                        name="Flex Card",
                        type=AccountType.credit,
                        kind=AccountKind.liability,
                        current_balance=Decimal("-40.00"),
                    ),
                    CategoryGroup(
                        id=group_id,
                        household_id=household_id,
                        name="Spending",
                    ),
                    Budget(
                        household_id=household_id,
                        month=date(2026, 8, 1),
                        mode=BudgetMode.flex,
                        flex_amount=Decimal("500.00"),
                    ),
                ]
            )
            await db.flush()
            db.add(
                Category(
                    id=category_id,
                    household_id=household_id,
                    group_id=group_id,
                    name="Any flex spending",
                )
            )
            await db.flush()
            db.add(
                Transaction(
                    household_id=household_id,
                    account_id=card_id,
                    category_id=category_id,
                    posted_date=date(2026, 8, 2),
                    amount=Decimal("-40.00"),
                    original_description="Flex-funded card purchase",
                )
            )
            await db.commit()

            response = await statement_obligations(
                db, household_id, date(2026, 8, 1), date(2026, 8, 9)
            )

        self.assertEqual(response["new_unbudgeted_card_spending"], Decimal("40.00"))
