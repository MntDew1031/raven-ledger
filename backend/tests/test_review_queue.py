import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from app.api.review_queue import list_review_queue
from app.services.review_queue import (
    confidence_for_source,
    review_queue_count_query,
    review_queue_items_query,
    review_reason,
)


def _sql(statement) -> str:
    return str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def test_review_queue_query_is_household_scoped_and_returns_income_or_spending():
    household_id = uuid.uuid4()
    sql = _sql(review_queue_items_query(household_id, limit=25, offset=10))

    assert str(household_id) in sql
    assert "transactions.reviewed IS false" in sql
    assert "transactions.pending IS false" in sql
    assert "transactions.amount < 0" not in sql
    # CSV bank imports have no provider id, so provenance must not be used to
    # hide an otherwise actionable charge.
    assert "transactions.provider_transaction_id IS NOT NULL" not in sql
    assert "transactions.parent_transaction_id IS NULL" in sql
    assert "transactions.is_split IS false" in sql
    assert "transactions.is_transfer IS false" in sql
    assert "transactions.excluded_from_budget IS false" in sql
    assert "transactions.posted_date DESC" in sql
    assert "transactions.created_at DESC" in sql
    assert "transactions.id DESC" in sql
    assert "LIMIT 25 OFFSET 10" in sql

    count_sql = _sql(review_queue_count_query(household_id))
    assert str(household_id) in count_sql
    assert "transactions.parent_transaction_id IS NULL" in count_sql
    assert "transactions.is_split IS false" in count_sql


@pytest.mark.parametrize(
    ("source", "level", "reason_fragment"),
    [
        ("household_rule", "high", "household rule"),
        ("merchant_memory", "high", "past household choice"),
        ("provider_category", "medium", "bank's category"),
        ("ai", "medium", "local AI"),
        ("keyword_model", "low", "merchant-keyword match"),
        (None, "unknown", "No category"),
    ],
)
def test_confidence_and_reason_are_explainable_source_heuristics(source, level, reason_fragment):
    category_name = None if source is None else "Dining"

    assert confidence_for_source(source) == level
    assert reason_fragment in review_reason(source, category_name)


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Database:
    def __init__(self, total, rows):
        self.total = total
        self.rows = rows
        self.count_statement = None
        self.items_statement = None

    async def scalar(self, statement):
        self.count_statement = statement
        return self.total

    async def execute(self, statement):
        self.items_statement = statement
        return _Rows(self.rows)


@pytest.mark.asyncio
async def test_endpoint_returns_pagination_metadata_and_provenance_not_probability():
    transaction_id = uuid.uuid4()
    account_id = uuid.uuid4()
    category_id = uuid.uuid4()
    database = _Database(
        total=4,
        rows=[
            (
                transaction_id,
                "Synthetic Market",
                "SYNTHETIC MARKET #42",
                Decimal("-19.25"),
                date(2026, 9, 18),
                account_id,
                "Household Card",
                category_id,
                "Dining",
                "provider_category",
            )
        ],
    )

    result = await list_review_queue(
        limit=1,
        offset=1,
        auth=SimpleNamespace(household_id=uuid.uuid4()),
        db=database,
    )

    assert result.total == 4
    assert result.limit == 1
    assert result.offset == 1
    assert result.has_more is True
    assert len(result.items) == 1
    item = result.items[0]
    assert item.transaction_id == transaction_id
    assert item.account_id == account_id
    assert item.suggested_category_id == category_id
    assert item.confidence == "medium"
    assert item.confidence_basis == "categorization_source_heuristic"
    assert "bank's category" in item.review_reason
    assert "confidence_probability" not in item.model_dump()

    item_sql = _sql(database.items_statement)
    assert "LIMIT 1 OFFSET 1" in item_sql
