"""Spending reports preserve budget scope, including uncategorized outflows.

Uses its own disposable database on RAVEN_TEST_DATABASE_URL's server.
"""

import os
import unittest
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from fastapi import Response
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.budgets import get_budget_status
from app.api.categories import create_category, list_categories, update_category
from app.api.reports import spending_by_category
from app.models import Account, AccountKind, AccountType, Budget, BudgetLine, Category, CategoryGroup, Household, Transaction, User
from app.schemas import CategoryCreate, CategoryUpdate


@unittest.skipUnless(os.environ.get("RAVEN_TEST_DATABASE_URL"), "requires disposable PostgreSQL server")
class TestUncategorizedSpending(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        supplied = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.database_name = f"raven_spending_test_{uuid.uuid4().hex}"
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

    async def _remove_database(self):
        await self.engine.dispose()
        assert self.database_name.startswith("raven_spending_test_")
        async with self.admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{self.database_name}" WITH (FORCE)'))
        await self.admin.dispose()

    async def test_category_mutation_archive_state_matches_list_and_persisted_model(self):
        async with self.sessions() as db:
            household = Household(name="Synthetic archive household")
            user = User(email="archive-fixture@example.test", display_name="Fixture", password_hash="unused-synthetic-hash")
            db.add_all([household, user])
            await db.flush()
            group = CategoryGroup(household_id=household.id, name="Expenses")
            db.add(group)
            await db.commit()
            auth = SimpleNamespace(household_id=household.id, user=user, role="owner")
            created = await create_category(CategoryCreate(name="Historical category", group_id=group.id), None, auth, db)
            assert created.is_archived is False
            for archived in (True, False):
                result = await update_category(created.id, CategoryUpdate(is_archived=archived), None, auth, db)
                listed = await list_categories(auth=auth, db=db, include_archived=True)
                active = await list_categories(auth=auth, db=db)
                persisted = await db.get(Category, created.id)
                assert result.is_archived is archived
                assert persisted.is_archived is archived
                assert next(item for item in listed if item.id == created.id).is_archived is archived
                assert (created.id in {item.id for item in active}) is not archived

    async def test_report_matches_budget_status_without_changing_gross_spending_policy(self):
        async with self.sessions() as db:
            household = Household(name="Synthetic reporting household")
            other_household = Household(name="Other synthetic household")
            db.add_all([household, other_household])
            await db.flush()
            account = Account(household_id=household.id, name="Fixture checking", type=AccountType.checking, kind=AccountKind.asset)
            other_account = Account(household_id=other_household.id, name="Other checking", type=AccountType.checking, kind=AccountKind.asset)
            expenses = CategoryGroup(household_id=household.id, name="Expenses")
            income = CategoryGroup(household_id=household.id, name="Income", is_income=True)
            budget = Budget(household_id=household.id, month=date(2026, 9, 1), expected_income=Decimal("2000"))
            db.add_all([account, other_account, expenses, income, budget])
            await db.flush()
            food = Category(household_id=household.id, group_id=expenses.id, name="Food", is_archived=True)
            rent = Category(household_id=household.id, group_id=expenses.id, name="Rent", budget_month_offset=-1, is_archived=True)
            archived_zero = Category(household_id=household.id, group_id=expenses.id, name="Archived zero plan", is_archived=True)
            archived_unused = Category(household_id=household.id, group_id=expenses.id, name="Archived unused", is_archived=True)
            named_uncategorized = Category(household_id=household.id, group_id=expenses.id, name="Uncategorized")
            excluded = Category(household_id=household.id, group_id=expenses.id, name="Excluded", excluded_from_budget=True)
            salary = Category(household_id=household.id, group_id=income.id, name="Salary")
            db.add_all([food, rent, archived_zero, archived_unused, named_uncategorized, excluded, salary])
            await db.flush()
            db.add(BudgetLine(budget_id=budget.id, category_id=food.id, planned_amount=Decimal("1780.50"), rollover_amount=Decimal("20")))
            db.add(BudgetLine(budget_id=budget.id, category_id=archived_zero.id, planned_amount=Decimal("0")))

            def transaction(amount, category=None, **kwargs):
                return Transaction(
                    household_id=household.id, account_id=account.id,
                    posted_date=kwargs.pop("posted_date", date(2026, 9, 15)),
                    original_description="Synthetic reporting fixture", amount=Decimal(amount),
                    category_id=category.id if category else None, **kwargs,
                )

            parent = transaction("-80", food, is_split=True)
            db.add(parent)
            await db.flush()
            db.add_all([
                transaction("-125", food),
                transaction("-100"),
                transaction("125", food),  # Refunds retain existing gross-spend policy.
                transaction("-700", is_transfer=True),
                transaction("-900", excluded_from_budget=True),
                transaction("-600", excluded),
                transaction("-400", salary),
                transaction("-50", rent, posted_date=date(2026, 10, 2)),
                transaction("-25", posted_date=date(2026, 10, 2), budget_month=date(2026, 9, 1)),
                transaction("-10", named_uncategorized),
                transaction("-30", food, parent_transaction_id=parent.id),
                transaction("-50", parent_transaction_id=parent.id),
                Transaction(household_id=other_household.id, account_id=other_account.id,
                            posted_date=date(2026, 9, 15), original_description="Other household", amount=Decimal("-1000")),
            ])
            await db.commit()
            auth = SimpleNamespace(household_id=household.id)
            response = Response()
            report = await spending_by_category(response=response, start=date(2026, 9, 1), end=date(2026, 9, 30), use_budget_month=True, auth=auth, db=db)
            status = await get_budget_status(date(2026, 9, 1), auth, db)
            active_categories = await list_categories(auth=auth, db=db)
            all_categories = await list_categories(auth=auth, db=db, include_archived=True)
            assert all(not category.is_archived for category in active_categories)
            assert {category.id for category in active_categories} == {named_uncategorized.id, excluded.id, salary.id}
            assert {category.id for category in all_categories if category.is_archived} == {food.id, rent.id, archived_zero.id, archived_unused.id}
            status_ids = {row["category_id"] for row in status["categories"]}
            assert {food.id, rent.id, archived_zero.id} <= status_ids
            assert archived_unused.id not in status_ids
            by_id = {row["category_id"]: row for row in report}
            assert sum(row["amount"] for row in report) == status["totals"]["actual"] == Decimal("390")
            assert by_id[None]["amount"] == status["totals"]["uncategorized_actual"] == Decimal("175")
            assert by_id[food.id]["amount"] == Decimal("155")
            assert by_id[named_uncategorized.id]["amount"] == Decimal("10")
            assert status["totals"]["remaining"] == Decimal("1410.50")
            assert response.headers["X-Raven-Report-Basis"] == "effective_budget_month"

            posted = await spending_by_category(response=Response(), start=date(2026, 9, 1), end=date(2026, 9, 30), use_budget_month=False, auth=auth, db=db)
            assert sum(row["amount"] for row in posted) == Decimal("315")
            assert next(row for row in posted if row["category_id"] is None)["amount"] == Decimal("150")
