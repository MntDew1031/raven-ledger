"""
A month is not one twelfth of a year, and the old budget logic treated it as one.

The representative fixture pays $2,000.00 every two weeks. An annual average
is $4,333.33 a month, but only $4,000.00 lands in a two-paycheque month. Ten
months of the year the old calculation over-planned by $333.33.

These call the arithmetic rather than reading its source, so they fail when the
answer changes rather than when the code moves.
"""

import asyncio
from pathlib import Path
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock

from app.models import PayCadence as C
from app.services.income import (
    adaptive_income_components,
    baseline_payments,
    monthly_equivalent,
    payments_in_month,
)

BIWEEKLY_INCOME = Decimal("2000.00")
ANCHOR = date(2026, 1, 2)


class TestTheYearStillAddsUp:
    """
    The safety property. Whatever the month-by-month counts are, they have to
    sum to the cadence's payments per year — otherwise the new month figure
    disagrees with the average it replaces, and one of them is wrong.
    """

    def test_biweekly_sums_to_twenty_six(self):
        counts = [
            payments_in_month(C.biweekly, ANCHOR, date(2026, m, 1))
            for m in range(1, 13)
        ]
        assert sum(counts) == 26
        assert sorted(set(counts)) == [2, 3]
        assert counts.count(3) == 2, "two months a year carry a third cheque"

    def test_weekly_sums_to_fifty_two(self):
        counts = [
            payments_in_month(C.weekly, ANCHOR, date(2026, m, 1))
            for m in range(1, 13)
        ]
        assert sum(counts) == 52
        assert counts.count(5) == 4

    def test_semimonthly_needs_no_anchor_and_sums_to_twenty_four(self):
        counts = [
            payments_in_month(C.semimonthly, None, date(2026, m, 1))
            for m in range(1, 13)
        ]
        assert counts == [2] * 12

    def test_it_holds_across_a_leap_year(self):
        counts = [
            payments_in_month(C.biweekly, date(2028, 1, 7), date(2028, m, 1))
            for m in range(1, 13)
        ]
        assert sum(counts) == 26


class TestBiweeklyIncomeExample:
    def test_two_cheque_month_uses_actual_count(self):
        count = payments_in_month(C.biweekly, ANCHOR, date(2026, 8, 1))
        assert count == 2
        assert BIWEEKLY_INCOME * count == Decimal("4000.00")

    def test_annual_average_is_distinct(self):
        assert monthly_equivalent(BIWEEKLY_INCOME, C.biweekly) == Decimal("4333.33")

    def test_and_the_gap_is_what_the_budget_was_over_planning(self):
        gap = monthly_equivalent(BIWEEKLY_INCOME, C.biweekly) - BIWEEKLY_INCOME * 2
        assert gap == Decimal("333.33")

    def test_a_three_cheque_month_exists_and_is_bigger(self):
        assert payments_in_month(C.biweekly, ANCHOR, date(2026, 7, 1)) == 3
        assert BIWEEKLY_INCOME * 3 == Decimal("6000.00")


class TestWithoutAnAnchorItSaysSoRatherThanGuessing:
    """
    A household that has not given a pay date gets the average, and the caller
    is told the figure is not a count. Returning a plausible number with no way
    to know it was invented is how a wrong figure survives.
    """

    def test_biweekly_without_an_anchor_is_unknowable(self):
        assert payments_in_month(C.biweekly, None, date(2026, 8, 1)) is None

    def test_weekly_without_an_anchor_is_unknowable(self):
        assert payments_in_month(C.weekly, None, date(2026, 8, 1)) is None

    def test_but_monthly_is_always_once(self):
        assert payments_in_month(C.monthly, None, date(2026, 8, 1)) == 1


class TestAnchorsPointingEitherWay:
    """
    People will type the *next* pay date as readily as a past one. Modular
    arithmetic handles both; a loop forward from the anchor would return zero
    for every month before it.
    """

    def test_a_future_anchor_still_counts_a_past_month(self):
        counts = [
            payments_in_month(C.biweekly, date(2026, 12, 25), date(2026, m, 1))
            for m in range(1, 13)
        ]
        assert sum(counts) == 26

    def test_an_anchor_years_ago_agrees_with_a_recent_one(self):
        old = payments_in_month(C.biweekly, date(2006, 1, 6), date(2026, 8, 1))
        recent = payments_in_month(C.biweekly, date(2026, 7, 31), date(2026, 8, 1))
        assert old == recent


class TestBaselines:
    def test_the_two_states_of_the_toggle_are_named_correctly(self):
        assert baseline_payments(C.biweekly) == 2
        assert baseline_payments(C.weekly) == 4
        assert baseline_payments(C.semimonthly) == 2
        assert baseline_payments(C.monthly) == 1


