"""Undo must preserve changes committed after an action, regardless of clock order.

These are ordinary two-session PostgreSQL transactions, using the existing
disposable-database harness. No dates are forged and no provider/model is called.
"""

import os
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.orm import selectinload

from app.api import activity, organizer as organizer_api, transactions as transactions_api
from app.models import ActivityLog, Category, Tag, Transaction
from app.schemas import ProposalDecision, TransactionUpdate
from app.services import undo
from test_organizer_concurrency import apply as approve, category_proposal
import test_review_persistence as review_fixtures

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("RAVEN_TEST_DATABASE_URL"),
        reason="requires an explicitly configured disposable PostgreSQL server",
    ),
]


@pytest_asyncio.fixture
async def ledger():
    harness = review_fixtures.TestReviewPersistence()
    await harness.asyncSetUp()
    try:
        yield harness
    finally:
        await harness._remove_database()


async def approved_category(ledger, transaction_id=None):
    transaction_id, proposal_id, revision = await category_proposal(ledger, transaction_id)
    result = await approve(ledger, proposal_id, revision)
    assert result["applied"] == 1 and result["undo_id"]
    return transaction_id, uuid.UUID(result["undo_id"])


async def undo_entry(ledger, entry_id):
    async with ledger.sessions() as db:
        return await activity.undo_last(entry_id, ledger.auth, db)


async def load_entry(ledger, entry_id):
    async with ledger.sessions() as db:
        return await db.get(ActivityLog, entry_id)


async def test_earlier_started_human_transaction_commits_after_action_and_wins_over_undo(ledger):
    transaction_id, proposal_id, revision = await category_proposal(ledger)
    async with ledger.sessions() as human:
        started = await human.scalar(select(func.now()))
        result = await approve(ledger, proposal_id, revision)
        entry_id = uuid.UUID(result["undo_id"])
        await transactions_api.update_transaction(
            transaction_id,
            TransactionUpdate(category_id=ledger.other_category_id, reviewed=True),
            ledger.request, ledger.auth, human,
        )
    row = await ledger._read(transaction_id)
    entry = await load_entry(ledger, entry_id)
    assert row.updated_at == started < entry.created_at

    result = await undo_entry(ledger, entry_id)
    row = await ledger._read(transaction_id)
    assert row.category_id == ledger.other_category_id
    assert row.categorization_source == "manual" and row.reviewed is True
    assert result["restored"] == 0 and result["skipped"] == 2


@pytest.mark.parametrize("edit", ["notes", "amount", "budget_month", "tags"])
async def test_newer_manual_fields_also_fence_the_whole_transaction(ledger, edit):
    values = {
        "notes": {"notes": "A newer human note"},
        "amount": {"amount": Decimal("-12.50")},
        "budget_month": {"budget_month": date(2026, 9, 1)},
        "tags": {"tag_ids": [ledger.tag_id]},
    }[edit]
    transaction_id, proposal_id, revision = await category_proposal(ledger)
    async with ledger.sessions() as human:
        started = await human.scalar(select(func.now()))
        action = await approve(ledger, proposal_id, revision)
        entry_id = uuid.UUID(action["undo_id"])
        await transactions_api.update_transaction(
            transaction_id, TransactionUpdate(**values), ledger.request, ledger.auth, human,
        )
    before = await ledger._read(transaction_id)
    assert before.updated_at == started < (await load_entry(ledger, entry_id)).created_at
    result = await undo_entry(ledger, entry_id)
    after = await ledger._read(transaction_id)
    assert after.category_id == ledger.category_id and after.categorization_source == "manual"
    assert after.updated_at == before.updated_at
    assert result["restored"] == 0 and result["skipped"] == 2
    for field, value in values.items():
        if field == "tag_ids":
            assert [tag.id for tag in after.tags] == value
        else:
            assert getattr(after, field) == value


