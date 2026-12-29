"""Approval is bound to the proposal and ledger state a person reviewed.

Uses the same explicitly configured, disposable PostgreSQL harness as the
review-persistence tests. All data is synthetic; no AI or bank calls occur.
"""

import os
import uuid
import asyncio
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from app.api import organizer as organizer_api
from app.models import AiProposal, Budget, BudgetLine, BudgetMode, ProposalKind, ProposalStatus, Transaction
from app.schemas import BudgetLineInput, BudgetUpsert, ProposalDecision, ProposalEdit
from app.services.budgets import upsert_budget
from app.services.organizer_revisions import budget_target_version, transaction_versions
from app.services import ai, memory, organizer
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


async def category_proposal(ledger, transaction_id=None):
    transaction_id = transaction_id or await ledger._make_transaction(category_id=None)
    transaction = await ledger._read(transaction_id)
    async with ledger.sessions() as db:
        proposal = AiProposal(
            household_id=ledger.household_id,
            kind=ProposalKind.category,
            status=ProposalStatus.pending,
            payload={
                "transaction_id": str(transaction_id),
                "category_id": str(ledger.category_id),
                "category_name": "Groceries",
                "_target_versions": transaction_versions(transaction),
            },
            rationale="Synthetic suggestion", confidence="0.8",
        )
        db.add(proposal)
        await db.commit()
        return transaction_id, proposal.id, revision(proposal)


def revision(proposal):
    # The fallback makes these regressions executable on the pre-fix API,
    # which omitted a revision entirely and silently ignored preconditions.
    return organizer_api._render(proposal).model_dump().get("revision", "baseline-view")


async def apply(ledger, proposal_id, expected):
    values = {"proposal_ids": [proposal_id]}
    if expected is not None:
        values["expected_revisions"] = {str(proposal_id): expected}
    async with ledger.sessions() as db:
        return await organizer_api.approve_proposals(
            ProposalDecision(**values), ledger.auth, db,
        )


async def edit(ledger, proposal_id, expected, category_id):
    async with ledger.sessions() as db:
        return await organizer_api.edit_proposal(
            proposal_id,
            ProposalEdit(
                payload={"category_id": str(category_id)},
                expected_revision=expected,
            ), ledger.auth, db,
        )


async def test_old_tab_cannot_apply_another_sessions_unseen_proposal(ledger):
    transaction_id, proposal_id, first_view = await category_proposal(ledger)
    await edit(ledger, proposal_id, first_view, ledger.other_category_id)
    with pytest.raises(HTTPException) as error:
        await apply(ledger, proposal_id, first_view)
    assert error.value.status_code == 409
    assert (await ledger._read(transaction_id)).category_id is None
    async with ledger.sessions() as db:
        assert (await db.get(AiProposal, proposal_id)).status == ProposalStatus.pending


async def test_stale_proposal_edit_does_not_overwrite_another_session(ledger):
    _, proposal_id, first_view = await category_proposal(ledger)
    await edit(ledger, proposal_id, first_view, ledger.other_category_id)
    with pytest.raises(HTTPException) as error:
        await edit(ledger, proposal_id, first_view, ledger.category_id)
    assert error.value.status_code == 409
    async with ledger.sessions() as db:
        proposal = await db.get(AiProposal, proposal_id)
        assert proposal.payload["category_id"] == str(ledger.other_category_id)


async def test_id_only_approval_requires_a_fresh_review(ledger):
    transaction_id, proposal_id, _ = await category_proposal(ledger)
    with pytest.raises(HTTPException) as error:
        await apply(ledger, proposal_id, None)
    assert error.value.status_code == 409
    assert (await ledger._read(transaction_id)).category_id is None


async def test_edit_deleted_by_another_run_requires_refresh_instead_of_retry(ledger):
    _, proposal_id, first_view = await category_proposal(ledger)
    async with ledger.sessions() as db:
        await organizer.clear_pending(db, ledger.household_id)
        await db.commit()
    with pytest.raises(HTTPException) as error:
        await edit(ledger, proposal_id, first_view, ledger.other_category_id)
    assert error.value.status_code == 409
    assert "Refresh suggestions" in error.value.detail