class TestBudgetIncomeLabels:
    """The API must not make a monthly count look like an annual average."""

    def test_exact_month_names_the_count_and_average_separately(self):
        from app.api.budgets import budget_income_fields

        fields = budget_income_fields(
            {
                "month_total": Decimal("6500.00"),
                "average_total": Decimal("6833.33"),
                "exact": True,
            },
            saved_expected_income=Decimal("6833.33"),
        )

        assert fields == {
            "recurring_month_income": Decimal("6500.00"),
            "one_time_income": Decimal("0.00"),
            "one_time_income_label": None,
            "baseline_month_expected_income": Decimal("6500.00"),
            "actual_categorized_income": Decimal("0.00"),
            "adaptive_income_adjustment": Decimal("0.00"),
            "paycheck_overage": Decimal("0.00"),
            "other_categorized_income": Decimal("0.00"),
            "unmapped_recurring_income_floor": Decimal("6500.00"),
            "matched_paycheck_income": Decimal("0.00"),
            "unmatched_categorized_income": Decimal("0.00"),
            "mapped_income_source_count": 0,
            "matched_paycheck_transaction_count": 0,
            "month_expected_income": Decimal("6500.00"),
            "annualized_monthly_average": Decimal("6833.33"),
            "saved_income_estimate": Decimal("6833.33"),
            "month_expected_income_is_exact": True,
            "month_expected_income_source": "counted_paydays",
        }

    def test_saved_estimate_leads_when_paydays_cannot_be_counted(self):
        from app.api.budgets import budget_income_fields

        fields = budget_income_fields(
            {
                "month_total": Decimal("6833.33"),
                "average_total": Decimal("6833.33"),
                "exact": False,
            },
            saved_expected_income=Decimal("7000.00"),
        )

        assert fields["month_expected_income"] == Decimal("7000.00")
        assert fields["month_expected_income_source"] == "saved_budget_estimate"
        assert fields["month_expected_income_is_exact"] is False

    def test_unsaved_month_identifies_the_average_as_an_estimate(self):
        from app.api.budgets import budget_income_fields

        fields = budget_income_fields(
            {
                "month_total": Decimal("6833.33"),
                "average_total": Decimal("6833.33"),
                "exact": False,
            }
        )

        assert fields["month_expected_income"] == Decimal("6833.33")
        assert fields["saved_income_estimate"] is None
        assert fields["month_expected_income_source"] == "annualized_estimate"

    def test_settled_categorized_income_only_raises_the_month_above_its_floor(self):
        from app.api.budgets import budget_income_fields

        fields = budget_income_fields(
            {
                "month_total": Decimal("7000.00"),
                "average_total": Decimal("7000.00"),
                "exact": True,
            },
            actual_categorized_income=Decimal("7050.00"),
        )

        assert fields["baseline_month_expected_income"] == Decimal("7000.00")
        assert fields["actual_categorized_income"] == Decimal("7050.00")
        assert fields["adaptive_income_adjustment"] == Decimal("50.00")
        assert fields["month_expected_income"] == Decimal("7050.00")
        assert fields["annualized_monthly_average"] == Decimal("7000.00")
        assert fields["month_expected_income_source"] == (
            "counted_paydays_plus_actual_income"
        )

    def test_actual_income_never_reduces_the_planned_month_floor(self):
        from app.api.budgets import budget_income_fields

        fields = budget_income_fields(
            {
                "month_total": Decimal("7000.00"),
                "average_total": Decimal("7000.00"),
                "exact": True,
            },
            actual_categorized_income=Decimal("3500.00"),
        )

        assert fields["adaptive_income_adjustment"] == Decimal("0.00")
        assert fields["month_expected_income"] == Decimal("7000.00")

    def test_one_time_income_raises_only_the_month_not_the_annualized_average(self):
        from app.api.budgets import budget_income_fields

        fields = budget_income_fields(
            {
                "month_total": Decimal("7000.00"),
                "average_total": Decimal("7000.00"),
                "exact": True,
            },
            actual_categorized_income=Decimal("8750.00"),
            one_time_income=Decimal("1700.00"),
            one_time_income_label="Synthetic reimbursement",
        )

        assert fields["recurring_month_income"] == Decimal("7000.00")
        assert fields["one_time_income"] == Decimal("1700.00")
        assert fields["baseline_month_expected_income"] == Decimal("8700.00")
        assert fields["adaptive_income_adjustment"] == Decimal("50.00")
        assert fields["month_expected_income"] == Decimal("8750.00")
        assert fields["annualized_monthly_average"] == Decimal("7000.00")

    def test_partial_month_income_does_not_require_guessing_which_deposit_is_pay(self):
        from app.api.budgets import budget_income_fields

        fields = budget_income_fields(
            {
                "month_total": Decimal("7000.00"),
                "average_total": Decimal("7000.00"),
                "exact": True,
            },
            actual_categorized_income=Decimal("3550.00"),
        )

        assert fields["adaptive_income_adjustment"] == Decimal("0.00")
        assert fields["month_expected_income"] == Decimal("7000.00")

    def test_explicit_one_time_income_is_not_counted_again_as_adaptive(self):
        from app.api.budgets import budget_income_fields

        fields = budget_income_fields(
            {
                "month_total": Decimal("7000.00"),
                "average_total": Decimal("7000.00"),
                "exact": True,
            },
            actual_categorized_income=Decimal("7050.00"),
            one_time_income=Decimal("50.00"),
            one_time_income_label="Venmo",
        )

        assert fields["baseline_month_expected_income"] == Decimal("7050.00")
        assert fields["adaptive_income_adjustment"] == Decimal("0.00")
        assert fields["month_expected_income"] == Decimal("7050.00")


