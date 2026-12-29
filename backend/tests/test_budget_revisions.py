"""Real PostgreSQL races and read-only budget explanation reconciliation."""

import asyncio
import os
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from app.api.budgets import explain_budget, get_budget, get_budget_status, month_context, save_budget
from app.models import BudgetLine, Category, CategoryGroup, IncomeSource, IncomeSourceMatch, PayCadence
from app.schemas import BudgetLineInput, BudgetUpsert
from app.services.budgets import revision_for, upsert_budget
from app.services.memory import merchant_key
from app.api import budgets as budgets_api
import test_review_persistence as fixtures

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not os.environ.get("RAVEN_TEST_DATABASE_URL"), reason="requires disposable PostgreSQL")]


@pytest_asyncio.fixture
async def ledger():
    harness = fixtures.TestReviewPersistence()
    await harness.asyncSetUp()
    try:
        yield harness
    finally:
        await harness._remove_database()


def payload(ledger, amount, revision="absent"):
    return BudgetUpsert(month=date(2026, 9, 1), mode="category", expected_income=Decimal("2000"), expected_revision=revision,
                        lines=[BudgetLineInput(category_id=ledger.category_id, planned_amount=Decimal(amount))])


async def test_concurrent_first_saves_cannot_silently_replace_the_winner(ledger):
    async def create(amount):
        async with ledger.sessions() as db:
            try:
                return await save_budget(date(2026, 9, 1), payload(ledger, amount), ledger.request, ledger.auth, db)
            except HTTPException as error:
                assert error.status_code == 409
                return error
    results = await asyncio.gather(create("100"), create("200"))
    assert sum(isinstance(result, HTTPException) for result in results) == 1
    winner = next(result for result in results if isinstance(result, dict))
    async with ledger.sessions() as db:
        saved = await get_budget(date(2026, 9, 1), ledger.auth, db)
        assert saved["revision"] == winner["revision"]
        assert Decimal(saved["lines"][0]["planned_amount"]) in {Decimal("100"), Decimal("200")}


async def test_stale_save_detects_another_writers_line_edit_before_any_mutation(ledger):
    async with ledger.sessions() as db:
        first = await save_budget(date(2026, 9, 1), payload(ledger, "100"), ledger.request, ledger.auth, db)
    async with ledger.sessions() as db:
        line = await db.scalar(select(BudgetLine).where(BudgetLine.budget_id == first["id"]))
        line.notes = "Another writer changed metadata"
        line.planned_amount = Decimal("225")
        await db.commit()
    async with ledger.sessions() as db:
        with pytest.raises(HTTPException) as failure:
            await upsert_budget(db, ledger.household_id, payload(ledger, "500", first["revision"]))
        assert failure.value.status_code == 409
        await db.rollback()
    async with ledger.sessions() as db:
        saved = await get_budget(date(2026, 9, 1), ledger.auth, db)
        assert Decimal(saved["lines"][0]["planned_amount"]) == 225
        assert saved["lines"][0]["notes"] == "Another writer changed metadata"
        # Legacy MCP clients may omit the new precondition.
        legacy = payload(ledger, "300").model_copy(update={"expected_revision": None})
        await upsert_budget(db, ledger.household_id, legacy)
        await db.commit()


async def test_absence_is_explicit_and_revisions_are_household_scoped(ledger):
    async with ledger.sessions() as db:
        context = await month_context(date(2026, 9, 1), None, ledger.auth, db)
        assert context["revision"] == "absent"
        budget = await upsert_budget(db, ledger.household_id, payload(ledger, "100"))
        await db.commit()
        assert await revision_for(db, budget) != "absent"
        # Invalid household category rejected by API even with an exact revision.
        foreign_auth = SimpleNamespace(household_id=__import__("uuid").uuid4(), user=ledger.auth.user, role="owner")
        with pytest.raises(HTTPException) as failure:
            await save_budget(date(2026, 9, 1), payload(ledger, "500"), ledger.request, foreign_auth, db)
        assert failure.value.status_code == 422


async def test_read_revision_describes_rendered_lines_even_if_another_writer_commits_during_context(ledger):
    async with ledger.sessions() as db:
        original = await save_budget(date(2026, 9, 1), payload(ledger, "100"), ledger.request, ledger.auth, db)
    original_context = budgets_api._month_context

    async def changed_context(*args, **kwargs):
        context = await original_context(*args, **kwargs)
        async with ledger.sessions() as other:
            line = await other.scalar(select(BudgetLine).where(BudgetLine.budget_id == original["id"]))
            line.planned_amount = Decimal("250")
            await other.commit()
        return context

    async with ledger.sessions() as db:
        with patch.object(budgets_api, "_month_context", changed_context):
            rendered = await get_budget(date(2026, 9, 1), ledger.auth, db)
        assert rendered["lines"][0]["planned_amount"] == Decimal("100")
        assert rendered["revision"] == original["revision"]
        with pytest.raises(HTTPException) as failure:
            await upsert_budget(db, ledger.household_id, payload(ledger, "500", rendered["revision"]))
        assert failure.value.status_code == 409


