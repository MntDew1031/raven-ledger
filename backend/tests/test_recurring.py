import uuid
from datetime import date, timedelta
from decimal import Decimal

from app.api.recurring import _recurring_response
from app.models import RecurringItem
from app.services.recurring import (
    best_stream,
    classify_cadence,
    evaluate_group,
    observation_status,
)


def monthly_dates(count, start=date(2026, 1, 5)):
    result = []
    current = start
    for _ in range(count):
        result.append(current)
        current = current + timedelta(days=30)
    return result


def test_cadence_classification_bands():
    assert classify_cadence(7) == "weekly"
    assert classify_cadence(14) == "biweekly"
    assert classify_cadence(30) == "monthly"
    assert classify_cadence(91) == "quarterly"
    assert classify_cadence(365) == "yearly"
    assert classify_cadence(3) is None
    assert classify_cadence(45) is None


def test_monthly_subscription_is_detected():
    dates = monthly_dates(6)
    amounts = [Decimal("-15.99")] * 6
    outcome = evaluate_group(dates, amounts)
    assert outcome is not None
    cadence, next_due, average = outcome
    assert cadence == "monthly"
    assert next_due == dates[-1] + timedelta(days=30)
    assert average == Decimal("15.99")


def test_varying_utility_bill_is_detected():
    dates = monthly_dates(5)
    amounts = [
        Decimal("-118.40"),
        Decimal("-131.02"),
        Decimal("-125.77"),
        Decimal("-140.00"),
        Decimal("-122.13"),
    ]
    assert evaluate_group(dates, amounts) is not None


def test_frequent_but_irregular_merchant_is_not_recurring():
    dates = [
        date(2026, 1, 2),
        date(2026, 1, 3),
        date(2026, 1, 4),
        date(2026, 2, 20),
        date(2026, 2, 21),
        date(2026, 4, 2),
    ]
    amounts = [Decimal("-6.50")] * 6
    assert evaluate_group(dates, amounts) is None


def test_wildly_varying_amounts_are_not_recurring():
    dates = monthly_dates(5)
    amounts = [
        Decimal("-20"),
        Decimal("-400"),
        Decimal("-35"),
        Decimal("-900"),
        Decimal("-60"),
    ]
    assert evaluate_group(dates, amounts) is None


def test_two_occurrences_are_not_enough():
    assert evaluate_group([date(2026, 1, 1), date(2026, 2, 1)], [Decimal("-9.99")] * 2) is None


def test_biweekly_paycheck_is_detected_as_inflow_pattern():
    dates = [date(2026, 1, 2) + timedelta(days=14 * n) for n in range(6)]
    amounts = [Decimal("2450.00")] * 6
    outcome = evaluate_group(dates, amounts)
    assert outcome is not None
    assert outcome[0] == "biweekly"


def test_strong_pattern_has_high_bounded_confidence():
    outcome = evaluate_group(
        monthly_dates(6),
        [Decimal("-15.99")] * 6,
    )

    assert outcome is not None
    assert outcome.confidence == Decimal("1.000")
    assert Decimal("0") <= outcome.confidence <= Decimal("1")


def test_weaker_but_accepted_pattern_has_lower_confidence():
    dates = [
        date(2026, 1, 1),
        date(2026, 1, 31),
        date(2026, 3, 2),
        date(2026, 4, 1),
        date(2026, 5, 21),
    ]
    amounts = [
        Decimal("-100"),
        Decimal("-100"),
        Decimal("-100"),
        Decimal("-100"),
        Decimal("-145"),
    ]

    outcome = evaluate_group(dates, amounts)

    assert outcome is not None
    assert outcome.cadence == "monthly"
    assert outcome.confidence == Decimal("0.770")


def test_pattern_status_becomes_stale_after_an_additional_missed_interval():
    status, is_stale = observation_status(
        cadence="monthly",
        last_seen=date(2026, 7, 20),
        next_due=date(2026, 8, 19),
        today=date(2026, 9, 18),
    )

    assert status == "stale"
    assert is_stale is True


