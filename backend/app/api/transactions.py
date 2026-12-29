import time
import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from sqlalchemy import Date, and_, case, cast, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.models import (
    Account,
    AccountKind,
    Budget,
    Category,
    IncomeSource,
    IncomeSourceMatch,
    Tag,
    Transaction,
)
from app.schemas import (
    AiProgressResponse,
    AiReviewResponse,
    BulkReviewRequest,
    BulkReviewResponse,
    BulkTransactionActionRequest,
    BulkTransactionActionResponse,
    ImportCommit,
    SplitRequest,
    TransactionCreate,
    TransactionResponse,
    TransactionIncomeSourceUpdate,
    TransactionUpdate,
    ApiModel,
)
from app.security import AuthContext, current_auth, enforce_rate_limit
from app.services import memory
from app.services.attribution import require_household_member_reference
from app.services.categorizer import SavedRulePatternError, load_categorization_rules
from app.services.merchants import normalize_merchant
from app.services import splits as split_service
from app.services.ai import (
    ai_configured,
    read_progress,
    unreviewed_guess,
    write_progress,
)
from app.services.review_queue import review_queue_scope
from app.services.security_audit import record_security_event
from app.services.spending_scope import budget_month_of, is_income, is_spending
from app.services.income import adaptive_income_breakdown, month_breakdown
from app.worker import enqueue_job

router = APIRouter(prefix="/transactions", tags=["transactions"])


class TransactionSearchResponse(ApiModel):
    transactions: list[TransactionResponse]
    total: int
    offset: int
    limit: int
    income: Decimal
    spending: Decimal
    not_counted: int
    household_transactions: int
    needs_review: int
    ai_suggestions: int
    excluded: int


