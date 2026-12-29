from __future__ import annotations

from decimal import Decimal

import pytest

from raven_ledger_mcp.validation import (
    bounded_amount,
    date_range,
    month_start,
    optional_amount,
    transaction_params,
)


def test_month_and_date_ranges_are_strict() -> None:
    assert month_start("2026-08") == "2026-08-01"
    assert date_range("2026-08-01", "2026-08-31") == ("2026-08-01", "2026-08-31")

    for invalid in ("2026-8", "2026-08-01", "not-a-month"):
        with pytest.raises(ValueError):
            month_start(invalid)
    with pytest.raises(ValueError, match="on or before"):
        date_range("2026-09-01", "2026-08-01")
    with pytest.raises(ValueError, match="10 years"):
        date_range("2010-01-01", "2026-01-01")


def test_transaction_parameters_are_bounded_and_canonical() -> None:
    account_id = "12345678-1234-5678-1234-567812345678"
    params = transaction_params(
        start="2026-08-01",
        end="2026-08-31",
        account_id=account_id,
        category_id=None,
        search="  Synthetic Market  ",
        min_amount="10.10",
        max_amount="20.20",
        reviewed=False,
        limit=50,
        offset=100,
    )

    assert params == {
        "start": "2026-08-01",
        "end": "2026-08-31",
        "search": "Synthetic Market",
        "account_id": account_id,
        "min_amount": "10.10",
        "max_amount": "20.20",
        "reviewed": False,
        "limit": 50,
        "offset": 100,
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"start": "2026-08-01"},
        {"end": "2026-08-31"},
        {"limit": 0},
        {"limit": 201},
        {"offset": -1},
        {"offset": 100_001},
        {"account_id": "not-a-uuid"},
        {"search": "x" * 201},
        {"min_amount": "30", "max_amount": "20"},
        {"min_amount": "NaN"},
        {"min_amount": "0e-100000"},
        {"max_amount": "0e-999999999"},
        {"min_amount": "1.123456789"},
        {"max_amount": "1" * 65},
    ],
)
def test_transaction_parameter_failures(overrides: dict[str, object]) -> None:
    arguments: dict[str, object] = {
        "start": None,
        "end": None,
        "account_id": None,
        "category_id": None,
        "search": None,
        "min_amount": None,
        "max_amount": None,
        "reviewed": None,
        "limit": 100,
        "offset": 0,
    }
    arguments.update(overrides)
    with pytest.raises(ValueError):
        transaction_params(**arguments)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["0e-100000", "0e-999999999"])
def test_pathological_decimal_exponents_are_rejected_before_formatting(value: str) -> None:
    with pytest.raises(ValueError, match="outside the supported range"):
        optional_amount(value, "amount")
    with pytest.raises(ValueError, match="outside the supported range"):
        bounded_amount(value, "amount", minimum=Decimal("0"))


@pytest.mark.parametrize(
    ("value", "places"),
    [("10.001", 2), ("10.0001", 3), ("1e-3", 2)],
)
def test_write_amount_precision_is_rejected(value: str, places: int) -> None:
    with pytest.raises(ValueError, match=f"more than {places} decimal places"):
        bounded_amount(
            value,
            "amount",
            minimum=Decimal("0"),
            maximum_decimal_places=places,
        )


def test_supported_write_and_read_precision_remains_exact() -> None:
    assert bounded_amount("10.25", "amount", maximum_decimal_places=2) == "10.25"
    assert bounded_amount("10.125", "rate", maximum_decimal_places=3) == "10.125"
    assert optional_amount("10.12345678", "filter") == "10.12345678"
