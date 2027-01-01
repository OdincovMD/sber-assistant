import unittest
from datetime import date
from decimal import Decimal

from app.schemas import PlannedInflow
from app.services.billing_period_state import PeriodBalance
from app.services.repayment_calendar import build_repayment_calendar, build_reserve_term, build_reserve_window


class RepaymentCalendarTests(unittest.TestCase):
    def test_topups_group_incremental_gaps_and_exclude_return_day(self):
        today = date(2026, 12, 28)
        first, second, arrival = date(2026, 12, 27), date(2027, 1, 31), date(2027, 2, 1)
        balances = [
            PeriodBalance(i, today, deadline, Decimal(spent), Decimal(paid))
            for i, (deadline, spent, paid) in enumerate([
                (second, "12", "0"), (arrival, "100", "0"), (first, "19", "2"),
                (second, "5.01", "1"), (first, "8", "0"),
            ])
        ]
        result = build_reserve_term(balances, today, Decimal("100"), Decimal("80"),
                                    funds_available_on=arrival)
        self.assertEqual([(t.deadline, t.amount) for t in result.topups_before_return],
                         [(first, Decimal("5")), (second, Decimal("16.01"))])
        self.assertEqual(result.shortfall_before_return, Decimal("21.01"))

    def test_projected_topups_use_each_inflow_once_and_only_by_its_deadline(self):
        days = [date(2026, 12, day) for day in range(25, 30)]
        balances = [PeriodBalance(i, day, day, Decimal("10"), Decimal("0"))
                    for i, day in enumerate(days)]
        inflows = [PlannedInflow(available_on=days[i], amount=Decimal(amount))
                   for i, amount in [(4, "100"), (1, "7.01"), (1, "10"), (3, "10")]]
        result = build_reserve_term(balances, days[1], Decimal("20"), Decimal("15"),
                                    funds_available_on=days[4], planned_inflows=inflows)
        self.assertEqual(result.shortfall_before_return, Decimal("35.00"))
        projection = result.with_planned_inflows
        self.assertEqual([(t.deadline, t.amount) for t in projection.topups_before_return],
                         [(days[0], Decimal("5")), (days[2], Decimal("2.99"))])
        self.assertEqual(projection.shortfall_before_return, Decimal("7.99"))
        self.assertEqual(projection.first_uncovered_deadline, days[0])
        self.assertIsNone(projection.latest_unavailable_through)
        self.assertEqual(projection.amount_to_return, Decimal("0.00"))
        self.assertEqual(projection.additional_cash_needed, Decimal("0.00"))

    def test_projected_deadline_checks_payments_beyond_selected_return_date(self):
        today = date(2026, 12, 30)
        first, second = date(2027, 1, 5), date(2027, 1, 12)
        balances = [
            PeriodBalance(i, today, deadline, Decimal("10"), Decimal("0"))
            for i, deadline in enumerate([first, second])
        ]
        for income, expected_deadline, expected_last_day in [
            ("12", second, date(2027, 1, 11)),
            ("20", None, None),
        ]:
            with self.subTest(income=income):
                result = build_reserve_term(
                    balances, today, Decimal("10"), Decimal("10"), funds_available_on=first,
                    planned_inflows=[PlannedInflow(available_on=first, amount=Decimal(income))],
                )
                projection = result.with_planned_inflows
                self.assertEqual(result.first_uncovered_deadline, first)
                self.assertEqual(projection.first_uncovered_deadline, expected_deadline)
                self.assertEqual(projection.latest_unavailable_through, expected_last_day)
                self.assertEqual(projection.topups_before_return, [])
                self.assertEqual(projection.shortfall_before_return, Decimal("0.00"))

    def test_projected_amount_respects_withdrawal_terms(self):
        today = date(2026, 12, 30)
        deadline = date(2027, 1, 5)
        balances = [PeriodBalance(1, today, deadline, Decimal("100"), Decimal("0"))]
        for partial, income, returned, extra, excess in [
            (True, "90", "10", "0", "0"),
            (False, "90", "40", "0", "30"),
            (False, "100", "0", "0", "0"),
            (True, "20", "40", "40", "0"),
        ]:
            with self.subTest(partial=partial, income=income):
                result = build_reserve_term(
                    balances, today, Decimal("40"), Decimal("40"), funds_available_on=deadline,
                    partial_withdrawal_allowed=partial,
                    planned_inflows=[PlannedInflow(available_on=deadline, amount=Decimal(income))],
                )
                projection = result.with_planned_inflows
                self.assertEqual(projection.amount_to_return, Decimal(returned))
                self.assertEqual(projection.additional_cash_needed, Decimal(extra))
                self.assertEqual(projection.excess_withdrawal, Decimal(excess))

    def test_funding_schedule_spends_deposit_once_and_carries_cash_forward(self):
        today = date(2027, 1, 1)
        first, maturity, last = (date(2027, 1, day) for day in (5, 10, 15))
        balances = [
            PeriodBalance(i, today, deadline, Decimal(amount), Decimal("0"))
            for i, (deadline, amount) in enumerate([(first, "20"), (maturity, "25"), (last, "10")])
        ]
        for partial, expected in [
            (True, [(first, "15", "0", "25"), (maturity, "25", "0", "0")]),
            (False, [(first, "40", "0", "0")]),
        ]:
            with self.subTest(partial=partial):
                result = build_reserve_term(
                    balances, today, Decimal("40"), Decimal("40"),
                    funds_available_on=maturity, partial_withdrawal_allowed=partial,
                    planned_inflows=[
                        PlannedInflow(available_on=first, amount=Decimal("5")),
                        PlannedInflow(available_on=last, amount=Decimal("2")),
                    ],
                )
                expected_actions = expected + [(last, "0", "8", "0")]
                self.assertEqual(
                    [(item.action_date, item.amount_from_deposit, item.additional_cash_needed,
                      item.deposit_remaining) for item in result.with_planned_inflows.funding_schedule],
                    [(day, Decimal(amount), Decimal(extra), Decimal(left))
                     for day, amount, extra, left in expected_actions],
                )

    def test_return_amount_includes_all_debts_payable_by_the_action_date(self):
        today = date(2026, 12, 25)
        balances = [
            PeriodBalance(1, today, date(2026, 12, 20), Decimal("42"), Decimal("2")),
            PeriodBalance(2, today, today, Decimal("10"), Decimal("0")),
            PeriodBalance(3, today, today, Decimal("35"), Decimal("0")),
            PeriodBalance(4, today, date(2027, 1, 31), Decimal("150"), Decimal("0")),
        ]
        for as_of, reserve, placed, returned, extra in [
            (today, "50", "30", "30", "35"),
            (date(2026, 12, 19), "50", "30", "20", "0"),
            (date(2026, 12, 19), "100", "50", "35", "0"),
            (today, "300", "50", "0", "0"),
        ]:
            with self.subTest(as_of=as_of, reserve=reserve):
                result = build_reserve_term(balances, as_of, Decimal(reserve), Decimal(placed))
                self.assertEqual(result.amount_to_return, Decimal(returned))
                self.assertEqual(result.additional_cash_needed, Decimal(extra))
                full = build_reserve_term(
                    balances, as_of, Decimal(reserve), Decimal(placed), partial_withdrawal_allowed=False
                )
                expected_return = Decimal(placed) if Decimal(returned) else Decimal("0")
                self.assertEqual(full.amount_to_return, expected_return)
                self.assertEqual(full.excess_withdrawal, expected_return - Decimal(returned))
                self.assertEqual(full.additional_cash_needed, result.additional_cash_needed)
                self.assertEqual(full.first_uncovered_deadline, result.first_uncovered_deadline)
                self.assertEqual(result.excess_withdrawal, 0)

    def test_term_matches_window_at_the_last_affordable_day(self):
        today = date(2026, 12, 24)
        feb = date(2027, 2, 1)
        balances = [
            PeriodBalance(3, today, feb, Decimal("10"), Decimal("2")),
            PeriodBalance(1, today, today, Decimal("50"), Decimal("10")),
            PeriodBalance(2, today, feb, Decimal("12"), Decimal("0")),
        ]
        reserve = Decimal("100")
        for amount, status, deadline, last in [
            ("60.01", "needed_now", today, None),
            ("60", "return_by_date", feb, date(2027, 1, 31)),
            ("40.01", "return_by_date", feb, date(2027, 1, 31)),
            ("40", "no_known_deadline", None, None),
        ]:
            with self.subTest(amount=amount):
                placed = Decimal(amount)
                term = build_reserve_term(balances, today, reserve, placed)
                self.assertEqual(term.status, status)
                self.assertEqual(term.first_uncovered_deadline, deadline)
                self.assertEqual(term.latest_unavailable_through, last)
                if last:
                    self.assertGreaterEqual(
                        build_reserve_window(balances, today, last, reserve).available_to_place, placed
                    )
                    self.assertLess(
                        build_reserve_window(balances, today, deadline, reserve).available_to_place, placed
                    )

    def test_reserve_window_includes_overdue_and_cutoff_after_partial_payments(self):
        balances = [
            PeriodBalance(1, date(2026, 8, 1), date(2026, 11, 30), Decimal("20"), Decimal("5")),
            PeriodBalance(2, date(2026, 9, 1), date(2026, 12, 31), Decimal("55.01"), Decimal("0")),
            PeriodBalance(3, date(2026, 10, 1), date(2027, 1, 31), Decimal("200"), Decimal("20")),
        ]
        for reserve, available, missing in [
            ("100.01", "30.00", "0"), ("70.01", "0", "0"), ("0", "0", "70.01"),
        ]:
            with self.subTest(reserve=reserve):
                result = build_reserve_window(
                    balances, date(2026, 12, 23), date(2026, 12, 31), Decimal(reserve)
                )
                self.assertEqual(result.due_through, Decimal("70.01"))
                self.assertEqual(result.due_later, Decimal("180"))
                self.assertEqual(result.available_to_place, Decimal(available))
                self.assertEqual(result.shortfall, Decimal(missing))

    def test_calendar_groups_debt_by_deadline_and_carries_overdue_forward(self):
        balances = [
            PeriodBalance(1, date(2026, 11, 1), date(2027, 2, 28),
                          Decimal("20.30"), Decimal("0.00")),
            PeriodBalance(2, date(2026, 9, 1), date(2026, 12, 31),
                          Decimal("45.00"), Decimal("10.01")),
            PeriodBalance(3, date(2026, 8, 1), date(2026, 11, 30),
                          Decimal("110.00"), Decimal("10.00")),
            PeriodBalance(4, date(2026, 10, 1), date(2027, 1, 31),
                          Decimal("15.00"), Decimal("15.00")),
            PeriodBalance(5, date(2026, 12, 1), date(2027, 2, 15),
                          Decimal("10.07"), Decimal("0.00")),
        ]

        result = build_repayment_calendar(balances, as_of=date(2026, 12, 31))

        self.assertEqual(result.overdue_amount, Decimal("100.00"))
        self.assertEqual(result.next_deadline, date(2026, 12, 31))
        self.assertEqual(result.total_outstanding, Decimal("165.36"))
        self.assertEqual(
            [(month.month, month.amount_due, month.cumulative_due) for month in result.months],
            [
                ("2026-12", Decimal("34.99"), Decimal("134.99")),
                ("2027-02", Decimal("30.37"), Decimal("165.36")),
            ],
        )

    def test_only_overdue_and_empty_calendar(self):
        period = PeriodBalance(
            1, date(2026, 9, 1), date(2026, 12, 31), Decimal("0.01"), Decimal("0.00")
        )
        for balances, amount in (([period], Decimal("0.01")), ([], Decimal("0.00"))):
            with self.subTest(amount=amount):
                result = build_repayment_calendar(balances, as_of=date(2027, 1, 1))
                self.assertEqual(result.total_outstanding, amount)
                self.assertEqual(result.overdue_amount, amount)
                self.assertIsNone(result.next_deadline)
                self.assertEqual(result.months, [])
