"""Financial invariants, using synthetic data in per-test disposable databases."""

import importlib.util
import os
import unittest
import uuid
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.transactions import _transaction_response, _transaction_response_query, list_transactions
from app.models import (
    Account, AccountKind, AccountType, Household, IncomeSource, IncomeSourceMatch,
    NetWorthAccountSnapshot, NetWorthSnapshot, Transaction,
)
from app.services.cards import statement_obligations
from app.services.net_worth import record_net_worth_snapshot
from app.services.reporting import dashboard_summary
from app.services import transfers


@unittest.skipUnless(os.environ.get("RAVEN_TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class TestFinancialIntegrityPersistence(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        supplied = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.database_name = f"raven_integrity_test_{uuid.uuid4().hex}"
        self.admin = create_async_engine(supplied, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        async with self.admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{self.database_name}"'))
        self.engine = create_async_engine(supplied.set(database=self.database_name), poolclass=NullPool)
        self.addAsyncCleanup(self._remove_database)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            raw = await connection.get_raw_connection()
            schema = Path(__file__).resolve().parents[2] / "database/schema.sql"
            await raw.driver_connection.execute(schema.read_text())
        self.household_id = uuid.uuid4()
        async with self.sessions() as db:
            db.add(Household(id=self.household_id, name="Synthetic integrity household"))
            await db.commit()

    async def _remove_database(self):
        await self.engine.dispose()
        assert self.database_name.startswith("raven_integrity_test_")
        async with self.admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{self.database_name}" WITH (FORCE)'))
        await self.admin.dispose()

    async def _migration(self):
        path = Path(__file__).resolve().parents[1] / "migrations/versions/20260918_02_paycheck_income_matches.py"
        spec = importlib.util.spec_from_file_location("paycheck_migration", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        def upgrade(connection):
            with Operations.context(MigrationContext.configure(connection)):
                module.upgrade()
        async with self.engine.begin() as connection:
            await connection.run_sync(upgrade)

    async def test_migration_bootstrap_rerun_and_pre_paycheck_upgrade(self):
        await self._migration()
        await self._migration()
        async with self.engine.begin() as connection:
            await connection.execute(text("DROP TABLE income_source_matches"))
            await connection.execute(text("ALTER TABLE income_sources DROP CONSTRAINT uq_income_sources_id_household"))
        await self._migration()
        await self._migration()
        async with self.engine.connect() as connection:
            definition = await connection.scalar(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='income_sources'::regclass AND conname='uq_income_sources_id_household'"))
            self.assertEqual(definition, "UNIQUE (id, household_id)")
            self.assertEqual(await connection.scalar(text("SELECT count(*) FROM pg_constraint WHERE conrelid='income_source_matches'::regclass AND contype='f'")), 5)

    async def test_migration_rejects_wrong_same_named_constraint(self):
        async with self.engine.begin() as connection:
            await connection.execute(text("DROP TABLE income_source_matches"))
            await connection.execute(text("ALTER TABLE income_sources DROP CONSTRAINT uq_income_sources_id_household"))
            await connection.execute(text("ALTER TABLE income_sources ADD CONSTRAINT uq_income_sources_id_household UNIQUE (id)"))
        with self.assertRaisesRegex(Exception, "unexpected definition"):
            await self._migration()

    async def test_migration_does_not_swallow_unrelated_same_named_index(self):
        async with self.engine.begin() as connection:
            await connection.execute(text("DROP TABLE income_source_matches"))
            await connection.execute(text("ALTER TABLE income_sources DROP CONSTRAINT uq_income_sources_id_household"))
            await connection.execute(text("CREATE INDEX uq_income_sources_id_household ON income_sources (name)"))
        with self.assertRaisesRegex(Exception, "already exists"):
            await self._migration()

    async def test_card_credit_is_an_asset_and_not_debt_in_dashboard_and_snapshots(self):
        async with self.sessions() as db:
            other_household = Household(name="Other synthetic household")
            db.add(other_household)
            await db.flush()
            for name, kind, balance, hidden, household in [
                ("Cash", AccountKind.asset, "500", False, self.household_id),
                ("Card credit", AccountKind.liability, "100", False, self.household_id),
                ("Card debt", AccountKind.liability, "-200", False, self.household_id),
                ("Hidden credit", AccountKind.liability, "1000", True, self.household_id),
                ("Other credit", AccountKind.liability, "9000", False, other_household.id),
            ]:
                db.add(Account(household_id=household, name=name, kind=kind,
                    type=AccountType.credit if kind == AccountKind.liability else AccountType.checking,
                    current_balance=D(balance), is_hidden=hidden))
            await db.flush()
            summary = await dashboard_summary(db, self.household_id, date(2026, 8, 1))
            self.assertEqual((summary.assets, summary.liabilities, summary.net_worth, summary.reserved),
                             (D("600"), D("200"), D("400"), D("200")))
            await record_net_worth_snapshot(db, self.household_id, date(2026, 8, 1))
            await db.flush()
            snapshot = await db.scalar(select(NetWorthSnapshot))
            self.assertEqual((snapshot.assets, snapshot.liabilities, snapshot.net_worth),
                             (D("600"), D("200"), D("400")))
            evidence = (await db.scalars(select(NetWorthAccountSnapshot))).all()
            self.assertEqual(sum(row.contribution for row in evidence if row.included), D("400"))
            credit = next(row for row in evidence if row.account_name == "Card credit")
            self.assertEqual(credit.contribution, D("100"))

    async def test_dashboard_cash_and_saved_use_server_scopes(self):
        async with self.sessions() as db:
            other = Household(name="Other synthetic household")
            db.add(other)
            await db.flush()
            for name, kind, account_type, balance, hidden, household in [
                ("Checking", AccountKind.asset, AccountType.checking, "500", False, self.household_id),
                ("Savings", AccountKind.asset, AccountType.savings, "200", False, self.household_id),
                ("Cash", AccountKind.asset, AccountType.cash, "-20", False, self.household_id),
                ("Investment", AccountKind.asset, AccountType.investment, "300", False, self.household_id),
                ("Hidden cash", AccountKind.asset, AccountType.cash, "1000", True, self.household_id),
                ("Other cash", AccountKind.asset, AccountType.cash, "9000", False, other.id),
            ]:
                db.add(Account(household_id=household, name=name, kind=kind,
                    type=account_type, current_balance=D(balance), is_hidden=hidden))
            await db.flush()
            checking = await db.scalar(select(Account).where(Account.name == "Checking"))
            for amount, day, transfer in [
                ("1000", date(2026, 8, 1), False),
                ("-125", date(2026, 8, 2), False),
                ("-500", date(2026, 8, 3), True),
                ("-50", date(2026, 9, 1), False),
            ]:
                db.add(Transaction(household_id=self.household_id, account_id=checking.id,
                    original_description="Synthetic entry", amount=D(amount),
                    posted_date=day, is_transfer=transfer))
            await db.flush()
            summary = await dashboard_summary(db, self.household_id, date(2026, 8, 1))
            self.assertEqual((summary.month_income, summary.month_spending,
                summary.month_saved, summary.cash_balances),
                (D("1000"), D("125"), D("875"), D("680")))

    async def test_paycheck_sample_rename_uses_current_normalized_identity_only(self):
        async with self.sessions() as db:
            account = Account(household_id=self.household_id, name="Checking", kind=AccountKind.asset,
                              type=AccountType.checking, current_balance=D("100"))
            first = IncomeSource(household_id=self.household_id, name="First payroll", amount=D("100"))
            second = IncomeSource(household_id=self.household_id, name="Second payroll", amount=D("200"))
            db.add_all([account, first, second])
            await db.flush()
            samples = [Transaction(household_id=self.household_id, account_id=account.id,
                original_description=name, merchant_name=name, normalized_merchant=name,
                amount=D("100"), posted_date=date(2026, 8, 1)) for name in ("first payroll", "second payroll")]
            db.add_all(samples)
            await db.flush()
            db.add_all([IncomeSourceMatch(household_id=self.household_id, income_source_id=source.id,
                sample_transaction_id=sample.id, merchant_key=sample.normalized_merchant,
                sample_label=sample.merchant_name) for sample, source in zip(samples, [first, second])])
            await db.flush()
            for descriptor, expected in [("unmapped", None), ("second payroll", second.id),
                                         ("SECOND PAYROLL #1234", second.id)]:
                # NULL normalized text exercises the calculator's legacy fallback.
                samples[0].normalized_merchant = None
                samples[0].merchant_name = descriptor
                await db.flush()
                row = (await db.execute(_transaction_response_query().where(Transaction.id == samples[0].id))).one()
                response = await _transaction_response(db, row)
                self.assertEqual(response.income_source_id, expected)
                page = await list_transactions(auth=SimpleNamespace(household_id=self.household_id), db=db,
                                               limit=100, offset=0)
                self.assertEqual(len(page), 2)
                self.assertEqual(next(t for t in page if t.id == samples[0].id).income_source_id, expected)
            second.is_active = False
            await db.flush()
            row = (await db.execute(_transaction_response_query().where(Transaction.id == samples[0].id))).one()
            self.assertIsNone((await _transaction_response(db, row)).income_source_id)

    async def test_partial_statement_payment_new_charges_and_cycle_boundaries(self):
        async with self.sessions() as db:
            card = Account(household_id=self.household_id, name="Synthetic Card", kind=AccountKind.liability,
                type=AccountType.credit, current_balance=D("-1100"), statement_day=8)
            db.add(card)
            await db.flush()
            entries = [
                (date(2026, 7, 20), "-700", False, False),
                (date(2026, 8, 2), "-300", False, False),
                (date(2026, 8, 10), "100", True, False),
                (date(2026, 8, 12), "-200", False, False),
                (date(2026, 8, 15), "500", True, True),  # pending, not settlement
                (date(2026, 8, 25), "600", True, False),  # future as of this report
                (date(2026, 9, 8), "900", True, False),  # belongs to the next close
            ]
            db.add_all([Transaction(household_id=self.household_id, account_id=card.id,
                original_description="Synthetic entry", amount=D(amount), posted_date=day,
                is_transfer=transfer, pending=pending) for day, amount, transfer, pending in entries])
            await db.flush()
            response = await statement_obligations(db, self.household_id, date(2026, 8, 1), date(2026, 8, 20))
            row = response["cards"][0]
            self.assertEqual((row["amount"], row["paid_amount"], row["outstanding"], row["unbudgeted"], row["paid"]),
                             (D("1000"), D("100"), D("900"), D("600"), False))
            # Once completed, later payments settle older debt before newer cycles.
            card.current_balance = D("400")
            await db.flush()
            response = await statement_obligations(db, self.household_id, date(2026, 8, 1), date(2026, 9, 9))
            self.assertEqual(response["cards"][0]["paid_amount"], D("1000"))
            self.assertEqual(response["cards"][0]["outstanding"], D("0"))
            # Paying the remaining statement clears it even with new charges.
            db.add(Transaction(household_id=self.household_id, account_id=card.id,
                original_description="Synthetic final payment", amount=D("900"),
                posted_date=date(2026, 8, 18), is_transfer=True))
            card.current_balance = D("-200")
            await db.flush()
            response = await statement_obligations(db, self.household_id, date(2026, 8, 1), date(2026, 8, 20))
            self.assertTrue(response["cards"][0]["paid"])
            self.assertEqual(response["unpaid_total"], D("0"))


@pytest.mark.asyncio
async def test_amount_buckets_preserve_original_pairing_choices_and_tie_order():
    """Differential oracle: the original nested matching algorithm, synthetic order."""
    household, cash, card, other_card = [uuid.uuid4() for _ in range(4)]
    kinds = {cash: AccountKind.asset, card: AccountKind.liability, other_card: AccountKind.liability}
    # For the first payment, days 9 and 11 tie. Picking day 9 first is
    # essential: only day 11 can subsequently pair with the day-15 payment.
    entries = [(card, "100", 10), (card, "100", 15), (card, "100", 10),
               (cash, "-100", 9), (cash, "-100", 11), (cash, "-100", 20),
               (cash, "-99", 10), (other_card, "-100", 10), (card, "-100", 10),
               (card, "500", 10), (cash, "-500", 15), (cash, "500", 10)]
    candidates = [Transaction(id=uuid.uuid4(), household_id=household, account_id=account,
        amount=D(amount), posted_date=date(2026, 8, day), is_transfer=False,
        excluded_from_budget=False, merchant_name="Unrelated", original_description="Unrelated")
        for account, amount, day in entries]
    expected, claimed = set(), set()
    for inflow in candidates:
        if inflow.amount <= 0 or kinds[inflow.account_id] != AccountKind.liability:
            continue
        match = None
        for outflow in candidates:
            if (outflow.amount >= 0 or outflow.id in claimed or outflow.account_id == inflow.account_id
                or kinds[outflow.account_id] != AccountKind.asset or abs(outflow.amount) != inflow.amount):
                continue
            gap = abs((outflow.posted_date - inflow.posted_date).days)
            if gap <= transfers.PAIR_WINDOW_DAYS and (match is None or gap < abs((match.posted_date - inflow.posted_date).days)):
                match = outflow
        if match is not None:
            claimed.add(match.id)
            expected.update([match.id, inflow.id])
    captured = set()
    async def capture(changes, _db, _household):
        captured.update(identifier for identifier, row in changes.after.items() if row.is_transfer)
        return True
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(all=lambda: [(a, k, "Synthetic account") for a, k in kinds.items()])
    db.scalars.return_value = SimpleNamespace(all=lambda: candidates)
    with patch.object(transfers, "_clear_stale_guesses", new=AsyncMock(return_value=0)), patch.object(transfers._TransferChanges, "apply", new=capture):
        result = await transfers.link_transfer_pairs(db, household)
    assert result["paired"] == len(expected) // 2 == 3
    assert captured == expected
    assert candidates[3].id in expected and candidates[4].id in expected
    assert candidates[5].id not in expected
