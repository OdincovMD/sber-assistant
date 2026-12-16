"""Read-only projection of a credit card repayment."""

from decimal import Decimal
from typing import Iterable

from app.schemas import RepaymentPeriodPreview, RepaymentPreviewResponse
from app.services.billing_period_state import PeriodBalance, iter_unpaid_periods
from app.services.payment_allocation import allocate_payment_fifo


def build_repayment_preview(
    amount: Decimal, balances: Iterable[PeriodBalance],
) -> RepaymentPreviewResponse:
    """Use actual balances even if a stored period closure flag is stale."""
    zero = Decimal("0.00")
    amount = amount.quantize(zero)
    debts = list(iter_unpaid_periods(balances))

    allocations, remainder = allocate_payment_fifo(
        amount, ((period.period_id, debt) for period, debt in debts)
    )
    by_id = {a.period_id: a.amount for a in allocations}
    periods = []
    for period, debt in debts:
        allocated = by_id.get(period.period_id, zero)
        periods.append(
            RepaymentPeriodPreview(
                period_id=period.period_id,
                month=period.month.strftime("%Y-%m"),
                grace_deadline=period.grace_deadline,
                outstanding_before=debt,
                allocated=allocated,
                outstanding_after=debt - allocated,
            )
        )

    total_before = sum((p.outstanding_before for p in periods), zero)
    allocated_total = amount - remainder
    return RepaymentPreviewResponse(
        amount=amount,
        total_before=total_before,
        allocated=allocated_total,
        unallocated=remainder,
        total_after=total_before - allocated_total,
        next_deadline=next(
            (p.grace_deadline for p in periods if p.outstanding_after), None
        ),
        periods=periods,
    )