class TestAdaptiveIncomeComponents:
    """Expected income separates paycheck variance from unrelated income."""

    def test_mapped_paycheck_adds_only_the_amount_above_its_configured_check(self):
        result = adaptive_income_components(
            paycheck_overage=Decimal("2000.00"),
            unmatched_categorized_income=Decimal("0.00"),
            unmapped_recurring_income=Decimal("0.00"),
            one_time_income=Decimal("0.00"),
        )

        assert result == {
            "paycheck_overage": Decimal("2000.00"),
            "other_categorized_income": Decimal("0.00"),
            "unmapped_recurring_income_floor": Decimal("0.00"),
            "adaptive_income_adjustment": Decimal("2000.00"),
        }

    def test_unmapped_regular_pay_is_reserved_before_other_income_is_added(self):
        result = adaptive_income_components(
            paycheck_overage=Decimal("0.00"),
            unmatched_categorized_income=Decimal("7050.00"),
            unmapped_recurring_income=Decimal("7000.00"),
            one_time_income=Decimal("0.00"),
        )

        assert result["other_categorized_income"] == Decimal("50.00")
        assert result["adaptive_income_adjustment"] == Decimal("50.00")

    def test_mapped_paycheck_overage_and_other_income_are_explained_separately(self):
        result = adaptive_income_components(
            paycheck_overage=Decimal("2000.00"),
            unmatched_categorized_income=Decimal("50.00"),
            unmapped_recurring_income=Decimal("0.00"),
            one_time_income=Decimal("0.00"),
        )

        assert result["paycheck_overage"] == Decimal("2000.00")
        assert result["other_categorized_income"] == Decimal("50.00")
        assert result["adaptive_income_adjustment"] == Decimal("2050.00")

    def test_explicit_one_time_income_is_not_counted_again(self):
        result = adaptive_income_components(
            paycheck_overage=Decimal("0.00"),
            unmatched_categorized_income=Decimal("50.00"),
            unmapped_recurring_income=Decimal("0.00"),
            one_time_income=Decimal("50.00"),
        )

        assert result["other_categorized_income"] == Decimal("0.00")
        assert result["adaptive_income_adjustment"] == Decimal("0.00")


class TestExplicitPaycheckCount:
    def test_two_check_override_does_not_require_an_anchor(self):
        from app.services.income import month_breakdown

        source = type(
            "Source",
            (),
            {
                "id": "salary",
                "name": "Salary",
                "amount": Decimal("2000.00"),
                "cadence": C.biweekly,
                "first_paid_on": None,
            },
        )()
        scalars = type("Scalars", (), {"all": lambda self: [source]})()
        mapped = type("Scalars", (), {"all": lambda self: []})()
        db = AsyncMock()
        db.scalars.side_effect = [scalars, mapped]

        result = asyncio.run(
            month_breakdown(db, "household", date(2026, 9, 1), override=False)
        )

        assert result["exact"] is True
        assert result["sources"][0]["payments"] == 2
        assert result["month_total"] == Decimal("4000.00")

    def test_three_check_override_does_not_require_an_anchor(self):
        from app.services.income import month_breakdown

        source = type(
            "Source",
            (),
            {
                "id": "salary",
                "name": "Salary",
                "amount": Decimal("2000.00"),
                "cadence": C.biweekly,
                "first_paid_on": None,
            },
        )()
        scalars = type("Scalars", (), {"all": lambda self: [source]})()
        mapped = type("Scalars", (), {"all": lambda self: []})()
        db = AsyncMock()
        db.scalars.side_effect = [scalars, mapped]

        result = asyncio.run(
            month_breakdown(db, "household", date(2026, 9, 1), override=True)
        )

        assert result["exact"] is True
        assert result["sources"][0]["payments"] == 3
        assert result["month_total"] == Decimal("6000.00")


class TestPaycheckIdentitySchema:
    def test_bootstrap_places_the_composite_key_on_income_sources(self):
        schema = (
            Path(__file__).resolve().parents[2] / "database" / "schema.sql"
        ).read_text()
        income_sources = schema.split(
            "CREATE TABLE IF NOT EXISTS income_sources (", 1
        )[1].split(");", 1)[0]
        category_groups = schema.split(
            "CREATE TABLE IF NOT EXISTS category_groups (", 1
        )[1].split(");", 1)[0]

        assert "uq_income_sources_id_household" in income_sources
        assert "uq_income_sources_id_household" not in category_groups
        assert "CREATE TABLE IF NOT EXISTS income_source_matches" in schema
