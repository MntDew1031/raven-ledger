"""
A budget month and a statement month are not the same month.

Alex: "our credit card due dates are not hard set to the first of the month so
a card that has a statement date of the 8th, that month of spending from July
will have to be paid August."
"""

from datetime import date, datetime
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from app.services.cards import statement_close


class TestTheClosingDate:
    def test_an_ordinary_month(self):
        assert statement_close(8, date(2026, 8, 1)) == date(2026, 8, 8)

    def test_a_card_that_closes_on_the_thirty_first_still_closes_in_february(self):
        """
        Unclamped this raises `ValueError` in exactly two months a year, which
        is the worst frequency there is: rare enough to ship, certain enough to
        hit. February 2026 has 28 days.
        """
        assert statement_close(31, date(2026, 2, 1)) == date(2026, 2, 28)

    def test_and_in_a_leap_february(self):
        assert statement_close(31, date(2028, 2, 1)) == date(2028, 2, 29)

    def test_a_thirty_first_in_a_thirty_day_month(self):
        assert statement_close(31, date(2026, 9, 1)) == date(2026, 9, 30)

    @pytest.mark.parametrize("month", range(1, 13))
    def test_every_month_of_the_year_resolves(self, month):
        for day in (1, 15, 28, 29, 30, 31):
            closed = statement_close(day, date(2026, month, 1))
            assert closed.month == month
            assert closed.day <= day


class TestTheCycleTheStatementCovers:
    """
    The window is the previous close (exclusive) to this close (inclusive), so
    consecutive statements tile the calendar without a gap or an overlap. A
    charge cannot be billed twice and cannot fall between two statements.
    """

    def test_consecutive_cycles_meet_exactly(self):
        from app.services.cards import _previous_month

        for month in range(2, 13):
            this_month = date(2026, month, 1)
            closes = statement_close(8, this_month)
            opens = statement_close(8, _previous_month(this_month))
            previous_close = statement_close(8, _previous_month(this_month))
            assert opens == previous_close, "one cycle starts where the last ended"
            assert opens < closes

    def test_july_spending_is_billed_in_august(self):
        from app.services.cards import _previous_month

        august = date(2026, 8, 1)
        opens = statement_close(8, _previous_month(august))
        closes = statement_close(8, august)
        a_july_charge = date(2026, 7, 20)
        assert opens < a_july_charge <= closes, (
            "a charge made on 20 July belongs to the statement that closes "
            "on 8 August, which is the whole point"
        )


class TestWhatACardOwes:
    """
    Alex kept a "Credit Cards" tab whose seven balances summed to one figure —
    $650.00 — that he added to rent to know what he owed. That total is the
    number the panel exists to produce, so the arithmetic under it is worth
    pinning.
    """

    def test_a_balance_is_stored_negative_and_owed_positive(self):
        from decimal import Decimal

        from app.services.cards import amount_owed

        assert amount_owed(Decimal("-350.00")) == Decimal("350.00")

    def test_a_card_in_credit_owes_nothing_rather_than_less_than_nothing(self):
        """
        A refund larger than the balance would otherwise return a negative
        amount and reduce what the *other* six cards owe — one refunded card
        understating the household's total.
        """
        from decimal import Decimal

        from app.services.cards import amount_owed

        assert amount_owed(Decimal("40.00")) == Decimal("0.00")

    def test_an_empty_card_owes_nothing(self):
        from decimal import Decimal

        from app.services.cards import amount_owed

        assert amount_owed(None) == Decimal("0.00")
        assert amount_owed(Decimal("0")) == Decimal("0.00")

    def test_seven_card_balances_sum_correctly(self):
        from decimal import Decimal

        from app.services.cards import amount_owed

        balances = ["-5.00", "-15.00", "-30.00", "0", "0", "-350.00", "-250.00"]
        total = sum(amount_owed(Decimal(b)) for b in balances)
        assert total == Decimal("650.00")


class TestTheOrderTheCardsAppearIn:
    def test_a_card_with_no_statement_day_sorts_last_without_exploding(self):
        """
        `closes_on` is None for those, and comparing None with a date raises
        TypeError — a crash on exactly the households that have not finished
        configuring, which is all of them at first.
        """
        from datetime import date

        from app.services.cards import card_order

        rows = [
            {"closes_on": None, "paid": False},
            {"closes_on": date(2026, 8, 7), "paid": False},
            {"closes_on": date(2026, 8, 2), "paid": True},
        ]
        ordered = sorted(rows, key=card_order)
        assert ordered[0]["closes_on"] == date(2026, 8, 7)
        assert ordered[1]["closes_on"] == date(2026, 8, 2)
        assert ordered[2]["closes_on"] is None

    def test_unpaid_comes_before_paid(self):
        from datetime import date

        from app.services.cards import card_order

        rows = [
            {"closes_on": date(2026, 8, 1), "paid": True},
            {"closes_on": date(2026, 8, 25), "paid": False},
        ]
        assert sorted(rows, key=card_order)[0]["paid"] is False