@router.get("/search", response_model=TransactionSearchResponse)
async def search_transactions(
    start: date | None = None,
    end: date | None = None,
    account_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    tag_id: uuid.UUID | None = None,
    search: str | None = Query(default=None, max_length=500),
    source: str | None = Query(default=None, max_length=40),
    reviewed: bool | None = None,
    direction: Literal["all", "inflow", "outflow"] = "all",
    sort: Literal["newest", "oldest", "amount-high", "amount-low"] = "newest",
    limit: int = Query(default=50, ge=1, le=100),
    # "Needs review" is the review queue, not every unreviewed row: pending
    # charges, transfers and excluded rows are left out. `reviewed=false`
    # still means literally unreviewed.
    needs_review: bool = False,
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Filter the entire ledger before paging; totals cover all matches."""
    conditions = [Transaction.household_id == auth.household_id]
    categorical = bool(category_id or tag_id or source)
    conditions.append(Transaction.is_split.is_(False) if categorical
                      else Transaction.parent_transaction_id.is_(None))
    if start:
        conditions.append(Transaction.posted_date >= start)
    if end:
        conditions.append(Transaction.posted_date <= end)
    if account_id:
        conditions.append(Transaction.account_id == account_id)
    if category_id:
        conditions.append(Transaction.category_id == category_id)
    if tag_id:
        tagged = select(Transaction.id).where(
            Transaction.household_id == auth.household_id,
            Transaction.tags.any(and_(Tag.id == tag_id, Tag.household_id == auth.household_id)),
        )
        conditions.append(or_(
            Transaction.id.in_(tagged), Transaction.parent_transaction_id.in_(tagged),
        ))
    if search:
        conditions.append(or_(
            Transaction.merchant_name.icontains(search, autoescape=True),
            Transaction.original_description.icontains(search, autoescape=True),
            Transaction.normalized_merchant.icontains(search, autoescape=True),
        ))
    if source:
        conditions.append(Transaction.category_id.is_(None) if source == "uncategorized"
                          else Transaction.categorization_source == source)
    if reviewed is not None:
        conditions.append(Transaction.reviewed.is_(reviewed))
    if needs_review:
        conditions.append(review_queue_scope(auth.household_id))
    if direction != "all":
        conditions.append(Transaction.amount > 0 if direction == "inflow" else Transaction.amount < 0)
    matched = select(Transaction.id).where(*conditions).cte("matched")
    # In the ordinary ledger a split parent stands for its lines; categorical
    # filters select the lines directly, so no amount is counted twice.
    scope = and_(Transaction.household_id == auth.household_id, or_(
        Transaction.id.in_(select(matched.c.id)),
        Transaction.parent_transaction_id.in_(select(matched.c.id)),
    ))
    totals = (await db.execute(select(
        func.coalesce(func.sum(case((is_income(auth.household_id), Transaction.amount), else_=0)), 0),
        func.coalesce(func.sum(case((is_spending(auth.household_id), -Transaction.amount), else_=0)), 0),
        func.count().filter(Transaction.is_split.is_(False), ~or_(is_income(auth.household_id), is_spending(auth.household_id))),
    ).where(scope))).one()
    household = (await db.execute(select(
        func.count(),
        func.count().filter(review_queue_scope(auth.household_id)),
        func.count().filter(Transaction.reviewed.is_(False), Transaction.category_id.is_not(None), Transaction.categorization_source == "ai"),
        func.count().filter(Transaction.excluded_from_budget.is_(True)),
    ).where(Transaction.household_id == auth.household_id, Transaction.parent_transaction_id.is_(None)))).one()
    order = {
        "newest": [Transaction.posted_date.desc()],
        "oldest": [Transaction.posted_date.asc()],
        "amount-high": [func.abs(Transaction.amount).desc(), Transaction.posted_date.desc()],
        "amount-low": [func.abs(Transaction.amount).asc(), Transaction.posted_date.desc()],
    }[sort]
    rows = (await db.execute(_transaction_response_query().where(
        Transaction.id.in_(select(matched.c.id))
    ).order_by(*order, Transaction.created_at.desc(), Transaction.id).offset(offset).limit(limit))).all()
    return TransactionSearchResponse(
        transactions=await _transaction_responses(db, rows),
        total=await db.scalar(select(func.count()).select_from(matched)),
        offset=offset, limit=limit, income=totals[0], spending=totals[1], not_counted=totals[2],
        household_transactions=household[0], needs_review=household[1], ai_suggestions=household[2], excluded=household[3],
    )


def _transaction_response_query():
    """Load a transaction and the one shared answer to its budget month."""
    effective_budget_month = cast(
        budget_month_of(category=Category), Date
    ).label("effective_budget_month")
    return (
        select(
            Transaction,
            effective_budget_month,
        )
        .outerjoin(
            Category,
            and_(
                Category.id == Transaction.category_id,
                Category.household_id == Transaction.household_id,
            ),
        )
        .options(
            selectinload(Transaction.tags),
            selectinload(Transaction.splits).selectinload(Transaction.tags),
        )
    )


async def _transaction_response(db: AsyncSession, row):
    if row is None:
        return None
    return (await _transaction_responses(db, [row]))[0]


async def _transaction_responses(db: AsyncSession, rows):
    """Use the income calculator's merchant identity, never its sample's ID.

    Load mappings once per response page, then share the Python normalizer
    with income calculation (including legacy, unnormalized descriptors).
    Joining by sample ID can duplicate a renamed sample or retain an obsolete
    source; sample_transaction_id records provenance, not continuing identity.
    """
    if not rows:
        return []
    mappings = (
        await db.execute(
            select(IncomeSourceMatch, IncomeSource)
            .join(
                IncomeSource,
                and_(
                    IncomeSource.id == IncomeSourceMatch.income_source_id,
                    IncomeSource.household_id == IncomeSourceMatch.household_id,
                ),
            )
            .where(
                IncomeSourceMatch.household_id.in_({row[0].household_id for row in rows}),
                IncomeSource.is_active.is_(True),
            )
        )
    ).all()
    by_key = {(match.household_id, match.merchant_key): source for match, source in mappings}
    transactions = []
    for transaction, effective_budget_month in rows:
        source = by_key.get((transaction.household_id, memory.merchant_key(transaction)))
        transaction.effective_budget_month = effective_budget_month
        transaction.income_source_id = source.id if source else None
        transaction.income_source_name = source.name if source else None
        transactions.append(transaction)
    return transactions


def _require_editor(auth: AuthContext) -> None:
    if auth.role == "viewer":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "View-only household members cannot change transactions",
        )


async def _set_budget_excluded(
    db: AsyncSession, household_id: uuid.UUID, transactions: list[Transaction], excluded: bool,
) -> None:
    for transaction in transactions:
        transaction.excluded_from_budget = excluded
    parent_ids = [transaction.id for transaction in transactions if transaction.is_split]
    if parent_ids:
        # A split's amount lives in its children. Explicitly including the
        # whole charge likewise includes every child, even a previously omitted line.
        children = (await db.scalars(select(Transaction).where(
            Transaction.household_id == household_id,
            Transaction.parent_transaction_id.in_(parent_ids),
        ))).all()
        for child in children:
            child.excluded_from_budget = excluded


def _paycheck_eligible(transaction: Transaction, account: Account) -> bool:
    return (
        transaction.amount > 0 and not transaction.pending
        and not transaction.excluded_from_budget and not transaction.is_transfer
        and not transaction.is_split and transaction.parent_transaction_id is None
        and account.kind != AccountKind.liability
    )


@router.get("/{transaction_id}/paycheck-preview")
async def paycheck_preview(
    transaction_id: uuid.UUID,
    income_source_id: uuid.UUID | None = None,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    transaction = await db.scalar(select(Transaction).where(
        Transaction.id == transaction_id, Transaction.household_id == auth.household_id,
    ))
    if transaction is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Transaction not found")
    account = await db.scalar(select(Account).where(
        Account.id == transaction.account_id, Account.household_id == auth.household_id,
    ))
    if account is None or not _paycheck_eligible(transaction, account):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Only completed deposits into asset accounts can be mapped as paychecks")
    key = memory.merchant_key(transaction)
    if not key:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "This transaction has no reusable merchant identity")
    source = None
    if income_source_id is not None:
        source = await db.scalar(select(IncomeSource).where(
            IncomeSource.id == income_source_id, IncomeSource.household_id == auth.household_id,
            IncomeSource.is_active.is_(True),
        ))
        if source is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Income source not found")
    candidates = (await db.scalars(select(Transaction).join(Account, and_(
        Account.id == Transaction.account_id, Account.household_id == Transaction.household_id,
    )).where(
        Transaction.household_id == auth.household_id,
        Transaction.amount > 0, Transaction.pending.is_(False),
        Transaction.excluded_from_budget.is_(False), Transaction.is_transfer.is_(False),
        Transaction.is_split.is_(False), Transaction.parent_transaction_id.is_(None),
        Account.kind != AccountKind.liability,
    ).order_by(Transaction.posted_date.desc(), Transaction.id))).all()
    matches = [item for item in candidates if memory.merchant_key(item) == key]
    month = transaction.posted_date.replace(day=1)
    budget = await db.scalar(select(Budget).where(Budget.household_id == auth.household_id, Budget.month == month))
    income = await month_breakdown(db, auth.household_id, month, budget.extra_paycheque if budget else None)
    one_time = budget.additional_income if budget else Decimal("0")
    before = await adaptive_income_breakdown(db, auth.household_id, month, income, one_time)
    after = await adaptive_income_breakdown(db, auth.household_id, month, income, one_time, mapping_overrides={key: source})
    return {
        "merchant_identity": key,
        "matching_count": len(matches),
        "matches": [{"id": item.id, "posted_date": item.posted_date, "amount": item.amount,
                     "description": item.merchant_name or item.original_description} for item in matches[:50]],
        "month": month,
        "income_source_id": source.id if source else None,
        "configured_per_check": source.amount if source else None,
        "transaction_overage": max(Decimal("0"), transaction.amount - source.amount) if source else Decimal("0"),
        "adaptive_adjustment_before": before["adaptive_income_adjustment"],
        "adaptive_adjustment_after": after["adaptive_income_adjustment"],
        "expected_income_change": after["adaptive_income_adjustment"] - before["adaptive_income_adjustment"],
    }


@router.get("/{transaction_id}", response_model=TransactionResponse)
async def get_transaction(
    transaction_id: uuid.UUID,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    row = (await db.execute(_transaction_response_query().where(
        Transaction.id == transaction_id, Transaction.household_id == auth.household_id,
    ))).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Transaction not found")
    return await _transaction_response(db, row)


@router.put("/{transaction_id}/income-source", response_model=TransactionResponse)
async def set_transaction_income_source(
    transaction_id: uuid.UUID,
    payload: TransactionIncomeSourceUpdate,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Map this deposit's stable merchant identity to a configured earner."""

    _require_editor(auth)
    row = (
        await db.execute(
            select(Transaction, Account)
            .join(
                Account,
                and_(
                    Account.id == Transaction.account_id,
                    Account.household_id == Transaction.household_id,
                ),
            )
            .where(
                Transaction.id == transaction_id,
                Transaction.household_id == auth.household_id,
            )
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Transaction not found")
    transaction, account = row
    if not _paycheck_eligible(transaction, account):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Only completed deposits into asset accounts can be mapped as paychecks",
        )
    key = memory.merchant_key(transaction)
    if not key:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "This transaction has no reusable merchant identity",
        )

    if payload.income_source_id is None:
        await db.execute(
            delete(IncomeSourceMatch).where(
                IncomeSourceMatch.household_id == auth.household_id,
                IncomeSourceMatch.merchant_key == key,
            )
        )
        event = "finance.paycheck_identity_removed"
    else:
        source = await db.scalar(
            select(IncomeSource).where(
                IncomeSource.id == payload.income_source_id,
                IncomeSource.household_id == auth.household_id,
                IncomeSource.is_active.is_(True),
            )
        )
        if source is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Income source not found")
        statement = insert(IncomeSourceMatch).values(
            household_id=auth.household_id,
            income_source_id=source.id,
            sample_transaction_id=transaction.id,
            merchant_key=key,
            sample_label=(
                transaction.merchant_name or transaction.original_description
            )[:255],
        )
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=["household_id", "merchant_key"],
                set_={
                    "income_source_id": statement.excluded.income_source_id,
                    "sample_transaction_id": statement.excluded.sample_transaction_id,
                    "sample_label": statement.excluded.sample_label,
                    "updated_at": func.now(),
                },
            )
        )
        event = "finance.paycheck_identity_mapped"

    await record_security_event(
        db,
        event,
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={
            "transaction_id": transaction.id,
            "income_source_id": payload.income_source_id,
            "merchant_key": key,
        },
    )
    await db.commit()
    updated = await _transaction_response(
        db,
        (
            await db.execute(
                _transaction_response_query()
                .execution_options(populate_existing=True)
                .where(Transaction.id == transaction.id)
            )
        ).one_or_none()
    )
    if updated is None:  # pragma: no cover - commit/readback invariant
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Transaction readback failed")
    return updated


