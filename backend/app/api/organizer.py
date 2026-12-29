"""The AI organizer: propose changes, then let a person decide."""

import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import AiProposal, Category, Household, HouseholdRole, ProposalKind, ProposalStatus
from app.schemas import (
    OrganizerRunResult,
    ProposalDecision,
    ProposalEdit,
    ProposalResponse,
)
from app.security import AuthContext, current_auth
from app.services import organizer, undo
from app.services.organizer_apply import StaleProposal, apply_proposal, budget_snapshot
from app.services.organizer_revisions import proposal_revision


async def capture_targets(db: AsyncSession, household_id: uuid.UUID, proposals) -> list[dict]:
    """
    The current state of every transaction the batch is about to touch.

    Only transaction-level proposals are reversible this way. A rule that was
    created or a budget line that was written are their own objects with their
    own delete buttons, and pretending to undo them here would mean inventing
    an inverse rather than restoring a value.
    """
    from app.models import ProposalKind, Transaction

    fields_by_kind = {
        ProposalKind.category: ["category_id", "categorization_source"],
        ProposalKind.transfer: ["is_transfer", "excluded_from_budget"],
        ProposalKind.exclusion: ["excluded_from_budget"],
        ProposalKind.duplicate: ["excluded_from_budget"],
    }
    wanted: dict[uuid.UUID, set[str]] = {}
    lock_ids: set[uuid.UUID] = set()
    for proposal in proposals:
        fields = fields_by_kind.get(proposal.kind)
        if not fields:
            continue
        payload = proposal.payload or {}
        ids = payload.get("transaction_ids") or (
            [payload["transaction_id"]] if payload.get("transaction_id") else []
        )
        try:
            for raw in ids:
                identifier = uuid.UUID(str(raw))
                wanted.setdefault(identifier, set()).update(fields)
                lock_ids.add(identifier)
            # Duplicate proposals also depend on the kept transaction. Lock
            # every participant in one global order before applying anything.
            lock_ids.update(uuid.UUID(str(raw)) for raw in payload.get("_target_versions", {}))
        except (ValueError, TypeError, AttributeError):
            continue  # The apply handler marks malformed legacy proposals stale.

    if not wanted:
        return []
    rows = (
        await db.scalars(
            select(Transaction).where(
                Transaction.id.in_(lock_ids), Transaction.household_id == household_id,
            ).order_by(Transaction.id).with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    out: list[dict] = []
    for transaction in rows:
        out.extend(undo.capture(transaction, sorted(wanted.get(transaction.id, set()))))
    return out

router = APIRouter(prefix="/organizer", tags=["organizer"])


def _require_editor(auth: AuthContext) -> None:
    if auth.role == HouseholdRole.viewer.value:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Viewers cannot organize the ledger"
        )


def _render(item: AiProposal) -> ProposalResponse:
    return ProposalResponse(
        id=item.id,
        kind=item.kind,
        status=item.status,
        payload={key: value for key, value in item.payload.items() if not key.startswith("_")},
        rationale=item.rationale,
        confidence=item.confidence,
        created_at=item.created_at,
        revision=proposal_revision(item),
    )


def _require_revision(item: AiProposal, expected: str | None) -> None:
    if not expected or expected != proposal_revision(item):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This suggestion changed or needs a fresh review. Refresh suggestions before editing or applying it.",
        )