def test_pattern_is_overdue_before_it_is_stale():
    status, is_stale = observation_status(
        cadence="monthly",
        last_seen=date(2026, 7, 20),
        next_due=date(2026, 8, 19),
        today=date(2026, 9, 1),
    )

    assert status == "overdue"
    assert is_stale is False


def test_response_labels_detection_basis_and_estimated_due_date():
    item = RecurringItem(
        id=uuid.uuid4(),
        display_name="Acme Payroll deposit",
        direction="inflow",
        cadence="biweekly",
        average_amount=Decimal("1500.00"),
        last_amount=Decimal("1500.00"),
        occurrences=6,
        confidence=Decimal("0.925"),
        last_seen=date(2026, 9, 4),
        next_due=date(2026, 9, 18),
        category_id=None,
        account_id=None,
        is_active=True,
    )

    response = _recurring_response(
        item,
        category_name="Income",
        account_name="Checking",
        today=date(2026, 9, 18),
    )

    assert response.confidence == Decimal("0.925")
    assert response.last_observed_status == "current"
    assert response.is_stale is False
    assert response.next_due_is_estimate is True
    assert response.detection_basis == "transaction_pattern"


def test_a_fee_at_the_same_merchant_does_not_become_the_bill():
    # Fiber Internet: $120 monthly, plus a $2.50 fee ten days after the last bill.
    dates = monthly_dates(6) + [monthly_dates(6)[-1] + timedelta(days=10)]
    amounts = [Decimal("-120.00")] * 6 + [Decimal("-2.50")]
    outcome, members = best_stream(dates, amounts)
    assert outcome.cadence == "monthly"
    assert outcome.average_amount == Decimal("120.00")
    assert 6 not in members  # the fee is not part of the stream
    # Due a month after the last *bill*, not twenty days after the fee.
    assert outcome.next_due == dates[5] + timedelta(days=30)


def test_a_subscription_is_found_among_ordinary_orders_at_the_same_merchant():
    # Amazon: Prime at $14.99 monthly, and orders of all sizes in between.
    prime = monthly_dates(8)
    orders = [date(2026, 1, 9), date(2026, 1, 21), date(2026, 2, 13), date(2026, 3, 1),
              date(2026, 3, 18), date(2026, 4, 2), date(2026, 4, 27), date(2026, 5, 15),
              date(2026, 6, 3), date(2026, 6, 20)]
    order_amounts = ["-6.48", "-12.17", "-43.20", "-8.99", "-15.42", "-27.80", "-11.03",
                     "-5.10", "-19.99", "-13.75"]
    dates = prime + orders
    amounts = [Decimal("-14.99")] * 8 + [Decimal(value) for value in order_amounts]
    assert evaluate_group(dates, amounts) is None  # judged as one group, Prime was lost
    outcome, members = best_stream(dates, amounts)
    assert outcome.cadence == "monthly"
    assert outcome.average_amount == Decimal("14.99")
    assert sorted(members) == list(range(8))


def test_a_varying_bill_keeps_its_whole_history_over_a_few_identical_months():
    dates = monthly_dates(12)
    amounts = [Decimal(value) for value in (
        "-118.40", "-120.00", "-131.02", "-125.77", "-120.00", "-140.00",
        "-122.13", "-120.00", "-128.55", "-119.90", "-133.10", "-126.40",
    )]
    outcome, members = best_stream(dates, amounts)
    assert outcome.cadence == "monthly"
    assert len(members) == 12


def test_noise_alone_is_still_not_recurring():
    dates = [date(2026, 1, 2), date(2026, 1, 3), date(2026, 1, 9), date(2026, 2, 20), date(2026, 3, 1)]
    amounts = [Decimal(value) for value in ("-4.10", "-37.00", "-12.50", "-88.00", "-6.25")]
    assert best_stream(dates, amounts) is None
