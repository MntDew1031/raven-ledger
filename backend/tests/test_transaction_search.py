"""Full-history search and read-only paycheck previews, using disposable data."""
import os
import unittest
import uuid
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.transactions import bulk_action, get_transaction, paycheck_preview, search_transactions, update_transaction
from app.models import Account, AccountKind, AccountType, Category, CategoryGroup, Household, IncomeSource, IncomeSourceMatch, PayCadence, Tag, Transaction
from app.services import memory
from app.services.income import adaptive_income_breakdown, month_breakdown
from app.schemas import BulkTransactionActionRequest, TransactionUpdate


@unittest.skipUnless(os.environ.get("RAVEN_TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class TestTransactionSearch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.database_name = f"raven_search_test_{uuid.uuid4().hex}"
        self.admin = create_async_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        async with self.admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{self.database_name}"'))
        self.engine = create_async_engine(url.set(database=self.database_name), poolclass=NullPool)
        self.addAsyncCleanup(self.cleanup_database)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            raw = await connection.get_raw_connection()
            await raw.driver_connection.execute((Path(__file__).resolve().parents[2] / "database/schema.sql").read_text())
        self.household = uuid.uuid4()
        self.other = uuid.uuid4()
        self.auth = SimpleNamespace(household_id=self.household)
        async with self.sessions() as db:
            db.add_all([Household(id=self.household, name="Synthetic search"), Household(id=self.other, name="Other synthetic")])
            await db.flush()
            self.account = Account(household_id=self.household, name="Checking", kind=AccountKind.asset, type=AccountType.checking)
            self.other_account = Account(household_id=self.other, name="Other", kind=AccountKind.asset, type=AccountType.checking)
            db.add_all([self.account, self.other_account])
            await db.commit()

    async def cleanup_database(self):
        await self.engine.dispose()
        assert self.database_name.startswith("raven_search_test_")
        async with self.admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{self.database_name}" WITH (FORCE)'))
        await self.admin.dispose()

    def transaction(self, name="Synthetic", amount="-1", **extra):
        return Transaction(household_id=self.household, account_id=self.account.id,
                           original_description=name, merchant_name=name, amount=D(amount),
                           posted_date=extra.pop("posted_date", date(2026, 9, 2)), **extra)

    async def search(self, db, **extra):
        return await search_transactions(db=db, auth=self.auth, start=None, end=None,
            account_id=None, category_id=extra.pop("category_id", None), tag_id=extra.pop("tag_id", None),
            search=extra.pop("search", None), source=extra.pop("source", None), reviewed=extra.pop("reviewed", None),
            direction=extra.pop("direction", "all"), sort=extra.pop("sort", "newest"),
            limit=extra.pop("limit", 50), offset=extra.pop("offset", 0), **extra)

    async def test_old_history_filters_sort_pagination_totals_and_exact_id(self):
        async with self.sessions() as db:
            old = self.transaction("Ancient tuition", "4000", posted_date=date(2020, 1, 1), reviewed=True)
            db.add_all([old] + [self.transaction(f"Recent {i}", str(-i - 1), posted_date=date(2026, 1, 1) + timedelta(days=i)) for i in range(550)])
            db.add(Transaction(household_id=self.other, account_id=self.other_account.id,
                               original_description="Ancient tuition", amount=D("99999"), posted_date=date(2020, 1, 1)))
            await db.commit()
            result = await self.search(db, search="tuition")
            self.assertEqual(result.total, 1)
            self.assertEqual(result.transactions[0].id, old.id)
            self.assertEqual((result.income, result.spending), (D("4000"), D("0")))
            all_rows = await self.search(db, limit=10, offset=10, sort="amount-high", direction="outflow", reviewed=False)
            self.assertEqual(all_rows.total, 550)
            self.assertEqual(all_rows.spending, D(550 * 551 // 2))
            self.assertEqual(all_rows.transactions[0].amount, D("-540"))
            oldest = await self.search(db, sort="oldest", limit=1)
            self.assertEqual(oldest.transactions[0].id, old.id)
            smallest = await self.search(db, sort="amount-low", limit=1)
            self.assertEqual(smallest.transactions[0].amount, D("-1"))
            self.assertEqual((await get_transaction(old.id, auth=self.auth, db=db)).id, old.id)
            with self.assertRaises(HTTPException) as denied:
                await get_transaction(old.id, auth=SimpleNamespace(household_id=self.other), db=db)
            self.assertEqual(denied.exception.status_code, 404)

    async def test_needs_review_is_one_definition_everywhere(self):
        """Dashboard, review queue, filter and page count agree on what needs review."""
        from app.api.review_queue import list_review_queue
        from app.services.reporting import dashboard_summary

        async with self.sessions() as db:
            parent = self.transaction("Costco", "-100", is_split=True)
            db.add(parent)
            await db.flush()
            actionable = [self.transaction("Coffee", "-5"), self.transaction("Groceries", "-50")]
            db.add_all(actionable + [
                self.transaction("Costco", "-60", parent_transaction_id=parent.id),
                self.transaction("Costco", "-40", parent_transaction_id=parent.id),
                self.transaction("Pending", "-10", pending=True),
                self.transaction("Transfer", "500", is_transfer=True),
                self.transaction("Excluded", "-7", excluded_from_budget=True),
                self.transaction("Done", "-9", reviewed=True),
                Transaction(household_id=self.other, account_id=self.other_account.id,
                            original_description="Other household", amount=D("-1"), posted_date=date(2026, 9, 2)),
            ])
            await db.commit()
            queue = await list_review_queue(limit=50, offset=0, auth=self.auth, db=db)
            summary = await dashboard_summary(db, self.household, date(2026, 9, 1))
            filtered = await self.search(db, needs_review=True)
            unreviewed = await self.search(db, reviewed=False)
        expected = {t.id for t in actionable}
        self.assertEqual({item.transaction_id for item in queue.items}, expected)
        self.assertEqual({t.id for t in filtered.transactions}, expected)
        self.assertEqual((queue.total, summary.needs_review, filtered.total, filtered.needs_review), (2, 2, 2, 2))
        # `reviewed=false` stays literal: every unreviewed ledger row is still findable.
        self.assertEqual(unreviewed.total, 6)

    async def test_split_lines_categories_tags_sources_and_counting(self):
        async with self.sessions() as db:
            spending_group = CategoryGroup(household_id=self.household, name="Spending", is_income=False)
            income_group = CategoryGroup(household_id=self.household, name="Income", is_income=True)
            db.add_all([spending_group, income_group])
            await db.flush()
            category = Category(household_id=self.household, group_id=spending_group.id, name="Food")
            income_category = Category(household_id=self.household, group_id=income_group.id, name="Pay")
            tag = Tag(household_id=self.household, name="Shared")
            db.add_all([category, income_category, tag])
            await db.flush()
            parent = self.transaction("Split", "-100", is_split=True)
            parent.tags = []
            db.add(parent)
            await db.flush()
            line = self.transaction("Split", "-60", category_id=category.id, parent_transaction_id=parent.id, categorization_source="manual")
            line.tags = [tag]
            db.add_all([line, self.transaction("Split", "-40", parent_transaction_id=parent.id, excluded_from_budget=True),
                        self.transaction("Pay", "100", category_id=income_category.id),
                        self.transaction("Refund", "20", category_id=category.id),
                        self.transaction("Transfer", "500", is_transfer=True),
                        self.transaction("Pending", "10", pending=True)])
            await db.commit()
            ordinary = await self.search(db)
            self.assertEqual(ordinary.total, 5)
            self.assertEqual((ordinary.income, ordinary.spending), (D("110"), D("60")))
            self.assertEqual((await self.search(db, category_id=category.id)).total, 2)
            tagged = await self.search(db, tag_id=tag.id, source="manual")
            self.assertEqual(tagged.total, 1)
            self.assertEqual(tagged.transactions[0].id, line.id)
            self.assertEqual(tagged.spending, D("60"))
            parent.tags = [tag]
            await db.flush()
            self.assertEqual((await self.search(db, tag_id=tag.id)).total, 2)
            line.tags = []
            await db.flush()
            parent_tagged = await self.search(db, tag_id=tag.id)
            self.assertEqual((parent_tagged.total, parent_tagged.spending), (2, D("60")))
            combined = await self.search(db, tag_id=tag.id, category_id=category.id, source="manual")
            self.assertEqual((combined.total, combined.transactions[0].id, combined.spending), (1, line.id, D("60")))
            literal = await self.search(db, search="%")
            self.assertEqual(literal.total, 0)

    async def test_preview_is_read_only_matches_saved_calculation_and_rejects_invalid_deposits(self):
        async with self.sessions() as db:
            source = IncomeSource(household_id=self.household, name="Alex", amount=D("2000"), cadence=PayCadence.biweekly, first_paid_on=date(2026, 9, 4))
            foreign_source = IncomeSource(household_id=self.other, name="Private", amount=D("9999"))
            sample = self.transaction("PAYROLL #1234", "4000")
            matching = self.transaction("PAYROLL #9999", "2100")
            invalid = [self.transaction("PAYROLL", "1000", **flags) for flags in ({"pending": True}, {"is_transfer": True}, {"excluded_from_budget": True})]
            db.add_all([source, foreign_source, sample, matching, *invalid])
            await db.commit()
            preview = await paycheck_preview(sample.id, income_source_id=source.id, auth=self.auth, db=db)
            self.assertEqual(preview["matching_count"], 2)
            self.assertEqual(preview["transaction_overage"], D("2000"))
            self.assertIsNone(await db.scalar(select(IncomeSourceMatch)))
            db.add(IncomeSourceMatch(household_id=self.household, income_source_id=source.id,
                sample_transaction_id=sample.id, merchant_key=memory.merchant_key(sample), sample_label="Payroll"))
            await db.flush()
            income = await month_breakdown(db, self.household, date(2026, 9, 1))
            after = await adaptive_income_breakdown(db, self.household, date(2026, 9, 1), income, include_transactions=True)
            self.assertEqual(preview["adaptive_adjustment_after"], after["adaptive_income_adjustment"])
            self.assertEqual(after["paycheck_overage"], D("2100"))
            self.assertEqual(len(after["transactions"]), 2)
            self.assertEqual(source.amount, D("2000"))
            for deposit in invalid:
                with self.assertRaises(HTTPException) as denied:
                    await paycheck_preview(deposit.id, income_source_id=source.id, auth=self.auth, db=db)
                self.assertEqual(denied.exception.status_code, 422)
            with self.assertRaises(HTTPException) as denied:
                await paycheck_preview(sample.id, income_source_id=foreign_source.id, auth=self.auth, db=db)
            self.assertEqual(denied.exception.status_code, 404)

    async def test_received_income_includes_mapped_wrong_category_once_and_respects_as_of(self):
        async with self.sessions() as db:
            group = CategoryGroup(household_id=self.household, name="Spending", is_income=False)
            db.add(group)
            await db.flush()
            category = Category(household_id=self.household, group_id=group.id, name="Shopping")
            source = IncomeSource(household_id=self.household, name="Alex", amount=D("2000"), cadence=PayCadence.biweekly)
            db.add_all([category, source])
            await db.flush()
            paycheck = self.transaction("Payroll", "2100", category_id=category.id)
            future = self.transaction("Payroll", "5000", category_id=category.id, posted_date=date(2026, 9, 20))
            gift = self.transaction("Uncategorized gift", "50")
            db.add_all([paycheck, future, gift])
            await db.flush()
            db.add(IncomeSourceMatch(household_id=self.household, income_source_id=source.id,
                sample_transaction_id=paycheck.id, merchant_key=memory.merchant_key(paycheck), sample_label="Payroll"))
            await db.flush()
            breakdown = await month_breakdown(db, self.household, date(2026, 9, 1), False)
            received = await adaptive_income_breakdown(db, self.household, date(2026, 9, 1), breakdown,
                                                      as_of_date=date(2026, 9, 10), include_transactions=True)
            self.assertEqual(received["actual_received_income"], D("2150"))
            self.assertEqual(received["paycheck_overage"], D("100"))
            self.assertEqual([row["id"] for row in received["transactions"]], [paycheck.id])
            all_month = await adaptive_income_breakdown(db, self.household, date(2026, 9, 1), breakdown)
            self.assertEqual(all_month["actual_received_income"], D("7150"))

    async def test_excluding_and_including_split_parent_reaches_children_only_in_household(self):
        async with self.sessions() as db:
            parent = self.transaction("Split charge", "-100", is_split=True)
            foreign_parent = Transaction(household_id=self.other, account_id=self.other_account.id,
                original_description="Private split", amount=D("-500"), posted_date=date(2026, 9, 2), is_split=True)
            db.add_all([parent, foreign_parent])
            await db.flush()
            first = self.transaction("First line", "-60", parent_transaction_id=parent.id)
            second = self.transaction("Second line", "-40", parent_transaction_id=parent.id, excluded_from_budget=True)
            foreign_line = Transaction(household_id=self.other, account_id=self.other_account.id,
                original_description="Private line", amount=D("-500"), posted_date=date(2026, 9, 2), parent_transaction_id=foreign_parent.id)
            db.add_all([first, second, foreign_line])
            await db.commit()
            auth = SimpleNamespace(household_id=self.household, role="owner", user=SimpleNamespace(id=uuid.uuid4()))
            self.assertEqual((await self.search(db)).spending, D("60"))
            with patch("app.api.transactions.record_security_event", new=AsyncMock()):
                for action, expected in [("exclude", D("0")), ("include", D("100"))]:
                    result = await bulk_action(BulkTransactionActionRequest(transaction_ids=[parent.id], action=action),
                                              request=None, auth=auth, db=db)
                    self.assertEqual(result.updated, 1)
                    self.assertEqual((await self.search(db)).spending, expected)
                    self.assertEqual(first.excluded_from_budget, action == "exclude")
                    self.assertEqual(second.excluded_from_budget, action == "exclude")
                    self.assertFalse(foreign_line.excluded_from_budget)
                await bulk_action(BulkTransactionActionRequest(transaction_ids=[first.id], action="exclude"),
                                  request=None, auth=auth, db=db)
                self.assertEqual((await self.search(db)).spending, D("40"))
                self.assertFalse(second.excluded_from_budget)
                await update_transaction(parent.id, TransactionUpdate(excluded_from_budget=True),
                                         request=None, auth=auth, db=db)
                self.assertEqual((await self.search(db)).spending, D("0"))
                with self.assertRaises(HTTPException) as denied:
                    await bulk_action(BulkTransactionActionRequest(transaction_ids=[foreign_parent.id], action="include"),
                                      request=None, auth=auth, db=db)
                self.assertEqual(denied.exception.status_code, 404)
                self.assertFalse(foreign_line.excluded_from_budget)
                with self.assertRaises(HTTPException) as invalid:
                    await update_transaction(parent.id, TransactionUpdate(excluded_from_budget=None),
                                             request=None, auth=auth, db=db)
                self.assertEqual(invalid.exception.status_code, 422)
                self.assertTrue(first.excluded_from_budget)
                self.assertTrue(second.excluded_from_budget)
