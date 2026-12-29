"""Forecast contracts: detected bill signs, configured paydays, shared income.

PostgreSQL cases use only a new disposable database when
RAVEN_TEST_DATABASE_URL is explicitly configured.
"""

import asyncio
import os
import unittest
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.budgets import budget_income_fields
from app.models import (
    Account, AccountKind, AccountType, Budget, BudgetLine, Category,
    CategoryGroup, Household, IncomeSource, IncomeSourceMatch, PayCadence,
    RecurringItem, Transaction,
)
from app.schemas import BudgetForecastRequest
from app.services import budget_forecast, forecast
from app.services.income import adaptive_income_breakdown, month_breakdown
from app.services.recurring import evaluate_group


@pytest.mark.parametrize("legacy_negative", [False, True])
def test_detected_bill_reduces_cash_and_safe_to_spend(legacy_negative):
    detection = evaluate_group(
        [date(2026, 7, 4), date(2026, 8, 4), date(2026, 9, 4)],
        [Decimal("-10.00")] * 3,
    )
    assert detection is not None
    assert detection.average_amount == Decimal("10.00")
    stored_amount = -detection.average_amount if legacy_negative else detection.average_amount
    bill = RecurringItem(
        display_name="Streaming Service", direction="outflow", cadence=detection.cadence,
        next_due=date(2026, 10, 4), average_amount=stored_amount,
    )
    db = AsyncMock()
    db.scalars.side_effect = [
        SimpleNamespace(all=lambda: []),
        SimpleNamespace(all=lambda: [bill]),
        SimpleNamespace(all=lambda: [Decimal("10000.00")]),
    ]

    result = asyncio.run(forecast.build(db, uuid.uuid4(), date(2026, 10, 3), days=7))

    assert result["balance"] == "10000.00"
    assert result["safe_to_spend"] == "9990.00"
    assert result["committed_before_payday"] == "-10.00"
    assert result["timeline"][1]["balance"] == "9990.00"
    assert result["low_point"]["balance"] == "9990.00"
    assert bill.average_amount == stored_amount


def test_stale_detected_bills_do_not_become_confident_future_commitments():
    stale = RecurringItem(id=uuid.uuid4(), display_name="Old subscription", cadence="monthly",
        last_seen=date(2026, 6, 1), next_due=date(2026, 7, 1), average_amount=Decimal("200"))
    current = RecurringItem(id=uuid.uuid4(), display_name="Current subscription", cadence="monthly",
        last_seen=date(2026, 9, 24), next_due=date(2026, 10, 24), average_amount=Decimal("15"))
    db = AsyncMock()
    db.scalars.side_effect = [SimpleNamespace(all=lambda: []), SimpleNamespace(all=lambda: [stale, current]),
                             SimpleNamespace(all=lambda: [Decimal("1000")])]
    result = asyncio.run(forecast.build(db, uuid.uuid4(), date(2026, 10, 23), days=7))
    assert result["safe_to_spend"] == "985.00"
    assert result["stale_patterns_excluded"] == 1
    assert [item["label"] for item in result["bills_before_payday"]] == ["Current subscription"]
    assert result["bills_before_payday"][0]["is_estimate"] is True
    assert result["as_of_date"] == "2026-10-23"


@pytest.mark.parametrize(
    ("cadence", "anchor", "expected"),
    [
        (PayCadence.biweekly, date(2026, 10, 2), [16, 30]),
        (PayCadence.biweekly, date(2026, 11, 13), [16, 30]),
        (PayCadence.weekly, date(2026, 10, 2), [9, 16, 23, 30]),
    ],
)
def test_paydays_follow_configured_anchor_including_a_future_known_payday(cadence, anchor, expected):
    source = IncomeSource(
        name="Synthetic pay", amount=Decimal("2000"), cadence=cadence,
        first_paid_on=anchor, is_active=True,
        created_at=datetime(2026, 10, 3, tzinfo=timezone.utc),
    )

    payments = forecast.paydays_for(source, date(2026, 10, 4), date(2026, 10, 31))

    assert [day.day for day, _ in payments] == expected
    assert all(amount == Decimal("2000") for _, amount in payments)
    assert source.first_paid_on == anchor


