"""Dated projections and oldest-first card payments, using disposable data."""

import os
import unittest
import uuid
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models import (
    Account, AccountKind, AccountType, Budget, BudgetLine, Category, CategoryGroup,
    Household, IncomeSource, IncomeSourceMatch, PayCadence, Transaction,
)
from app.schemas import BudgetForecastRequest
from app.services.budget_forecast import build
from app.services.cards import allocate_card_history, statement_obligations


def test_prepaid_refunds_are_credits_not_payments_regardless_of_order():
    def entry(amount, transfer=False):
        return SimpleNamespace(amount=D(amount), posted_date=date(2026, 8, 1),
                               budget_month=date(2026, 8, 1), is_transfer=transfer, id=uuid.uuid4())
    for entries in ([entry("100"), entry("-200")], [entry("-200"), entry("100")]):
        lots, difference = allocate_card_history(entries, D("0"), D("100"))
        assert sum(lot["remaining"] for lot in lots) == D("100")
        assert sum(lot["paid"] for lot in lots) == D("0")
        assert difference == 0
    lots, _ = allocate_card_history([entry("100", True), entry("-200")], D("0"), D("100"))
    assert sum(lot["paid"] for lot in lots) == D("100")


@unittest.skipUnless(os.environ.get("RAVEN_TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class TestDatedFinancialPlanning(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        supplied = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.database_name = f"raven_dated_test_{uuid.uuid4().hex}"
        self.admin = create_async_engine(supplied, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        async with self.admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{self.database_name}"'))
        self.engine = create_async_engine(supplied.set(database=self.database_name), poolclass=NullPool)
        self.addAsyncCleanup(self._remove_database)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            raw = await connection.get_raw_connection()
            await raw.driver_connection.execute((Path(__file__).resolve().parents[2] / "database/schema.sql").read_text())
        self.household = uuid.uuid4()
        async with self.sessions() as db:
            db.add(Household(id=self.household, name="Synthetic dated planning", timezone="America/New_York"))
            await db.commit()

    async def _remove_database(self):
        await self.engine.dispose()
        assert self.database_name.startswith("raven_dated_test_")
        async with self.admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{self.database_name}" WITH (FORCE)'))
        await self.admin.dispose()

    def entry(self, account, day, amount, **kwargs):
        return Transaction(household_id=self.household, account_id=account,
                           posted_date=day, amount=D(amount), original_description="Synthetic entry", **kwargs)

    async def test_exact_rent_payment_preserves_current_month_funding_in_either_insert_order(self):
        for payment_first in (False, True):
            with self.subTest(payment_first=payment_first):
                async with self.sessions() as db:
                    group = CategoryGroup(household_id=self.household, name="Synthetic expenses")
                    card = Account(household_id=self.household, name="Synthetic Rewards Card",
                        kind=AccountKind.liability, type=AccountType.credit,
                        statement_day=25, current_balance=D("-1400.00"))
                    db.add_all([group, card])
                    await db.flush()
                    housing = Category(household_id=self.household, group_id=group.id,
                                       name="Housing", budget_month_offset=-1)
                    ordinary = Category(household_id=self.household, group_id=group.id, name="Ordinary")
                    db.add_all([housing, ordinary])
                    await db.flush()
                    rent = self.entry(card.id, date(2026, 8, 3), "-1500.00", category_id=housing.id)
                    payment = self.entry(card.id, date(2026, 8, 3), "1500.00", is_transfer=True)
                    db.add_all([
                        self.entry(card.id, date(2026, 7, 26), "-300.00", category_id=ordinary.id),
                        self.entry(card.id, date(2026, 8, 1), "-1200.00", category_id=ordinary.id),
                    ])
                    # Separate flushes force the database ordering to exercise both arrival orders.
                    db.add(payment if payment_first else rent)
                    await db.flush()
                    db.add(rent if payment_first else payment)
                    await db.flush()
                    result = await statement_obligations(db, self.household, date(2026, 8, 1), date(2026, 8, 26))
                    row = next(row for row in result["cards"] if row["account_id"] == card.id)
                    self.assertEqual(row["outstanding"], D("1400.00"))
                    self.assertEqual(row["unbudgeted"], D("200.00"))
                    self.assertEqual(result["unbudgeted_total"], D("200.00"))
                    self.assertEqual(result["card_payment_unfunded"], D("200.00"))
                    self.assertEqual(row["paid_amount"], D("1500.00"))
                    self.assertTrue(row["allocation_estimated"])
                    self.assertEqual(row["reconciliation_difference"], D("0"))
                    await db.rollback()

    async def test_old_statement_receives_preclose_and_later_payments_before_new_charges(self):
        async with self.sessions() as db:
            card = Account(household_id=self.household, name="Synthetic card", kind=AccountKind.liability,
                           type=AccountType.credit, statement_day=8, opening_balance=D("0"), current_balance=D("-800"))
            db.add(card)
            await db.flush()
            db.add_all([
                self.entry(card.id, date(2026, 6, 20), "-300"),
                self.entry(card.id, date(2026, 7, 20), "-200"),
                self.entry(card.id, date(2026, 8, 1), "-100"),
                self.entry(card.id, date(2026, 8, 3), "150", is_transfer=True),
                self.entry(card.id, date(2026, 8, 10), "50", is_transfer=True),
                self.entry(card.id, date(2026, 8, 12), "-400"),
                self.entry(card.id, date(2026, 8, 15), "1000", is_transfer=True, pending=True),
                self.entry(card.id, date(2026, 9, 10), "900", is_transfer=True),
            ])
            await db.flush()
            result = await statement_obligations(db, self.household, date(2026, 8, 1), date(2026, 8, 19))
            row = result["cards"][0]
            self.assertEqual((row["amount"], row["statement_outstanding"], row["prior_statement_outstanding"]),
                             (D("300"), D("300"), D("100")))
            self.assertEqual((row["paid_amount"], row["outstanding"], row["unbudgeted"]),
                             (D("0"), D("400"), D("300")))
            self.assertFalse(row["allocation_estimated"])
            db.add(self.entry(card.id, date(2026, 8, 20), "250", is_transfer=True))
            card.current_balance = D("-550")
            await db.flush()
            row = (await statement_obligations(db, self.household, date(2026, 8, 1), date(2026, 8, 20)))["cards"][0]
            self.assertEqual((row["statement_outstanding"], row["prior_statement_outstanding"], row["paid_amount"]),
                             (D("150"), D("0"), D("150")))
            self.assertEqual(row["unbudgeted"], D("50"))
            db.add(self.entry(card.id, date(2026, 8, 21), "100"))
            card.current_balance = D("-450")
            await db.flush()
            row = (await statement_obligations(db, self.household, date(2026, 8, 1), date(2026, 8, 21)))["cards"][0]
            self.assertEqual((row["statement_outstanding"], row["unbudgeted"]), (D("50"), D("0")))

    async def test_card_query_count_does_not_grow_with_number_of_cards(self):
        async with self.sessions() as db:
            db.add_all([Account(household_id=self.household, name=f"Card {index}", kind=AccountKind.liability,
                               type=AccountType.credit, statement_day=8, opening_balance=D("0"), current_balance=D("0"))
                        for index in range(7)])
            await db.commit()
        queries = []
        def capture(_conn, _cursor, statement, *_args):
            queries.append(statement)
        event.listen(self.engine.sync_engine, "before_cursor_execute", capture)
        try:
            async with self.sessions() as db:
                result = await statement_obligations(db, self.household, date(2026, 10, 1), date(2026, 10, 23))
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", capture)
        self.assertEqual(len(result["cards"]), 7)
        self.assertLessEqual(len(queries), 4, queries)

    async def test_remaining_projection_uses_completed_income_effective_month_and_card_reserve_once(self):
        async with self.sessions() as db:
            group = CategoryGroup(household_id=self.household, name="Spending")
            income_group = CategoryGroup(household_id=self.household, name="Income", is_income=True)
            checking = Account(household_id=self.household, name="Checking", kind=AccountKind.asset,
                               type=AccountType.checking, current_balance=D("3000"))
            card = Account(household_id=self.household, name="Card", kind=AccountKind.liability,
                           type=AccountType.credit, current_balance=D("-400"), opening_balance=D("0"), statement_day=8)
            source = IncomeSource(household_id=self.household, name="Pay", amount=D("2000"), cadence=PayCadence.semimonthly)
            db.add_all([group, income_group, checking, card, source])
            await db.flush()
            food = Category(household_id=self.household, group_id=group.id, name="Food")
            housing = Category(household_id=self.household, group_id=group.id, name="Housing", budget_month_offset=-1)
            gifts = Category(household_id=self.household, group_id=income_group.id, name="Gifts")
            budget = Budget(household_id=self.household, month=date(2026, 10, 1), expected_income=D("4000"), extra_paycheque=False)
            db.add_all([food, housing, gifts, budget])
            await db.flush()
            pay = self.entry(checking.id, date(2026, 10, 2), "2000", category_id=food.id,
                             merchant_name="Synthetic payroll", normalized_merchant="synthetic payroll")
            db.add_all([pay,
                self.entry(checking.id, date(2026, 10, 3), "50", category_id=gifts.id),
                self.entry(checking.id, date(2026, 10, 5), "-120", category_id=food.id),
                self.entry(checking.id, date(2026, 10, 2), "-1000", category_id=housing.id),
                self.entry(checking.id, date(2026, 9, 30), "-200", category_id=food.id, budget_month=date(2026, 10, 1)),
                self.entry(card.id, date(2026, 10, 20), "-400", category_id=food.id),
                self.entry(checking.id, date(2026, 10, 25), "-80", category_id=food.id),
                self.entry(checking.id, date(2026, 10, 10), "-90", category_id=food.id, pending=True),
                self.entry(checking.id, date(2026, 10, 30), "9000", category_id=food.id,
                           merchant_name="Synthetic payroll", normalized_merchant="synthetic payroll"),
                BudgetLine(budget_id=budget.id, category_id=food.id, planned_amount=D("500")),
                BudgetLine(budget_id=budget.id, category_id=housing.id, planned_amount=D("1000")),
            ])
            await db.flush()
            db.add(IncomeSourceMatch(household_id=self.household, income_source_id=source.id,
                                    sample_transaction_id=pay.id, merchant_key="synthetic payroll", sample_label="Synthetic payroll"))
            await db.commit()
            payload = BudgetForecastRequest(start_month="2026-10", months=2,
                starting_balance={"account_id": checking.id}, basis="remaining_from_today")
            with patch("app.services.budget_forecast.today_in", return_value=date(2026, 10, 23)):
                result = await build(db, self.household, payload)
            first, second = result["rows"]
            self.assertEqual(first["completed_income"], D("2050"))
            self.assertEqual(first["remaining_expected_income"], D("2000"))
            self.assertEqual(first["completed_budget_spending"], D("720"))
            self.assertEqual(first["remaining_planned_spending"], D("1000"))
            self.assertEqual(first["opening_card_reserve"], D("400"))
            self.assertEqual(first["running_balance"], D("3600"))
            self.assertEqual(second["opening_card_reserve"], D("0"))
            self.assertEqual(result["as_of_date"], date(2026, 10, 23))
            self.assertIn("unbilled", result["basis_notice"])
            for change in [
                {"start_month": "2026-09"}, {"include_categories": [food.id]},
                {"events": [{"month": "2026-10", "label": "Already done", "amount": "10", "occurs_on": "2026-10-20"}]},
                {"events": [{"month": "2026-10", "label": "Undated", "amount": "10"}]},
            ]:
                invalid = BudgetForecastRequest.model_validate({**payload.model_dump(), **change})
                with patch("app.services.budget_forecast.today_in", return_value=date(2026, 10, 23)):
                    with self.assertRaises(HTTPException):
                        await build(db, self.household, invalid)