class TestWhatIsStillToPay:
    """Exercise the production allocator rather than a disconnected formula."""

    @staticmethod
    def entry(amount, day, transfer=False):
        import uuid

        return SimpleNamespace(id=uuid.uuid4(), amount=D(amount), posted_date=day,
                               budget_month=day.replace(day=1), is_transfer=transfer)

    def test_only_older_charges_are_carried_and_partial_payments_clear_them_first(self):
        from app.services.cards import allocate_card_history

        july = self.entry("-100", date(2026, 7, 20))
        august = self.entry("-200", date(2026, 8, 2))
        lots, difference = allocate_card_history([july, august], D("0"), D("300"))
        assert [lot["remaining"] for lot in lots] == [D("100"), D("200")]
        assert difference == 0
        partial = self.entry("150", date(2026, 8, 10), True)
        lots, _ = allocate_card_history([july, august, partial], D("0"), D("150"))
        assert [lot["remaining"] for lot in lots] == [D("0"), D("150")]
        settled = self.entry("150", date(2026, 8, 11), True)
        lots, _ = allocate_card_history([july, august, partial, settled], D("0"), D("0"))
        assert sum(lot["remaining"] for lot in lots) == 0
        assert sum(lot["paid"] for lot in lots) == D("300")

    @pytest.mark.parametrize("gap", [-4, -3, -2, -1, 0, 1, 2, 3, 4])
    @pytest.mark.parametrize("payment_first", [False, True])
    def test_only_same_posted_date_matches_regardless_of_arrival_order(self, gap, payment_first):
        from datetime import timedelta

        from app.services.cards import allocate_card_history

        older = self.entry("-100", date(2026, 7, 20))
        charge = self.entry("-200", date(2026, 8, 5))
        payment = self.entry("200", charge.posted_date + timedelta(days=gap), True)
        pair = [payment, charge] if payment_first else [charge, payment]
        lots, difference = allocate_card_history([older, *pair], D("0"), D("100"))
        remaining = {lot["id"]: lot["remaining"] for lot in lots}
        assert remaining[older.id] == (D("100") if gap == 0 else D("0"))
        assert remaining[charge.id] == (D("0") if gap == 0 else D("100"))
        assert difference == 0

    def test_payment_on_previous_day_uses_fifo_instead_of_funding_a_future_charge(self):
        from app.services.cards import allocate_card_history

        july = self.entry("-100", date(2026, 7, 20))
        payment = self.entry("100", date(2026, 8, 1), True)
        august = self.entry("-100", date(2026, 8, 2))
        lots, difference = allocate_card_history([july, payment, august], D("0"), D("100"))
        assert {lot["id"]: lot["remaining"] for lot in lots} == {july.id: D("0"), august.id: D("100")}
        assert sum(lot["remaining"] for lot in lots if lot["budget_month"] < date(2026, 8, 1)) == 0
        assert difference == 0

    def test_refund_does_not_claim_an_exact_charge_and_charge_cannot_be_matched_twice(self):
        from app.services.cards import allocate_card_history

        older = self.entry("-100", date(2026, 7, 20))
        charge = self.entry("-200", date(2026, 8, 5))
        refund = self.entry("200", date(2026, 8, 5))
        lots, _ = allocate_card_history([older, charge, refund], D("0"), D("100"))
        assert [lot["remaining"] for lot in lots] == [D("0"), D("100")]
        assert sum(lot["paid"] for lot in lots) == 0
        payments = [self.entry("200", date(2026, 8, 5), True) for _ in range(2)]
        lots, _ = allocate_card_history([older, charge, *payments], D("0"), D("0"))
        assert sum(lot["paid"] for lot in lots) == D("300")

    def test_exact_payment_prefers_same_day_over_nearby_charge(self):
        from app.services.cards import allocate_card_history

        nearby = self.entry("-200", date(2026, 8, 4))
        same_day = self.entry("-200", date(2026, 8, 5))
        payment = self.entry("200", date(2026, 8, 5), True)
        lots, _ = allocate_card_history([nearby, same_day, payment], D("0"), D("200"))
        assert [lot["remaining"] for lot in lots] == [D("200"), D("0")]

    def test_same_day_payment_has_priority_over_an_earlier_nearby_payment(self):
        from app.services.cards import allocate_card_history

        june = self.entry("-100", date(2026, 6, 20))
        earlier_payment = self.entry("100", date(2026, 7, 27), True)
        rent = self.entry("-100", date(2026, 7, 30))
        exact_payment = self.entry("100", date(2026, 7, 30), True)
        august = self.entry("-100", date(2026, 8, 1))
        lots, difference = allocate_card_history(
            [june, earlier_payment, rent, exact_payment, august], D("0"), D("100"),
        )
        assert {lot["id"]: lot["remaining"] for lot in lots} == {
            june.id: D("0"), rent.id: D("0"), august.id: D("100"),
        }
        assert {lot["id"]: lot["paid"] for lot in lots} == {
            june.id: D("100"), rent.id: D("100"), august.id: D("0"),
        }
        assert difference == 0

    def test_balance_reconciliation_keeps_unknown_older_debt_and_clamps_a_credit(self):
        from app.services.cards import allocate_card_history

        charge = self.entry("-300", date(2026, 8, 2))
        lots, difference = allocate_card_history([charge], D("0"), D("9000"))
        assert sum(lot["remaining"] for lot in lots) == D("9000")
        assert lots[0]["budget_month"] is None
        assert difference == D("8700")
        lots, difference = allocate_card_history([charge], D("0"), D("0"))
        assert sum(lot["remaining"] for lot in lots) == 0
        assert difference == D("-300")


