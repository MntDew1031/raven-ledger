from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.models import ObligationCadence
from app.schemas import PlannedObligationCreate
from app.services.obligations import due_dates, monthly_equivalent


def obligation(**overrides):
    values = {
        "amount": Decimal("710.00"),
        "cadence": ObligationCadence.monthly,
        "start_date": date(2026, 10, 1),
        "first_due_date": date(2026, 10, 31),
        "end_date": None,
        "is_active": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_future_monthly_obligation_is_not_due_before_its_start_and_clamps_day():
    item = obligation()

    assert due_dates(item, date(2026, 9, 1), date(2026, 10, 1)) == []
    assert due_dates(item, date(2026, 10, 1), date(2026, 11, 1)) == [
        date(2026, 10, 31)
    ]
    assert due_dates(item, date(2027, 2, 1), date(2027, 3, 1)) == [
        date(2027, 2, 28)
    ]


def test_weekly_obligation_respects_end_date():
    item = obligation(
        cadence=ObligationCadence.weekly,
        start_date=date(2026, 9, 1),
        first_due_date=date(2026, 9, 2),
        end_date=date(2026, 9, 16),
    )

    assert due_dates(item, date(2026, 9, 1), date(2026, 10, 1)) == [
        date(2026, 9, 2),
        date(2026, 9, 9),
        date(2026, 9, 16),
    ]


def test_monthly_equivalent_labels_non_monthly_cadence_without_losing_precision():
    assert monthly_equivalent(obligation()) == Decimal("710.00")
    assert monthly_equivalent(
        obligation(amount=Decimal("1200.00"), cadence=ObligationCadence.annual)
    ) == Decimal("100.00")


def test_obligation_schema_rejects_a_due_date_before_the_start():
    with pytest.raises(ValidationError, match="first_due_date"):
        PlannedObligationCreate(
            name="Synthetic car payment",
            amount=Decimal("710.00"),
            cadence=ObligationCadence.monthly,
            start_date=date(2026, 10, 1),
            first_due_date=date(2026, 9, 30),
        )


def test_obligation_schema_rejects_an_end_before_the_first_due_date():
    with pytest.raises(ValidationError, match="end_date"):
        PlannedObligationCreate(
            name="Synthetic car payment",
            amount=Decimal("710.00"),
            cadence=ObligationCadence.monthly,
            start_date=date(2026, 10, 1),
            first_due_date=date(2026, 10, 31),
            end_date=date(2026, 10, 15),
        )


def test_date_max_end_is_inclusive_without_overflowing():
    item = obligation(
        start_date=date(9999, 11, 1),
        first_due_date=date(9999, 11, 30),
        end_date=date.max,
    )

    assert due_dates(item, date(9999, 11, 1), date.max) == [
        date(9999, 11, 30),
        date(9999, 12, 30),
    ]
