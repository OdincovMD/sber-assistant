import unittest
from datetime import date
from decimal import Decimal

from app.schemas import RepaymentPreviewRequest
from app.services.billing_period_state import PeriodBalance
from app.services.repayment_preview import build_repayment_preview


class RepaymentPreviewTests(unittest.TestCase):
    balances = (
        PeriodBalance(1, date(2026, 11, 1), date(2027, 2, 28),
                      Decimal("200.02"), Decimal("0")),
        PeriodBalance(2, date(2026, 9, 1), date(2026, 12, 31),
                      Decimal("80.00"), Decimal("80.00")),
        PeriodBalance(3, date(2026, 10, 1), date(2027, 1, 31),
                      Decimal("150.10"), Decimal("50.09")),
    )

    def test_partial_payment_accounts_for_previous_payments_and_priority(self):
        result = build_repayment_preview(Decimal("100.02"), self.balances)
        self.assertEqual(result.total_before, Decimal("300.03"))
        self.assertEqual(result.allocated, Decimal("100.02"))
        self.assertEqual(result.unallocated, 0)
        self.assertEqual(result.total_after, Decimal("200.01"))
        self.assertEqual(result.next_deadline, date(2027, 2, 28))
        self.assertEqual(
            [(p.period_id, p.allocated, p.outstanding_after) for p in result.periods],
            [(3, Decimal("100.01"), 0), (1, Decimal("0.01"), Decimal("200.01"))],
        )

    def test_unreached_period_stays_in_preview(self):
        result = build_repayment_preview(Decimal("100"), self.balances)
        self.assertEqual(result.next_deadline, date(2027, 1, 31))
        self.assertEqual(result.periods[1].allocated, 0)
        self.assertEqual(result.periods[1].outstanding_after, Decimal("200.02"))

    def test_full_repayment_and_advance(self):
        for extra in (Decimal("0.00"), Decimal("0.01")):
            with self.subTest(extra=extra):
                result = build_repayment_preview(Decimal("300.03") + extra, self.balances)
                self.assertEqual(result.total_after, 0)
                self.assertEqual(result.unallocated, extra)
                self.assertIsNone(result.next_deadline)

    def test_no_debt_leaves_entire_payment_unallocated(self):
        result = build_repayment_preview(Decimal("10"), [])
        self.assertEqual(result.periods, [])
        self.assertIsNone(result.next_deadline)
        self.assertEqual(result.unallocated, Decimal("10"))
        self.assertEqual(result.allocated, 0)

    def test_invalid_amount_is_rejected(self):
        for amount in ("0", "-1", "0.001", "10000000000", "NaN", "Infinity", True):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                RepaymentPreviewRequest(amount=amount)