@router.get("", response_model=list[TransactionResponse])
async def list_transactions(
    start: date | None = None,
    end: date | None = None,
    account_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    search: str | None = None,
    min_amount: Decimal | None = None,
    max_amount: Decimal | None = None,
    reviewed: bool | None = None,
    include_split_lines: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    query = _transaction_response_query().where(
        Transaction.household_id == auth.household_id
    )
    if not include_split_lines:
        # One row per bank charge by default. The lines travel inside their
        # parent's `splits`, so nothing is hidden — but a ledger that listed
        # both would show the same money twice.
        query = query.where(Transaction.parent_transaction_id.is_(None))
    if start:
        query = query.where(Transaction.posted_date >= start)
    if end:
        query = query.where(Transaction.posted_date <= end)
    if account_id:
        query = query.where(Transaction.account_id == account_id)
    if category_id:
        query = query.where(Transaction.category_id == category_id)
    if search:
        query = query.where(
            Transaction.normalized_merchant.ilike(f"%{search.lower()}%")
            | Transaction.original_description.ilike(f"%{search}%")
        )
    if min_amount is not None:
        query = query.where(Transaction.amount >= min_amount)
    if max_amount is not None:
        query = query.where(Transaction.amount <= max_amount)
    if reviewed is not None:
        query = query.where(Transaction.reviewed.is_(reviewed))
    rows = (
        await db.execute(
            query.order_by(
                Transaction.posted_date.desc(), Transaction.created_at.desc()
            )
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return await _transaction_responses(db, rows)


@router.post("", response_model=TransactionResponse, status_code=201)
async def create_transaction(
    payload: TransactionCreate,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    _require_editor(auth)
    account = await db.scalar(
        select(Account).where(
            Account.id == payload.account_id,
            Account.household_id == auth.household_id,
            Account.is_hidden.is_(False),
        )
    )
    if not account:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found")
    if payload.category_id:
        category_exists = await db.scalar(
            select(Category.id).where(
                Category.id == payload.category_id,
                Category.household_id == auth.household_id,
            )
        )
        if not category_exists:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    transaction = Transaction(
        household_id=auth.household_id,
        account_id=account.id,
        category_id=payload.category_id,
        merchant_name=payload.merchant_name,
        original_description=payload.merchant_name,
        normalized_merchant=normalize_merchant(payload.merchant_name),
        amount=payload.amount,
        posted_date=payload.posted_date,
        notes=payload.notes,
        reviewed=payload.reviewed,
        categorization_source="manual",
    )
    requested_tag_ids = set(payload.tag_ids)
    transaction.tags = (
        (
            await db.scalars(
                select(Tag).where(
                    Tag.household_id == auth.household_id,
                    Tag.id.in_(requested_tag_ids),
                )
            )
        ).all()
        if requested_tag_ids
        else []
    )
    if len(transaction.tags) != len(requested_tag_ids):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid tag")
    db.add(transaction)
    await db.flush()
    await record_security_event(
        db,
        "finance.transaction_created",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={"transaction_id": transaction.id, "manual": True},
    )
    await db.commit()
    created = await _transaction_response(
        db,
        (
            await db.execute(
                _transaction_response_query()
                .execution_options(populate_existing=True)
                .where(Transaction.id == transaction.id)
            )
        ).one_or_none()
    )
    if created is None:  # pragma: no cover - commit/readback invariant
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Transaction readback failed",
        )
    return created


def _review_needs_a_category(
    is_transfer: bool, excluded_from_budget: bool, is_split: bool = False
) -> bool:
    """
    Whether a row must carry a category before anybody can mark it reviewed.

    The rule exists so a spending transaction is not waved through
    uncategorised. A transfer has no category *by design* and an excluded row
    is outside every budget, so demanding one leaves them permanently stuck:
    eighteen of Alex's card payments sat in "needs review" reading
    "Uncategorized · not counted" with nothing a person could press to clear
    them. That is what "the transactions I review do not save" was — they never
    saved at all.

    **A split parent is the third case, and it took until 1.69.0 to notice.**
    Its category is None on purpose — the lines carry the categories, and
    `countable()` keeps the parent out of every total. So a five-way Venmo
    split could never be marked reviewed, and any save that carried
    `reviewed: true` was refused with a message about categories. Found while
    fixing something else entirely, which is the usual way.

    One predicate, because both `PATCH /transactions/{id}` and this router's
    `POST /transactions/review` decide it. When they disagreed, the tick
    refused and "approve all" silently skipped, which looks identical to a
    review that did not persist.
    """
    return not is_transfer and not excluded_from_budget and not is_split


@router.post("/review", response_model=BulkReviewResponse)
async def bulk_review(
    payload: BulkReviewRequest,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    Mark a set of transactions reviewed in one step. Review is an
    organizational judgement, not a financial mutation, so it is open to
    members but still never to viewers.
    """
    _require_editor(auth)
    pending = select(Transaction).where(
        Transaction.household_id == auth.household_id,
        Transaction.reviewed.is_(False),
    )
    if payload.transaction_ids is not None:
        pending = pending.where(Transaction.id.in_(payload.transaction_ids))
    requested = (
        await db.scalars(
            pending.order_by(Transaction.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    approving = [
        item
        for item in requested
        if item.category_id is not None
        or not _review_needs_a_category(
            item.is_transfer, item.excluded_from_budget, item.is_split
        )
    ]

    for transaction in approving:
        transaction.reviewed = True
        # Approving a suggestion is a person agreeing with it, which is the
        # same signal as choosing it by hand. Remembering it here is what stops
        # the identical question being asked again next month.
        if transaction.category_id is not None:
            await memory.remember(db, auth.household_id, transaction)
    await record_security_event(
        db,
        "finance.transactions_reviewed",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={
            "reviewed": len(approving),
            "skipped": len(requested) - len(approving),
        },
    )
    await db.commit()
    return BulkReviewResponse(
        reviewed=len(approving),
        skipped_uncategorized=len(requested) - len(approving),
    )


@router.post("/bulk", response_model=BulkTransactionActionResponse)
async def bulk_action(
    payload: BulkTransactionActionRequest,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Apply one explicit, bounded action to household-scoped transactions."""
    _require_editor(auth)
    requested_ids = set(payload.transaction_ids)
    transactions = (
        await db.scalars(
            select(Transaction).where(
                Transaction.household_id == auth.household_id,
                Transaction.id.in_(requested_ids),
            )
        )
    ).all()
    if len(transactions) != len(requested_ids):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "One or more transactions were not found"
        )

    if payload.action == "categorize":
        if payload.category_id is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "Choose a category for bulk categorization",
            )
        category_exists = await db.scalar(
            select(Category.id).where(
                Category.id == payload.category_id,
                Category.household_id == auth.household_id,
            )
        )
        if not category_exists:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
        split_parents = [item for item in transactions if item.is_split]
        if split_parents:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"{len(split_parents)} of these are split across categories. "
                "Edit the split to change how they are categorized.",
            )
        for transaction in transactions:
            transaction.category_id = payload.category_id
            transaction.categorization_source = "manual"
            await memory.remember(db, auth.household_id, transaction)
    else:
        excluded = payload.action == "exclude"
        await _set_budget_excluded(db, auth.household_id, transactions, excluded)

    await record_security_event(
        db,
        "finance.transactions_bulk_updated",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={"action": payload.action, "transactions": len(transactions)},
    )
    await db.commit()
    return BulkTransactionActionResponse(updated=len(transactions))


@router.post("/ai-review", response_model=AiReviewResponse, status_code=202)
async def ai_review(
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Queue local-AI category suggestions for uncategorized transactions."""
    _require_editor(auth)
    if not ai_configured():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "No local AI endpoint is configured. Set LLM_BASE_URL on the "
            "backend and worker.",
        )
    try:
        await load_categorization_rules(db, auth.household_id)
    except SavedRulePatternError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    candidates = (
        await db.scalar(
            select(func.count(Transaction.id)).where(
                Transaction.household_id == auth.household_id,
                Transaction.reviewed.is_(False),
                unreviewed_guess(),
            )
        )
    ) or 0
    if candidates:
        # Publish immediately so the UI has something to show before the
        # worker picks the job up.
        await write_progress(
            auth.household_id,
            state="queued",
            total=candidates,
            processed=0,
            suggested=0,
            abstained=0,
            invalid=0,
            remaining=candidates,
            failed_batches=0,
            started_at=int(time.time()),
            updated_at=int(time.time()),
            error="",
        )
        await enqueue_job("ai_review_household", str(auth.household_id))
    await record_security_event(
        db,
        "automation.ai_review_queued",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={"transactions": candidates},
    )
    await db.commit()
    return AiReviewResponse(queued=candidates)


@router.get("/ai-review/progress", response_model=AiProgressResponse)
async def ai_review_progress(auth: AuthContext = Depends(current_auth)):
    """Progress of the household's running AI categorization, if any."""
    raw = await read_progress(auth.household_id)

    def number(field: str) -> int:
        try:
            return int(raw.get(field) or 0)
        except (TypeError, ValueError):
            return 0

    return AiProgressResponse(
        state=raw.get("state") or "idle",
        total=number("total"),
        processed=number("processed"),
        suggested=number("suggested"),
        abstained=number("abstained"),
        invalid=number("invalid"),
        remaining=number("remaining"),
        failed_batches=number("failed_batches"),
        merchants=number("merchants"),
        merchants_done=number("merchants_done"),
        updated_at=number("updated_at"),
        started_at=number("started_at"),
        error=raw.get("error") or None,
    )


@router.patch("/{transaction_id}", response_model=TransactionResponse)
async def update_transaction(
    transaction_id: uuid.UUID,
    payload: TransactionUpdate,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    _require_editor(auth)
    transaction = await db.scalar(
        select(Transaction)
        .with_for_update()
        .execution_options(populate_existing=True)
        .options(
            selectinload(Transaction.tags),
            selectinload(Transaction.splits).selectinload(Transaction.tags),
        )
        .where(
            Transaction.id == transaction_id,
            Transaction.household_id == auth.household_id,
        )
    )
    if not transaction:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Transaction not found")
    if "excluded_from_budget" in payload.model_fields_set and payload.excluded_from_budget is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "excluded_from_budget cannot be null")
    # **Refuse a category *change*, not every save.** The edit dialog sends
    # `category_id` on every submit, so testing for its presence made a split
    # parent unsavable in every respect: Alex set "count in a different budget
    # month" on a split Venmo charge and got this refusal about categories,
    # which is not what he had touched. A split parent's category is already
    # None, so an unchanged field now passes through.
    if (
        transaction.is_split
        and "category_id" in payload.model_fields_set
        and payload.category_id != transaction.category_id
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This transaction is split across categories. Edit the split "
            "instead, or remove it to categorize the charge as one amount.",
        )
    if (
        transaction.is_split or transaction.is_split_line
    ) and "amount" in payload.model_fields_set:
        # Either direction would leave the lines no longer summing to the
        # charge, which is the one thing a split must always guarantee.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Amounts inside a split are changed by editing the split, so the "
            "lines always add up to the original transaction.",
        )
    # Plaid owns which account a charge belongs to and when it happened. It does
    # *not* get the last word on the amount (its sign is not always what a
    # household means) or on the merchant name (its matching read U-Haul's
    # "UHC RENTAL CENTER #100" as United Healthcare). Both corrections are remembered;
    # the bank's own wording stays in `original_description`.
    provider_owned = {"account_id", "posted_date"}
    if (
        provider_owned.intersection(payload.model_fields_set)
        and not transaction.is_manual
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Plaid manages the account, merchant, and date for this transaction",
        )
    if "account_id" in payload.model_fields_set:
        account = await db.scalar(
            select(Account).where(
                Account.id == payload.account_id,
                Account.household_id == auth.household_id,
                Account.is_hidden.is_(False),
            )
        )
        if not account:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found")
        transaction.account_id = account.id
    if "category_id" in payload.model_fields_set and payload.category_id:
        category_exists = await db.scalar(
            select(Category.id).where(
                Category.id == payload.category_id,
                Category.household_id == auth.household_id,
            )
        )
        if not category_exists:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    if "paid_by_user_id" in payload.model_fields_set:
        await require_household_member_reference(
            db,
            auth.household_id,
            payload.paid_by_user_id,
            field="paid_by_user_id",
        )
    effective_category = (
        payload.category_id
        if "category_id" in payload.model_fields_set
        else transaction.category_id
    )
    excluded = (
        payload.excluded_from_budget
        if "excluded_from_budget" in payload.model_fields_set
        else transaction.excluded_from_budget
    )
    if (
        payload.reviewed is True
        and effective_category is None
        and _review_needs_a_category(
            transaction.is_transfer, excluded, transaction.is_split
        )
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Choose a category before marking this transaction reviewed",
        )
    if "amount" in payload.model_fields_set and not transaction.is_manual:
        # Remember that a person decided, so the next sync stops arguing.
        transaction.amount_overridden = True
    for field in ("merchant_name", "amount", "posted_date"):
        if field in payload.model_fields_set:
            value = getattr(payload, field)
            if value is None:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"{field} cannot be null",
                )
            setattr(transaction, field, value)
    if "merchant_name" in payload.model_fields_set:
        if transaction.is_manual:
            transaction.original_description = payload.merchant_name
        else:
            transaction.merchant_overridden = True
        transaction.normalized_merchant = normalize_merchant(payload.merchant_name)
    if "budget_month" in payload.model_fields_set:
        # Normalised to the first of the month: it names a month, and storing
        # the 14th would make every comparison depend on which day someone
        # happened to pick.
        transaction.budget_month = (
            payload.budget_month.replace(day=1) if payload.budget_month else None
        )
    for field in (
        "category_id",
        "notes",
        "reviewed",
        "excluded_from_budget",
        "paid_by_user_id",
    ):
        if field in payload.model_fields_set:
            setattr(transaction, field, getattr(payload, field))
    if "excluded_from_budget" in payload.model_fields_set:
        await _set_budget_excluded(db, auth.household_id, [transaction], bool(payload.excluded_from_budget))
    if payload.tag_ids is not None:
        requested_tag_ids = set(payload.tag_ids)
        tags_changed = requested_tag_ids != {tag.id for tag in transaction.tags}
        transaction.tags = (
            await db.scalars(
                select(Tag).where(
                    Tag.household_id == auth.household_id,
                    Tag.id.in_(requested_tag_ids),
                )
            )
        ).all()
        if len(transaction.tags) != len(requested_tag_ids):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid tag")
        if tags_changed:
            # Relationship-only edits do not run TimestampMixin.onupdate. An
            # actual tag change must still invalidate in-flight automation;
            # an unchanged tag set or empty PATCH must not become a new edit.
            transaction.updated_at = func.now()
    if "category_id" in payload.model_fields_set:
        if payload.category_id is None:
            # Clearing a category is a person saying the remembered answer was
            # wrong. Keeping the memory would immediately reinstate it.
            await memory.forget(
                db, auth.household_id, memory.merchant_key(transaction)
            )
            transaction.categorization_source = None
        else:
            transaction.categorization_source = "manual"
            await memory.remember(db, auth.household_id, transaction)
    elif payload.reviewed is True and transaction.category_id is not None:
        # The one-row tick is the same human decision as bulk approval. Keep
        # the original source for provenance, but learn the accepted category.
        await memory.remember(db, auth.household_id, transaction)
    await record_security_event(
        db,
        "finance.transaction_updated",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={
            "transaction_id": transaction.id,
            "fields": ",".join(sorted(payload.model_fields_set)),
        },
    )
    await db.commit()
    updated = await _transaction_response(
        db,
        (
            await db.execute(
                _transaction_response_query()
                .execution_options(populate_existing=True)
                .where(Transaction.id == transaction.id)
            )
        ).one_or_none()
    )
    if updated is None:  # pragma: no cover - commit/readback invariant
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Transaction readback failed",
        )
    return updated


