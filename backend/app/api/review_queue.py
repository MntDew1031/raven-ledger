"""A small, read-only list of ledger transactions needing a decision."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.security import AuthContext, current_auth
from app.services.review_queue import (
    CONFIDENCE_BASIS,
    confidence_for_source,
    review_queue_count_query,
    review_queue_items_query,
    review_reason,
)

router = APIRouter(prefix="/review-queue", tags=["review queue"])


class ReviewQueueItem(BaseModel):
    transaction_id: uuid.UUID
    merchant_name: str | None
    description: str
    amount: Decimal
    posted_date: date
    account_id: uuid.UUID
    account_name: str
    suggested_category_id: uuid.UUID | None
    suggested_category_name: str | None
    categorization_source: str | None
    confidence: Literal["high", "medium", "low", "unknown"]
    confidence_basis: Literal["categorization_source_heuristic"]
    review_reason: str


class ReviewQueueResponse(BaseModel):
    items: list[ReviewQueueItem]
    total: int
    limit: int
    offset: int
    has_more: bool


@router.get("", response_model=ReviewQueueResponse)
async def list_review_queue(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=100_000),
    auth: AuthContext = Depends(current_auth),
    db: AsyncSession = Depends(get_db),
):
    total = int((await db.scalar(review_queue_count_query(auth.household_id))) or 0)
    rows = (
        await db.execute(
            review_queue_items_query(
                auth.household_id,
                limit=limit,
                offset=offset,
            )
        )
    ).all()

    items = []
    for (
        transaction_id,
        merchant_name,
        description,
        amount,
        posted_date,
        account_id,
        account_name,
        category_id,
        category_name,
        categorization_source,
    ) in rows:
        items.append(
            ReviewQueueItem(
                transaction_id=transaction_id,
                merchant_name=merchant_name,
                description=description,
                amount=amount,
                posted_date=posted_date,
                account_id=account_id,
                account_name=account_name,
                suggested_category_id=category_id,
                suggested_category_name=category_name,
                categorization_source=categorization_source,
                confidence=confidence_for_source(categorization_source),
                confidence_basis=CONFIDENCE_BASIS,
                review_reason=review_reason(
                    categorization_source,
                    category_name,
                ),
            )
        )

    return ReviewQueueResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(items) < total,
    )