async def test_tag_membership_is_checked_even_without_a_transaction_timestamp_update(ledger):
    transaction_id, entry_id = await approved_category(ledger)
    before = await ledger._read(transaction_id)
    async with ledger.sessions() as human:
        row = await human.scalar(select(Transaction).where(
            Transaction.id == transaction_id,
        ).options(selectinload(Transaction.tags)))
        row.tags.append(await human.get(Tag, ledger.tag_id))
        await human.commit()
    # Relationship-only writes do not trigger TimestampMixin.onupdate. The
    # fence must include tag IDs themselves, not merely that row's timestamp.
    assert (await ledger._read(transaction_id)).updated_at == before.updated_at
    result = await undo_entry(ledger, entry_id)
    after = await ledger._read(transaction_id)
    assert after.category_id == ledger.category_id
    assert [tag.id for tag in after.tags] == [ledger.tag_id]
    assert result["restored"] == 0 and result["skipped"] == 2


async def test_exact_normal_undo_restores_every_field_on_the_row_once(ledger):
    transaction_id = await ledger._make_transaction(
        category_id=ledger.other_category_id, categorization_source="ai",
    )
    _, entry_id = await approved_category(ledger, transaction_id)
    result = await undo_entry(ledger, entry_id)
    row = await ledger._read(transaction_id)
    assert row.category_id == ledger.other_category_id
    assert row.categorization_source == "ai" and row.reviewed is False
    assert result["restored"] == 2 and result["skipped"] == 0
    assert (await load_entry(ledger, entry_id)).undone_at is not None
    with pytest.raises(HTTPException) as error:
        await undo_entry(ledger, entry_id)
    assert error.value.status_code == 409


async def test_sealed_fence_uses_database_normalized_values_after_flush(ledger):
    transaction_id = await ledger._make_transaction()
    async with ledger.sessions() as db:
        row = await db.get(Transaction, transaction_id)
        changes = undo.capture(row, ["amount", "notes", "reviewed"])
        row.amount = Decimal("-12.345")  # PostgreSQL NUMERIC(18,2) rounds this.
        row.notes = "The reversible action"
        row.reviewed = True
        entry = undo.record(ledger.household_id, ledger.user_id, "synthetic", "Rounded action", changes)
        # Lets this control run on the old service too; race regressions above
        # fail there. The post-fix service must seal the fresh persisted value.
        if hasattr(undo, "seal"):
            await undo.seal(db, entry)
        db.add(entry)
        await db.commit()
        entry_id = entry.id
    assert (await ledger._read(transaction_id)).amount == Decimal("-12.35")
    result = await undo_entry(ledger, entry_id)
    row = await ledger._read(transaction_id)
    assert (row.amount, row.notes, row.reviewed) == (Decimal("-10.00"), None, False)
    assert result["restored"] == 3 and result["skipped"] == 0


async def test_legacy_entry_without_post_action_fence_is_visibly_skipped(ledger):
    transaction_id = await ledger._make_transaction(
        category_id=ledger.category_id, categorization_source="manual",
    )
    async with ledger.sessions() as db:
        entry = undo.record(ledger.household_id, ledger.user_id, "legacy", "Older action", [
            {"transaction_id": str(transaction_id), "field": "category_id", "before": None},
            {"transaction_id": str(transaction_id), "field": "categorization_source", "before": None},
        ])
        db.add(entry)
        await db.commit()
        entry_id = entry.id
    result = await undo_entry(ledger, entry_id)
    assert (await ledger._read(transaction_id)).category_id == ledger.category_id
    assert result["restored"] == 0 and result["skipped"] == 2
    assert result["skipped_unverifiable"] == 2
    assert (await load_entry(ledger, entry_id)).undone_at is not None


async def test_one_unverifiable_change_skips_all_fields_of_that_transaction(ledger):
    transaction_id, entry_id = await approved_category(ledger)
    async with ledger.sessions() as db:
        entry = await db.get(ActivityLog, entry_id)
        altered = [dict(change) for change in entry.changes]
        altered[-1].pop("after_version", None)
        entry.changes = altered
        await db.commit()
    result = await undo_entry(ledger, entry_id)
    row = await ledger._read(transaction_id)
    assert row.category_id == ledger.category_id and row.categorization_source == "manual"
    assert result["restored"] == 0 and result["skipped"] == 2