async def _reload_with_splits(
    db: AsyncSession, transaction_id: uuid.UUID
) -> Transaction:
    """
    Return the parent with tags and lines loaded, ready to serialize.

    `populate_existing` is load-bearing: the parent is already in this
    session's identity map with its `splits` collection loaded from *before*
    the lines were written. Without it SQLAlchemy hands back that stale empty
    collection and the response claims a split with no lines in it.
    """
    return await _transaction_response(
        db,
        (
            await db.execute(
                _transaction_response_query()
                .execution_options(populate_existing=True)
                .where(Transaction.id == transaction_id)
            )
        ).one_or_none()
    )


async def _lock_split_parent(
    db: AsyncSession, household_id: uuid.UUID, transaction_id: uuid.UUID
) -> None:
    # Hold the same parent lock as Plaid before reading the allocation. Without
    # it a split can validate the pre-sync amount, then write those old lines
    # after the provider commits a different total. Refresh cached state too;
    # load_for_split below still owns the shared split validation/errors.
    await db.scalar(
        select(Transaction)
        .where(
            Transaction.id == transaction_id,
            Transaction.household_id == household_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
        .options(selectinload(Transaction.splits))
    )


@router.put("/{transaction_id}/split", response_model=TransactionResponse)
async def split_transaction(
    transaction_id: uuid.UUID,
    payload: SplitRequest,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    Divide one charge across several categories.

    The whole set of lines is sent every time, so the transaction is never left
    half-split: either the lines reconstruct the parent exactly or nothing is
    written.
    """
    _require_editor(auth)
    try:
        await _lock_split_parent(db, auth.household_id, transaction_id)
        parent = await split_service.load_for_split(
            db, auth.household_id, transaction_id
        )
        paycheck_identity = await db.scalar(
            select(IncomeSourceMatch.id).where(
                IncomeSourceMatch.household_id == auth.household_id,
                IncomeSourceMatch.merchant_key == memory.merchant_key(parent),
            )
        )
        if paycheck_identity is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Remove this recurring paycheck identity before splitting the deposit",
            )
        await split_service.apply_split(
            db,
            auth.household_id,
            parent,
            [line.model_dump() for line in payload.lines],
        )
    except split_service.SplitError as exc:
        await db.rollback()
        raise HTTPException(
            status.HTTP_404_NOT_FOUND
            if "not found" in str(exc).lower()
            else status.HTTP_422_UNPROCESSABLE_CONTENT,
            str(exc),
        ) from exc
    await record_security_event(
        db,
        "finance.transaction_split",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={"transaction_id": transaction_id, "lines": len(payload.lines)},
    )
    await db.commit()
    return await _reload_with_splits(db, transaction_id)


@router.delete("/{transaction_id}/split", response_model=TransactionResponse)
async def unsplit_transaction(
    transaction_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """Fold a split back into a single uncategorized transaction."""
    _require_editor(auth)
    try:
        await _lock_split_parent(db, auth.household_id, transaction_id)
        parent = await split_service.load_for_split(
            db, auth.household_id, transaction_id
        )
        await split_service.clear_split(db, parent)
    except split_service.SplitError as exc:
        await db.rollback()
        raise HTTPException(
            status.HTTP_404_NOT_FOUND
            if "not found" in str(exc).lower()
            else status.HTTP_422_UNPROCESSABLE_CONTENT,
            str(exc),
        ) from exc
    await record_security_event(
        db,
        "finance.transaction_unsplit",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={"transaction_id": transaction_id},
    )
    await db.commit()
    return await _reload_with_splits(db, transaction_id)


@router.delete("/{transaction_id}", status_code=204)
async def delete_transaction(
    transaction_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    _require_editor(auth)
    transaction = await db.scalar(
        select(Transaction).where(
            Transaction.id == transaction_id,
            Transaction.household_id == auth.household_id,
        )
    )
    if transaction and transaction.is_split_line:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This is one line of a split. Remove the split on the original "
            "transaction instead.",
        )
    if not transaction:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Transaction not found")
    if not transaction.is_manual:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Plaid transactions cannot be deleted; exclude this transaction instead",
        )
    await db.delete(transaction)
    await record_security_event(
        db,
        "finance.transaction_deleted",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={"transaction_id": transaction.id},
    )
    await db.commit()


@router.post("/search/interpret")
async def interpret_search(
    payload: dict,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    Turn a sentence into transaction filters.

    The model never touches the database: it returns a small JSON object which
    is validated field by field against a closed schema, and anything
    unrecognised is dropped. A hallucinated filter becomes an ignored filter
    rather than a query.
    """
    from datetime import date as _date

    import httpx

    from app.config import get_settings
    from app.services.ai import _complete, ai_configured
    from app.services.search_query import SYSTEM_PROMPT, parse

    question = str(payload.get("query") or "").strip()[:300]
    if not question:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Nothing to search for")
    if not ai_configured():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "No local AI endpoint is configured, so plain-English search is "
            "unavailable. The filters above still work.",
        )
    await enforce_rate_limit(
        "search", str(auth.user.id), limit=60, window_seconds=10 * 60
    )

    settings = get_settings()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(settings.llm_timeout_seconds)
        ) as client:
            reply = await _complete(
                client,
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": question},
                ],
                # A filter is a handful of keys. Without a cap a reasoning
                # model will happily think for a thousand tokens about
                # "costco".
                max_tokens=220,
                json_mode=True,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"The model could not be reached: {exc}"
        ) from exc

    filters = parse(reply, _date.today())
    return {
        "query": question,
        "filters": filters,
        # Told apart deliberately: no filters and no results look identical on
        # screen and mean opposite things.
        "understood": bool(filters),
    }