async def test_save_returns_its_own_revision_if_another_writer_changes_plan_immediately_after_commit(ledger):
    async with ledger.sessions() as db:
        commit = db.commit

        async def commit_then_another_writer():
            await commit()
            async with ledger.sessions() as other:
                line = await other.scalar(select(BudgetLine))
                line.planned_amount = Decimal("250")
                await other.commit()

        with patch.object(db, "commit", commit_then_another_writer):
            result = await save_budget(date(2026, 9, 1), payload(ledger, "100"), ledger.request, ledger.auth, db)
    async with ledger.sessions() as db:
        saved = await get_budget(date(2026, 9, 1), ledger.auth, db)
        assert result["revision"] != saved["revision"]
        assert saved["lines"][0]["planned_amount"] == Decimal("250")


async def test_explanations_reconcile_offset_archived_uncategorized_paycheck_and_gift(ledger):
    async with ledger.sessions() as db:
        food = await db.get(Category, ledger.category_id)
        food.is_archived = True
        expenses = food.group_id
        rent = Category(household_id=ledger.household_id, group_id=expenses, name="Rent", budget_month_offset=-1)
        income_group = CategoryGroup(household_id=ledger.household_id, name="Income", is_income=True)
        source = IncomeSource(household_id=ledger.household_id, name="Synthetic earner", amount=Decimal("2000"), cadence=PayCadence.semimonthly)
        db.add_all([rent, income_group, source])
        await db.flush()
        salary = Category(household_id=ledger.household_id, group_id=income_group.id, name="Salary")
        db.add(salary)
        await db.commit()
        rent_id, salary_id, source_id = rent.id, salary.id, source.id
    rent_transaction = await ledger._make_transaction(amount=Decimal("-1500.00"), category_id=rent_id, posted_date=date(2026, 9, 2))
    food_transaction = await ledger._make_transaction(amount=Decimal("-125"), category_id=ledger.category_id, posted_date=date(2026, 9, 12))
    unknown = await ledger._make_transaction(amount=Decimal("-50"), category_id=None, posted_date=date(2026, 9, 13))
    paycheck = await ledger._make_transaction(amount=Decimal("4000"), category_id=salary_id, merchant_name="Synthetic Payroll", posted_date=date(2026, 9, 15))
    gift = await ledger._make_transaction(amount=Decimal("50"), category_id=salary_id, merchant_name="Gift", posted_date=date(2026, 9, 20))
    async with ledger.sessions() as db:
        transaction = await ledger._read(paycheck)
        db.add(IncomeSourceMatch(household_id=ledger.household_id, income_source_id=source_id, sample_transaction_id=paycheck,
                                 merchant_key=merchant_key(transaction), sample_label="Synthetic Payroll"))
        await db.commit()
        await upsert_budget(db, ledger.household_id, payload(ledger, "100"))
        await db.commit()
        september = await explain_budget(date(2026, 9, 1), 0, 100, ledger.auth, db)
        august = await explain_budget(date(2026, 8, 1), 0, 100, ledger.auth, db)
        assert september["totals"]["actual"] == Decimal("175")
        assert september["totals"]["remaining"] == Decimal("-75")
        assert september["income"]["month_expected_income"] == Decimal("6050")
        assert september["totals"]["projected_left_over"] == Decimal("5875")
        assert {item["id"] for item in september["spending_transactions"]} == {food_transaction, unknown}
        assert {item["id"] for item in september["income_transactions"]} == {paycheck, gift}
        assert september["income"]["paycheck_overage"] == Decimal("2000")
        assert september["income"]["other_categorized_income"] == Decimal("50")
        assert august["totals"]["actual"] == Decimal("1500.00")
        rent_row = next(item for item in august["spending_transactions"] if item["id"] == rent_transaction)
        assert rent_row["posted_date"] == date(2026, 9, 2)
        assert str(rent_row["effective_budget_month"]).startswith("2026-08-01")


async def test_legacy_flex_fields_are_accepted_without_changing_the_category_plan(ledger):
    from app.models import Budget, BudgetMode

    month = date(2026, 9, 1)
    async with ledger.sessions() as db:
        legacy = Budget(
            household_id=ledger.household_id, month=month,
            mode=BudgetMode.flex, flex_amount=Decimal("500"),
        )
        db.add(legacy)
        await db.commit()
        legacy_id = legacy.id

    async with ledger.sessions() as db:
        original = await get_budget(month, ledger.auth, db)
        result = await save_budget(
            month, payload(ledger, "125", original["revision"]).model_copy(
                update={"mode": BudgetMode.flex, "flex_amount": Decimal("800")},
            ), ledger.request, ledger.auth, db,
        )
        projected = await get_budget_status(month, ledger.auth, db)

        assert projected["mode"] == result["mode"] == BudgetMode.category
        assert projected["totals"]["planned"] == Decimal("125")
        assert (await get_budget(month, ledger.auth, db))["flex_amount"] == Decimal("0")
        legacy = await db.get(Budget, legacy_id)
        assert legacy.mode == BudgetMode.flex
        assert legacy.flex_amount == Decimal("500")
