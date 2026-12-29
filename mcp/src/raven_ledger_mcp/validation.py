"""Input boundaries shared by Raven Ledger MCP tools."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
import re
from typing import Any


MAX_RANGE_DAYS = 3660
MAX_TRANSACTION_LIMIT = 200
MAX_TRANSACTION_OFFSET = 100_000
MAX_AMOUNT_TEXT_LENGTH = 64
MAX_AMOUNT_DIGITS = 28
MIN_AMOUNT_EXPONENT = -8
MAX_AMOUNT_EXPONENT = 12
AMOUNT_PATTERN = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def month_start(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parsed = date.fromisoformat(f"{value}-01")
    except ValueError:
        raise ValueError("month must use YYYY-MM format.") from None
    if parsed.strftime("%Y-%m") != value:
        raise ValueError("month must use YYYY-MM format.")
    return parsed.isoformat()


def date_range(start: str, end: str) -> tuple[str, str]:
    try:
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
    except ValueError:
        raise ValueError("start and end must use YYYY-MM-DD format.") from None
    if start_date > end_date:
        raise ValueError("start must be on or before end.")
    if (end_date - start_date).days > MAX_RANGE_DAYS:
        raise ValueError("The requested date range cannot exceed 10 years.")
    return start_date.isoformat(), end_date.isoformat()


def optional_uuid(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError):
        raise ValueError(f"{label} must be a valid UUID.") from None


def optional_amount(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    raw = value.strip()
    if not raw or len(raw) > MAX_AMOUNT_TEXT_LENGTH or AMOUNT_PATTERN.fullmatch(raw) is None:
        raise ValueError(f"{label} must be a bounded decimal number.")
    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label} must be a decimal number.") from None
    if not amount.is_finite():
        raise ValueError(f"{label} is outside the supported range.")
    decimal_tuple = amount.as_tuple()
    exponent = int(decimal_tuple.exponent)
    if (
        len(decimal_tuple.digits) > MAX_AMOUNT_DIGITS
        or exponent < MIN_AMOUNT_EXPONENT
        or exponent > MAX_AMOUNT_EXPONENT
        or abs(amount) > Decimal("1000000000000")
    ):
        raise ValueError(f"{label} is outside the supported range.")
    return format(amount, "f")


def required_uuid(value: str, label: str) -> str:
    result = optional_uuid(value, label)
    assert result is not None
    return result


def bounded_amount(
    value: str,
    label: str,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal = Decimal("1000000000000"),
    maximum_decimal_places: int | None = None,
) -> str:
    result = optional_amount(value, label)
    assert result is not None
    amount = Decimal(result)
    if minimum is not None and amount < minimum:
        raise ValueError(f"{label} is below the supported range.")
    if amount > maximum:
        raise ValueError(f"{label} is above the supported range.")
    if maximum_decimal_places is not None:
        exponent = int(amount.as_tuple().exponent)
        if exponent < -maximum_decimal_places:
            raise ValueError(
                f"{label} cannot have more than {maximum_decimal_places} decimal places."
            )
    return result


def bounded_text(
    value: str,
    label: str,
    *,
    maximum: int,
    allow_newlines: bool = False,
) -> str:
    cleaned = value.strip()
    if not cleaned or len(cleaned) > maximum:
        raise ValueError(f"{label} must contain 1 to {maximum} characters.")
    if any(ord(char) < 32 and (not allow_newlines or char not in "\n\r\t") for char in cleaned):
        raise ValueError(f"{label} contains unsupported control characters.")
    return cleaned


def transaction_params(
    *,
    start: str | None,
    end: str | None,
    account_id: str | None,
    category_id: str | None,
    search: str | None,
    min_amount: str | None,
    max_amount: str | None,
    reviewed: bool | None,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    if (start is None) != (end is None):
        raise ValueError("start and end must be provided together.")
    params: dict[str, Any] = {}
    if start is not None and end is not None:
        params["start"], params["end"] = date_range(start, end)
    if not 1 <= limit <= MAX_TRANSACTION_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_TRANSACTION_LIMIT}.")
    if not 0 <= offset <= MAX_TRANSACTION_OFFSET:
        raise ValueError(f"offset must be between 0 and {MAX_TRANSACTION_OFFSET}.")
    if search is not None:
        cleaned = search.strip()
        if not cleaned or len(cleaned) > 200 or any(ord(char) < 32 for char in cleaned):
            raise ValueError("search must contain 1 to 200 printable characters.")
        params["search"] = cleaned
    params.update(
        {
            "account_id": optional_uuid(account_id, "account_id"),
            "category_id": optional_uuid(category_id, "category_id"),
            "min_amount": optional_amount(min_amount, "min_amount"),
            "max_amount": optional_amount(max_amount, "max_amount"),
            "reviewed": reviewed,
            "limit": limit,
            "offset": offset,
        }
    )
    if params["min_amount"] is not None and params["max_amount"] is not None:
        if Decimal(params["min_amount"]) > Decimal(params["max_amount"]):
            raise ValueError("min_amount cannot be greater than max_amount.")
    return {key: value for key, value in params.items() if value is not None}