async def test_foreign_household_proposal_does_not_apply(ledger):
    _, proposal_id, first_view = await category_proposal(ledger)
    ledger.auth.household_id = uuid.uuid4()
    with pytest.raises(HTTPException) as error:
        await apply(ledger, proposal_id, first_view)
    assert error.value.status_code in (404, 409)
    async with ledger.sessions() as db:
        assert (await db.scalar(select(Transaction))).category_id is None


async def test_fresh_proposal_applies_the_displayed_category_once(ledger):
    transaction_id, proposal_id, first_view = await category_proposal(ledger)
    edited = await edit(ledger, proposal_id, first_view, ledger.other_category_id)
    result = await apply(ledger, proposal_id, edited.revision)
    assert result["applied"] == 1 and not result["skipped"]
    row = await ledger._read(transaction_id)
    assert row.category_id == ledger.other_category_id
    assert row.categorization_source == "manual"
    assert result["undo_id"]
    with pytest.raises(HTTPException) as error:
        await apply(ledger, proposal_id, edited.revision)
    assert error.value.status_code == 409


async def test_newer_manual_category_and_review_are_not_overwritten(ledger):
    transaction_id, proposal_id, first_view = await category_proposal(ledger)
    await ledger._patch(transaction_id, category_id=ledger.other_category_id, reviewed=True)
    result = await apply(ledger, proposal_id, first_view)
    assert result["applied"] == 0 and len(result["skipped"]) == 1
    assert result["undo_id"] is None
    row = await ledger._read(transaction_id)
    assert row.category_id == ledger.other_category_id
    assert row.reviewed is True and row.categorization_source == "manual"


async def test_late_commit_with_earlier_transaction_timestamp_is_still_preserved(ledger):
    transaction_id = await ledger._make_transaction(category_id=None)
    async with ledger.sessions() as human:
        row = await human.get(Transaction, transaction_id)  # Begin before proposal creation.
        _, proposal_id, first_view = await category_proposal(ledger, transaction_id)
        row.category_id = ledger.other_category_id
        row.categorization_source = "manual"
        row.reviewed = True
        await human.commit()  # PostgreSQL now() retains the earlier transaction start.
    async with ledger.sessions() as db:
        row = await db.get(Transaction, transaction_id)
        proposal = await db.get(AiProposal, proposal_id)
        assert row.updated_at < proposal.created_at
    result = await apply(ledger, proposal_id, first_view)
    assert result["applied"] == 0
    assert (await ledger._read(transaction_id)).category_id == ledger.other_category_id


async def test_two_simultaneous_approvals_do_not_apply_twice(ledger):
    _, proposal_id, first_view = await category_proposal(ledger)
    outcomes = await asyncio.gather(
        apply(ledger, proposal_id, first_view), apply(ledger, proposal_id, first_view),
        return_exceptions=True,
    )
    assert sum(isinstance(item, dict) and item["applied"] == 1 for item in outcomes) == 1
    assert sum(isinstance(item, HTTPException) and item.status_code == 409 for item in outcomes) == 1


async def test_snapshot_metadata_cannot_be_changed_by_a_proposal_edit(ledger):
    _, proposal_id, first_view = await category_proposal(ledger)
    async with ledger.sessions() as db:
        with pytest.raises(HTTPException) as error:
            await organizer_api.edit_proposal(
                proposal_id, ProposalEdit(payload={"_target_versions": {}}, expected_revision=first_view),
                ledger.auth, db,
            )
    assert error.value.status_code == 422


async def test_legacy_proposal_without_snapshot_is_stale_not_applied(ledger):
    transaction_id, proposal_id, _ = await category_proposal(ledger)
    async with ledger.sessions() as db:
        proposal = await db.get(AiProposal, proposal_id)
        proposal.payload = {key: value for key, value in proposal.payload.items() if not key.startswith("_")}
        await db.commit()
        await db.refresh(proposal)
        first_view = revision(proposal)
    result = await apply(ledger, proposal_id, first_view)
    assert result["applied"] == 0 and "fresh snapshot" in result["skipped"][0]["reason"]
    assert (await ledger._read(transaction_id)).category_id is None