@pytest.mark.parametrize("invalid", ["missing_before", "unknown_field", "bad_value", "conflict"])
async def test_invalid_restore_data_cannot_partially_restore_a_validly_fenced_row(ledger, invalid):
    transaction_id, entry_id = await approved_category(ledger)
    async with ledger.sessions() as db:
        entry = await db.get(ActivityLog, entry_id)
        altered = [dict(change) for change in entry.changes]
        if invalid == "missing_before":
            altered[-1].pop("before")
        elif invalid == "unknown_field":
            altered[-1]["field"] = "household_id"
        elif invalid == "bad_value":
            altered[-1]["before"] = {"not": "a category source"}
        else:
            altered.append({**altered[0], "before": str(ledger.other_category_id)})
        entry.changes = altered
        await db.commit()
    result = await undo_entry(ledger, entry_id)
    row = await ledger._read(transaction_id)
    assert row.category_id == ledger.category_id and row.categorization_source == "manual"
    assert result["restored"] == 0 and result["skipped"] == len(altered)
    assert result["skipped_unverifiable"] == len(altered)


async def test_a_changed_row_does_not_invalidate_an_unchanged_rows_exact_undo(ledger):
    first, first_proposal, first_revision = await category_proposal(ledger)
    second, second_proposal, second_revision = await category_proposal(ledger)
    async with ledger.sessions() as db:
        action = await organizer_api.approve_proposals(
            ProposalDecision(proposal_ids=[first_proposal, second_proposal], expected_revisions={
                first_proposal: first_revision, second_proposal: second_revision,
            }), ledger.auth, db,
        )
    await ledger._patch(first, category_id=ledger.other_category_id, reviewed=True)
    result = await undo_entry(ledger, uuid.UUID(action["undo_id"]))
    changed = await ledger._read(first)
    assert changed.category_id == ledger.other_category_id and changed.reviewed is True
    unchanged = await ledger._read(second)
    assert unchanged.category_id is None and unchanged.categorization_source is None
    assert result["restored"] == 2 and result["skipped"] == 2


async def test_deleted_transaction_is_skipped_without_restoring_its_other_fields(ledger):
    transaction_id, entry_id = await approved_category(ledger)
    async with ledger.sessions() as db:
        await db.execute(delete(Transaction).where(Transaction.id == transaction_id))
        await db.commit()
    result = await undo_entry(ledger, entry_id)
    assert result["restored"] == 0 and result["skipped"] == 2
    assert await ledger._read(transaction_id) is None


async def test_deleted_before_category_does_not_partially_restore_the_row_or_error(ledger):
    transaction_id = await ledger._make_transaction(
        category_id=ledger.other_category_id, categorization_source="ai",
    )
    _, entry_id = await approved_category(ledger, transaction_id)
    async with ledger.sessions() as db:
        await db.execute(delete(Category).where(Category.id == ledger.other_category_id))
        await db.commit()
    result = await undo_entry(ledger, entry_id)
    row = await ledger._read(transaction_id)
    assert row.category_id == ledger.category_id and row.categorization_source == "manual"
    assert result["restored"] == 0 and result["skipped"] == 2


async def test_old_expected_entry_cannot_undo_a_different_recent_action(ledger):
    first, first_entry = await approved_category(ledger)
    second, second_entry = await approved_category(ledger)
    with pytest.raises(HTTPException) as error:
        await undo_entry(ledger, first_entry)
    assert error.value.status_code == 409
    for identifier in (first, second):
        assert (await ledger._read(identifier)).category_id == ledger.category_id
    for identifier in (first_entry, second_entry):
        assert (await load_entry(ledger, identifier)).undone_at is None