@unittest.skipUnless(os.environ.get("RAVEN_TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class TestScenarioForecastIncome(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        supplied = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.database_name = f"raven_forecast_test_{uuid.uuid4().hex}"
        self.admin = create_async_engine(supplied, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        async with self.admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{self.database_name}"'))
        self.engine = create_async_engine(supplied.set(database=self.database_name), poolclass=NullPool)
        self.addAsyncCleanup(self._remove_database)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            raw = await connection.get_raw_connection()
            schema = Path(__file__).resolve().parents[2] / "database" / "schema.sql"
            await raw.driver_connection.execute(schema.read_text())

        self.household_id, self.account_id = uuid.uuid4(), uuid.uuid4()
        self.source_id, self.paycheck_id = uuid.uuid4(), uuid.uuid4()
        self.income_category_id, self.expense_category_id = uuid.uuid4(), uuid.uuid4()
        async with self.sessions() as db:
            db.add(Household(id=self.household_id, name="Synthetic forecast household"))
            await db.flush()
            income_group = CategoryGroup(household_id=self.household_id, name="Income", is_income=True)
            expense_group = CategoryGroup(household_id=self.household_id, name="Expenses")
            db.add_all([income_group, expense_group])
            await db.flush()
            db.add_all([
                Account(id=self.account_id, household_id=self.household_id, name="Checking",
                        kind=AccountKind.asset, type=AccountType.checking, current_balance=Decimal("3000")),
                Category(id=self.income_category_id, household_id=self.household_id,
                         group_id=income_group.id, name="Pay and gifts"),
                Category(id=self.expense_category_id, household_id=self.household_id,
                         group_id=expense_group.id, name="Groceries"),
                IncomeSource(id=self.source_id, household_id=self.household_id, name="Salary",
                             amount=Decimal("2000"), cadence=PayCadence.biweekly,
                             first_paid_on=date(2026, 10, 2)),
            ])
            self.budget = Budget(household_id=self.household_id, month=date(2026, 10, 1),
                                 expected_income=Decimal("4000"), extra_paycheque=False)
            db.add(self.budget)
            await db.flush()
            db.add_all([
                Transaction(id=self.paycheck_id, household_id=self.household_id,
                            account_id=self.account_id, category_id=self.income_category_id,
                            merchant_name="Synthetic payroll", normalized_merchant="synthetic payroll",
                            original_description="Synthetic payroll", amount=Decimal("4000"),
                            posted_date=date(2026, 10, 2)),
                Transaction(household_id=self.household_id, account_id=self.account_id,
                            category_id=self.income_category_id, original_description="Gift",
                            amount=Decimal("50"), posted_date=date(2026, 10, 3)),
                BudgetLine(budget_id=self.budget.id, category_id=self.expense_category_id,
                           planned_amount=Decimal("500")),
            ])
            await db.flush()
            db.add(IncomeSourceMatch(household_id=self.household_id, income_source_id=self.source_id,
                                     sample_transaction_id=self.paycheck_id,
                                     merchant_key="synthetic payroll", sample_label="Synthetic payroll"))
            await db.commit()

    async def _remove_database(self):
        await self.engine.dispose()
        async with self.admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{self.database_name}"'))
        await self.admin.dispose()

    def payload(self, months=1):
        return BudgetForecastRequest.model_validate({
            "start_month": "2026-10", "months": months,
            "starting_balance": {"account_id": self.account_id},
        })

    async def test_forecast_matches_budget_paycheck_overage_and_one_time_reserve(self):
        async with self.sessions() as db:
            for one_time in (Decimal("0"), Decimal("50")):
                with self.subTest(one_time=one_time):
                    saved = await db.get(Budget, self.budget.id)
                    saved.additional_income = one_time
                    await db.flush()
                    breakdown = await month_breakdown(db, self.household_id, saved.month, False)
                    adaptive = await adaptive_income_breakdown(
                        db, self.household_id, saved.month, breakdown, one_time,
                    )
                    budget_income = budget_income_fields(
                        breakdown, saved.expected_income, one_time_income=one_time,
                        adaptive_breakdown=adaptive,
                    )
                    result = await budget_forecast.build(db, self.household_id, self.payload())
                    row = result["rows"][0]
                    self.assertEqual(budget_income["month_expected_income"], Decimal("6050"))
                    self.assertEqual(row["expected_income"], budget_income["month_expected_income"])
                    self.assertEqual(row["recorded_income"], Decimal("4050"))
                    self.assertIn("recorded", row["sources"]["expected_income"])
                    self.assertEqual(row["running_balance"], Decimal("8550"))
                    self.assertEqual(result["starting_balance"]["amount"], Decimal("3000"))
                    self.assertIn("full monthly plans", result["basis_notice"])
                    self.assertIn("not a remaining-cash projection", result["basis_notice"])

    async def test_pending_mapped_paycheck_does_not_raise_forecast(self):
        async with self.sessions() as db:
            paycheck = await db.get(Transaction, self.paycheck_id)
            paycheck.pending = True
            await db.flush()
            result = await budget_forecast.build(db, self.household_id, self.payload())
        self.assertEqual(result["rows"][0]["expected_income"], Decimal("4050"))
        self.assertEqual(result["rows"][0]["recorded_income"], Decimal("50"))

    async def test_unmapped_earner_reserve_still_prevents_the_gift_from_increasing_income(self):
        async with self.sessions() as db:
            db.add(IncomeSource(household_id=self.household_id, name="Unmapped salary",
                                amount=Decimal("1000"), cadence=PayCadence.monthly))
            await db.flush()
            result = await budget_forecast.build(db, self.household_id, self.payload())
        row = result["rows"][0]
        self.assertEqual(row["recurring_income"], Decimal("5000"))
        self.assertEqual(row["recorded_income"], Decimal("4050"))
        # The mapped paycheck adds 2000; the unmatched 50 gift is still covered
        # by the existing 1000 unmapped-payroll reserve, exactly as on Budget.
        self.assertEqual(row["expected_income"], Decimal("7000"))

    async def test_copied_budget_lines_are_read_once_without_changing_monthly_plans(self):
        statements = []

        def capture(_conn, _cursor, statement, _parameters, _context, _many):
            if "FROM budget_lines" in statement and "WHERE budget_lines.budget_id =" in statement:
                statements.append(statement)

        event.listen(self.engine.sync_engine, "before_cursor_execute", capture)
        try:
            async with self.sessions() as db:
                result = await budget_forecast.build(db, self.household_id, self.payload(months=3))
                self.assertEqual([row["planned_discretionary_spending"] for row in result["rows"]],
                                 [Decimal("500")] * 3)
                self.assertEqual(len(statements), 1)

                december = Budget(household_id=self.household_id, month=date(2026, 12, 1),
                                  expected_income=Decimal("6000"), extra_paycheque=True)
                db.add(december)
                await db.flush()
                db.add(BudgetLine(budget_id=december.id, category_id=self.expense_category_id,
                                  planned_amount=Decimal("700")))
                await db.flush()
                statements.clear()
                result = await budget_forecast.build(db, self.household_id, self.payload(months=4))
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", capture)
        self.assertEqual([row["planned_discretionary_spending"] for row in result["rows"]],
                         [Decimal("500"), Decimal("500"), Decimal("700"), Decimal("700")])
        self.assertEqual([row["recurring_income"] for row in result["rows"]],
                         [Decimal("4000"), Decimal("4000"), Decimal("6000"), Decimal("4000")])
        self.assertEqual(len(statements), 2)
