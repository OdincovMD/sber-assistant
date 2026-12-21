import unittest
from datetime import date
from decimal import Decimal

from app.schemas import RepaymentCalendarMonth, RepaymentCalendarResponse
from app.services.repayment_coverage import build_repayment_coverage


class RepaymentCoverageTests(unittest.TestCase):
    def setUp(self):
        self.calendar = RepaymentCalendarResponse(
            as_of=date(2026, 12, 17), total_outstanding=Decimal("135.00"),
            overdue_amount=Decimal("10.00"), next_deadline=date(2027, 1, 31),
            months=[
                RepaymentCalendarMonth(month="2027-01", amount_due=Decimal("25.00"),
                                       cumulative_due=Decimal("35.00")),
                RepaymentCalendarMonth(month="2027-02", amount_due=Decimal("100.00"),
                                       cumulative_due=Decimal("135.00")),
            ],
        )

    def test_cumulative_coverage_does_not_reuse_cash(self):
        result = build_repayment_coverage(self.calendar, Decimal("100.00"))
        self.assertEqual(result.status, "shortfall")
        self.assertEqual(result.overdue_shortfall, Decimal("0.00"))
        self.assertEqual(result.total_shortfall, Decimal("35.00"))
        self.assertEqual([m.status for m in result.months], ["covered", "shortfall"])
        self.assertEqual([m.shortfall for m in result.months],
                         [Decimal("0.00"), Decimal("35.00")])

    def test_unknown_is_distinct_from_zero(self):
        unknown = build_repayment_coverage(self.calendar, None)
        self.assertEqual(unknown.status, "unknown")
        self.assertIsNone(unknown.total_shortfall)
        self.assertIsNone(unknown.overdue_shortfall)
        zero = build_repayment_coverage(self.calendar, Decimal("0"))
        self.assertEqual(zero.total_shortfall, Decimal("135.00"))
        self.assertEqual(zero.overdue_shortfall, Decimal("10.00"))

    def test_exact_coverage(self):
        result = build_repayment_coverage(self.calendar, Decimal("135.00"))
        self.assertEqual(result.status, "covered")
        self.assertEqual(result.total_shortfall, Decimal("0.00"))

    def test_no_debt_with_unknown_funds(self):
        calendar = RepaymentCalendarResponse(
            as_of=date(2026, 12, 17), total_outstanding=Decimal("0.00"),
            overdue_amount=Decimal("0.00"), next_deadline=None, months=[],
        )
        self.assertEqual(build_repayment_coverage(calendar, None).status, "covered")

    def test_invalid_funds(self):
        for amount in ("-1", "NaN", "Infinity", "0.001"):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                build_repayment_coverage(self.calendar, Decimal(amount))