async def budget_proposal(ledger, *, category_id=None, planned="500.00"):
    category_id = category_id or ledger.category_id
    async with ledger.sessions() as db:
        budget = await db.scalar(select(Budget).where(Budget.household_id == ledger.household_id))
        line = None if budget is None else await db.scalar(select(BudgetLine).where(
            BudgetLine.budget_id == budget.id, BudgetLine.category_id == category_id,
        ))
        proposal = AiProposal(
            household_id=ledger.household_id, kind=ProposalKind.budget,
            status=ProposalStatus.pending, rationale="Synthetic budget", confidence=Decimal("0.6"),
            payload={"category_id": str(category_id), "month": "2026-08-01", "planned_amount": planned,
                     "_budget_target_version": budget_target_version(budget, line)},
        )
        db.add(proposal)
        await db.commit()
        await db.refresh(proposal)
        return proposal.id, revision(proposal)


async def save_plan(ledger, amount):
    async with ledger.sessions() as db:
        await upsert_budget(db, ledger.household_id, BudgetUpsert(
            month=date(2026, 8, 1), mode=BudgetMode.category,
            lines=[BudgetLineInput(category_id=ledger.category_id, planned_amount=Decimal(amount))],
        ))
        await db.commit()


@pytest.mark.parametrize("existing", [False, True])
async def test_newer_saved_budget_wins_over_old_proposal(ledger, existing):
    if existing:
        await save_plan(ledger, "100.00")
    proposal_id, first_view = await budget_proposal(ledger)
    await save_plan(ledger, "900.00")
    result = await apply(ledger, proposal_id, first_view)
    assert result["applied"] == 0 and len(result["skipped"]) == 1
    async with ledger.sessions() as db:
        assert (await db.scalar(select(BudgetLine))).planned_amount == Decimal("900.00")


async def test_fresh_budget_batch_can_create_more_than_one_line(ledger):
    first_id, first_view = await budget_proposal(ledger)
    second_id, second_view = await budget_proposal(ledger, category_id=ledger.other_category_id, planned="600.00")
    async with ledger.sessions() as db:
        result = await organizer_api.approve_proposals(
            ProposalDecision(proposal_ids=[first_id, second_id], expected_revisions={first_id: first_view, second_id: second_view}),
            ledger.auth, db,
        )
    assert result["applied"] == 2 and not result["skipped"]
    async with ledger.sessions() as db:
        rows = (await db.scalars(select(BudgetLine))).all()
        assert {row.category_id: row.planned_amount for row in rows} == {
            ledger.category_id: Decimal("500.00"), ledger.other_category_id: Decimal("600.00"),
        }


async def test_one_revised_proposal_aborts_batch_before_any_mutation(ledger):
    transaction_id, first_id, first_view = await category_proposal(ledger)
    _, second_id, second_view = await category_proposal(ledger)
    await edit(ledger, second_id, second_view, ledger.other_category_id)
    async with ledger.sessions() as db:
        with pytest.raises(HTTPException) as error:
            await organizer_api.approve_proposals(
                ProposalDecision(proposal_ids=[first_id, second_id], expected_revisions={first_id: first_view, second_id: second_view}),
                ledger.auth, db,
            )
    assert error.value.status_code == 409
    assert (await ledger._read(transaction_id)).category_id is None


async def test_new_budget_save_waits_until_approval_finishes(ledger, monkeypatch):
    proposal_id, first_view = await budget_proposal(ledger)
    checked, release = asyncio.Event(), asyncio.Event()
    original = organizer_api.budget_snapshot

    async def pause_after_check(*args, **kwargs):
        result = await original(*args, **kwargs)
        checked.set()
        await release.wait()
        return result

    monkeypatch.setattr(organizer_api, "budget_snapshot", pause_after_check)
    approval = asyncio.create_task(apply(ledger, proposal_id, first_view))
    await asyncio.wait_for(checked.wait(), timeout=5)
    human = asyncio.create_task(save_plan(ledger, "900.00"))
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(human), timeout=0.05)
    finally:
        release.set()
    outcomes = await asyncio.wait_for(asyncio.gather(approval, human), timeout=5)
    assert outcomes[0]["applied"] == 1
    async with ledger.sessions() as db:
        assert (await db.scalar(select(BudgetLine))).planned_amount == Decimal("900.00")


async def test_generator_records_snapshot_without_exposing_it_in_the_response(ledger):
    transaction_id = await ledger._make_transaction(category_id=None)
    async with ledger.sessions() as db:
        with patch.object(ai, "ai_configured", return_value=True), patch.object(
            memory, "load", new=AsyncMock(return_value={"synthetic market": (ledger.category_id, "manual")}),
        ):
            proposals = await organizer.propose_categories(db, ledger.household_id)
        assert len(proposals) == 1
        proposal = proposals[0]
        assert set(proposal.payload["_target_versions"]) == {str(transaction_id)}
        db.add(proposal)
        await db.commit()
        await db.refresh(proposal)
        rendered = organizer_api._render(proposal)
        assert rendered.revision and not any(key.startswith("_") for key in rendered.payload)
        proposal_id, first_view = proposal.id, rendered.revision
    await ledger._patch(transaction_id, category_id=ledger.other_category_id, reviewed=True)
    assert (await apply(ledger, proposal_id, first_view))["applied"] == 0


