import unittest
from datetime import date
from decimal import Decimal

from app.services.billing_period_state import PeriodBalance
from app.services.repayment_calendar import build_repayment_calendar


class RepaymentCalendarTests(unittest.TestCase):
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