@router.post("/import/preview")
async def preview_import(
    account_id: uuid.UUID,
    file: UploadFile = File(...),
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    Read a CSV and show what would be imported. Writes nothing.

    Separate from the import itself on purpose: a misread column turns rent
    into income, and that has to be somebody's decision rather than a heuristic
    running unattended.
    """
    _require_editor(auth)
    account = await db.get(Account, account_id)
    if account is None or account.household_id != auth.household_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such account")

    from app.services.csv_import import ImportError_, find_duplicates, parse

    try:
        result = parse(await file.read())
    except ImportError_ as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    duplicates = await find_duplicates(db, account_id, result["rows"])
    for row in result["rows"]:
        row["duplicate"] = row["row"] in duplicates
    result["duplicates"] = len(duplicates)
    return result


@router.post("/import/commit")
async def commit_import(
    payload: ImportCommit,
    request: Request,
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    """
    Write the rows a person accepted from the preview.

    Takes the rows back rather than re-reading the file, so what is written is
    exactly what was on screen — including any edits and any rows deselected.
    """
    _require_editor(auth)
    account = await db.get(Account, payload.account_id)
    if account is None or account.household_id != auth.household_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such account")

    from datetime import date as _date
    from decimal import Decimal as _Decimal

    from app.services.merchants import normalize_merchant

    created = 0
    for row in payload.rows:
        db.add(
            Transaction(
                household_id=auth.household_id,
                account_id=account.id,
                merchant_name=row.merchant[:255],
                original_description=row.merchant[:500],
                normalized_merchant=normalize_merchant(row.merchant),
                amount=_Decimal(str(row.amount)),
                currency=account.currency or "USD",
                posted_date=_date.fromisoformat(row.posted_date),
                pending=False,
                # Imported rows are unreviewed by design: a file somebody
                # exported is not a decision about categories.
                reviewed=False,
            )
        )
        created += 1
    await record_security_event(
        db,
        "finance.transactions_imported",
        request=request,
        household_id=auth.household_id,
        user_id=auth.user.id,
        details={"account_id": account.id, "transactions": created},
    )
    await db.commit()
    return {"imported": created}