async def test_duplicate_proposal_keeps_both_participants_in_its_snapshot(ledger):
    first_id = await ledger._make_transaction(posted_date=date(2026, 8, 25))
    second_id = await ledger._make_transaction(posted_date=date(2026, 8, 26))
    async with ledger.sessions() as db:
        proposals = await organizer.propose_duplicates(db, ledger.household_id)
        assert len(proposals) == 1
        proposal = proposals[0]
        assert set(proposal.payload["_target_versions"]) == {str(first_id), str(second_id)}
        db.add(proposal)
        await db.commit()
        await db.refresh(proposal)
        proposal_id, first_view = proposal.id, revision(proposal)
    await ledger._patch(first_id, category_id=ledger.category_id, reviewed=True)
    result = await apply(ledger, proposal_id, first_view)
    assert result["applied"] == 0
    assert (await ledger._read(second_id)).excluded_from_budget is False


async def test_generated_budget_snapshot_detects_a_newer_plan(ledger):
    for month, amount in [(6, "-200.00"), (7, "-400.00")]:
        await ledger._make_transaction(posted_date=date(2026, month, 5), amount=Decimal(amount), category_id=ledger.category_id)
    async with ledger.sessions() as db:
        proposals = await organizer.propose_budget(db, ledger.household_id, date(2026, 8, 1))
        assert len(proposals) == 1
        proposal = proposals[0]
        assert proposal.payload["_budget_target_version"] == budget_target_version(None, None)
        db.add(proposal)
        await db.commit()
        await db.refresh(proposal)
        proposal_id, first_view = proposal.id, revision(proposal)
    await save_plan(ledger, "900.00")
    assert (await apply(ledger, proposal_id, first_view))["applied"] == 0


@pytest.mark.parametrize("amount", ["-1", "NaN", "Infinity", "not-money"])
async def test_invalid_proposal_amounts_are_not_saved(ledger, amount):
    proposal_id, first_view = await budget_proposal(ledger)
    async with ledger.sessions() as db:
        with pytest.raises(HTTPException) as error:
            await organizer_api.edit_proposal(
                proposal_id, ProposalEdit(payload={"planned_amount": amount}, expected_revision=first_view),
                ledger.auth, db,
            )
    assert error.value.status_code == 422


async def test_manual_save_and_organizer_approval_do_not_deadlock_on_household_foreign_keys(ledger, monkeypatch):
    transaction_id, proposal_id, first_view = await category_proposal(ledger)
    human_has_row, organizer_has_barrier = asyncio.Event(), asyncio.Event()
    original_remember = memory.remember
    original_capture = organizer_api.capture_targets

    async def pause_human_after_row_lock(*args, **kwargs):
        human_has_row.set()
        await organizer_has_barrier.wait()
        # The real implementation inserts household-scoped memory/audit rows,
        # which require a foreign-key KEY SHARE lock on that household.
        return await original_remember(*args, **kwargs)

    async def announce_organizer_before_row_lock(*args, **kwargs):
        organizer_has_barrier.set()
        return await original_capture(*args, **kwargs)

    monkeypatch.setattr(memory, "remember", pause_human_after_row_lock)
    monkeypatch.setattr(organizer_api, "capture_targets", announce_organizer_before_row_lock)
    human = asyncio.create_task(ledger._patch(transaction_id, category_id=ledger.other_category_id, reviewed=True))
    await asyncio.wait_for(human_has_row.wait(), timeout=5)
    approval = asyncio.create_task(apply(ledger, proposal_id, first_view))
    outcomes = await asyncio.wait_for(asyncio.gather(human, approval, return_exceptions=True), timeout=5)
    assert not any(isinstance(item, BaseException) for item in outcomes), outcomes
    assert outcomes[1]["applied"] == 0
    row = await ledger._read(transaction_id)
    assert row.reviewed and row.category_id == ledger.other_category_id