async def _locked_decision(db: AsyncSession, decision: ProposalDecision, household_id: uuid.UUID):
    # Shared with normal budget saves: even an absent budget line cannot be
    # created by another writer between snapshot validation and insertion.
    await db.execute(
        select(Household.id).where(Household.id == household_id).with_for_update(key_share=True)
    )
    ids = set(decision.proposal_ids)
    rows = (
        await db.scalars(
            select(AiProposal).where(
                AiProposal.id.in_(ids), AiProposal.household_id == household_id,
                AiProposal.status == ProposalStatus.pending,
            ).order_by(AiProposal.id).with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(rows) != len(ids):
        raise HTTPException(status.HTTP_409_CONFLICT, "Some suggestions are no longer available. Refresh suggestions first.")
    for row in rows:
        _require_revision(row, decision.expected_revisions.get(row.id))
    return rows


@router.post("/run", response_model=OrganizerRunResult)
async def run_organizer(
    month: date | None = None,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    Look over the ledger and write down what could be tidied.

    Changes nothing. Everything it finds waits for a decision.
    """
    _require_editor(auth)
    counts = await organizer.run(db, auth.household_id, month or date.today())
    return OrganizerRunResult(**counts)


@router.get("/proposals", response_model=list[ProposalResponse])
async def list_proposals(
    kind: ProposalKind | None = None,
    status_filter: ProposalStatus = Query(
        default=ProposalStatus.pending, alias="status"
    ),
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    query = select(AiProposal).where(
        AiProposal.household_id == auth.household_id,
        AiProposal.status == status_filter,
    )
    if kind is not None:
        query = query.where(AiProposal.kind == kind)
    rows = (
        await db.scalars(
            # Most certain first: the queue should open on the proposals least
            # likely to need thought.
            query.order_by(
                AiProposal.confidence.desc(), AiProposal.created_at.asc()
            )
        )
    ).all()
    return [_render(item) for item in rows]


@router.patch("/proposals/{proposal_id}", response_model=ProposalResponse)
async def edit_proposal(
    proposal_id: uuid.UUID,
    payload: ProposalEdit,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Change what a proposal would do, before agreeing to it."""
    _require_editor(auth)
    proposal = await db.scalar(
        select(AiProposal).where(
            AiProposal.id == proposal_id, AiProposal.household_id == auth.household_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if proposal is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This suggestion is no longer available. Refresh suggestions before editing it.",
        )
    if proposal.status != ProposalStatus.pending:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "That one has already been decided."
        )
    _require_revision(proposal, payload.expected_revision)
    allowed = {
        ProposalKind.category: {"category_id", "category_name"},
        ProposalKind.budget: {"planned_amount"},
    }.get(proposal.kind, set())
    if not payload.payload or not set(payload.payload).issubset(allowed):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Only the displayed category or planned amount can be edited.")
    changes = dict(payload.payload)
    if proposal.kind == ProposalKind.category:
        try:
            category_id = uuid.UUID(str(changes.get("category_id", proposal.payload["category_id"])))
        except (ValueError, TypeError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose a valid category.") from exc
        category = await db.get(Category, category_id)
        if category is None or category.household_id != auth.household_id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose a category in this ledger.")
        changes = {"category_id": str(category.id), "category_name": category.name}
    else:
        try:
            amount = Decimal(str(changes["planned_amount"]))
            if not amount.is_finite() or amount < 0 or amount >= Decimal("10000000000000000"):
                raise ValueError("outside money range")
            changes = {"planned_amount": str(amount.quantize(Decimal("0.01")))}
        except (InvalidOperation, ValueError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Enter a valid amount of zero or more.") from exc
    proposal.payload = {**proposal.payload, **changes}
    await db.commit()
    await db.refresh(proposal)
    return _render(proposal)


@router.post("/proposals/approve")
async def approve_proposals(
    decision: ProposalDecision,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    Apply the chosen proposals.

    Each is applied on its own and a stale one does not stop the rest — a
    single vanished transaction should not block a queue of thirty.
    """
    _require_editor(auth)
    rows = await _locked_decision(db, decision, auth.household_id)
    # Snapshot before anything changes: afterwards the previous values are
    # gone, and an undo cannot be reconstructed from the result.
    before = await capture_targets(db, auth.household_id, rows)

    applied, skipped = 0, []
    applied_fields: set[tuple[str, str]] = set()
    validated_budgets: set[uuid.UUID] = set()
    # Validate all budget targets before creating any missing budget or lines.
    # This batch holds the same household lock as ordinary budget saves, so
    # our own first insertion cannot make its sibling suggestions look stale.
    for proposal in rows:
        if proposal.kind != ProposalKind.budget:
            continue
        try:
            await budget_snapshot(db, proposal)
            validated_budgets.add(proposal.id)
        except StaleProposal as exc:
            proposal.status = ProposalStatus.stale
            proposal.rationale = str(exc)[:400]
            skipped.append({"id": str(proposal.id), "reason": str(exc)})
    for proposal in rows:
        if proposal.status == ProposalStatus.stale:
            continue
        try:
            await apply_proposal(
                db, proposal, auth.user.id, budget_validated=proposal.id in validated_budgets,
            )
            applied += 1
            payload = proposal.payload or {}
            ids = payload.get("transaction_ids") or (
                [payload["transaction_id"]] if payload.get("transaction_id") else []
            )
            fields = {
                ProposalKind.category: ["category_id", "categorization_source"],
                ProposalKind.transfer: ["is_transfer", "excluded_from_budget"],
                ProposalKind.exclusion: ["excluded_from_budget"],
                ProposalKind.duplicate: ["excluded_from_budget"],
            }.get(proposal.kind, [])
            applied_fields.update((identifier, field) for identifier in ids for field in fields)
            await db.flush()
        except StaleProposal as exc:
            proposal.status = ProposalStatus.stale
            proposal.rationale = str(exc)[:400]
            skipped.append({"id": str(proposal.id), "reason": str(exc)})

    undo_id = None
    before = [change for change in before if (change["transaction_id"], change["field"]) in applied_fields]
    if applied and before:
        entry = undo.record(
            auth.household_id,
            auth.user.id,
            "organizer_apply",
            f"Applied {applied} organizer suggestion"
            f"{'' if applied == 1 else 's'}",
            before,
        )
        await undo.seal(db, entry)
        db.add(entry)
        await db.flush()
        undo_id = str(entry.id)

    await db.commit()
    return {"applied": applied, "skipped": skipped, "undo_id": undo_id}


@router.post("/proposals/reject")
async def reject_proposals(
    decision: ProposalDecision,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    _require_editor(auth)
    rows = await _locked_decision(db, decision, auth.household_id)
    from datetime import datetime, timezone

    for proposal in rows:
        proposal.status = ProposalStatus.rejected
        proposal.decided_at = datetime.now(timezone.utc)
        proposal.decided_by_user_id = auth.user.id
    await db.commit()
    return {"rejected": len(rows)}