class TestExplicitReserveSemantics:
    """The additive response names prevent statement payments being spent twice."""

    def test_a_cross_month_statement_separates_reserved_and_unfunded_money(self):
        """$200 is already in August actuals; only July's $100 needs funding."""
        from app.services.cards import card_reserve_semantics

        response = card_reserve_semantics(
            category_spending_already_reserved=D("200.00"),
            card_payment_due_this_month=D("300.00"),
            card_payment_unfunded=D("100.00"),
            new_unbudgeted_card_spending=D("25.00"),
        )

        assert response == {
            "category_spending_already_reserved": D("200.00"),
            "card_payment_due_this_month": D("300.00"),
            "card_payment_unfunded": D("100.00"),
            "new_unbudgeted_card_spending": D("25.00"),
            "avoid_double_counting_notice": (
                "Do not add card payments or card spending to budget actuals: "
                "category_spending_already_reserved and "
                "new_unbudgeted_card_spending are already included there. Only "
                "card_payment_unfunded may be subtracted from remaining funds "
                "without double counting."
            ),
        }
        assert (
            response["card_payment_due_this_month"] - response["category_spending_already_reserved"]
            == response["card_payment_unfunded"]
        )

    @pytest.mark.asyncio
    async def test_statement_response_retains_legacy_totals_and_adds_safe_names(self):
        """A $100 July + $200 August statement must not consume $300 twice."""
        import uuid

        from app.services.cards import statement_obligations

        card = SimpleNamespace(
            id=uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
            current_balance=D("-300.00"),
            opening_balance=D("0"),
            statement_day=8,
            name="Fixture Card",
            owner_name=None,
        )

        class _Cards:
            def all(self):
                return [card]

        class _Database:
            # scalar calls are, in order: unbudgeted month spending, statement
            # net charges, older-budget-month charges, current-month actuals,
            # and a statement payment.
            scalar_values = iter([D("25.00"), D("-300.00"), D("-100.00"), D("200.00"), D("0.00")])

            async def scalars(self, _statement):
                return _Cards()

            async def scalar(self, _statement):
                return next(self.scalar_values)

            async def execute(self, _statement):
                entries = [SimpleNamespace(
                    id=uuid.uuid4(), account_id=card.id, amount=amount,
                    posted_date=posted, is_transfer=False, budget_month=month,
                    is_spending=True,
                ) for amount, posted, month in [
                    (D("-100"), date(2026, 7, 20), datetime(2026, 7, 1)),
                    (D("-200"), date(2026, 8, 2), datetime(2026, 8, 1)),
                ]]
                return SimpleNamespace(all=lambda: entries)

        response = await statement_obligations(
            _Database(),
            uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            date(2026, 8, 1),
            date(2026, 8, 1),
        )

        assert response["due_total"] == D("300.00")
        assert response["unpaid_total"] == D("300.00")
        assert response["unbudgeted_total"] == D("100.00")
        assert response["category_spending_already_reserved"] == D("200.00")
        assert response["card_payment_due_this_month"] == D("300.00")
        assert response["card_payment_unfunded"] == D("100.00")
        assert response["new_unbudgeted_card_spending"] == D("25.00")
        assert "Only card_payment_unfunded" in response["avoid_double_counting_notice"]

    def test_a_settled_statement_keeps_the_historical_reserved_amount(self):
        """Paying the bill changes what is unfunded, not what actuals contain."""
        from app.services.cards import card_reserve_semantics

        response = card_reserve_semantics(
            category_spending_already_reserved=D("200.00"),
            card_payment_due_this_month=D("300.00"),
            card_payment_unfunded=D("0.00"),
            new_unbudgeted_card_spending=D("0.00"),
        )

        assert response["category_spending_already_reserved"] == D("200.00")
        assert response["card_payment_due_this_month"] == D("300.00")
        assert response["card_payment_unfunded"] == D("0.00")

    def test_unbudgeted_spending_uses_effective_month_and_positive_saved_lines(self):
        """Zero-dollar lines and uncategorized charges do not claim funding."""
        import uuid

        from app.services.cards import unbudgeted_card_spending_query

        statement = unbudgeted_card_spending_query(
            uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            date(2026, 8, 1),
            [uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")],
        )
        sql = str(
            statement.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )

        assert (
            "budget_lines.planned_amount + budget_lines.rollover_amount > 0"
            in sql
        )
        assert "budgets.month = '2026-08-01'" in sql
        assert "transactions.category_id IS NULL" in sql
        assert "transactions.category_id NOT IN" in sql
        assert "date_trunc('month', transactions.budget_month)" in sql
        assert "accounts.kind" not in sql, "the caller supplies only visible card ids"
