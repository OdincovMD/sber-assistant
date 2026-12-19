"""Read-only coverage of cumulative credit repayments by confirmed cash."""
from decimal import Decimal

from app.schemas import (
    RepaymentCalendarResponse, RepaymentCoverageMonth, RepaymentCoverageResponse,
)


def build_repayment_coverage(
    calendar: RepaymentCalendarResponse, available_funds: Decimal | None,
) -> RepaymentCoverageResponse:
    zero = Decimal("0.00")
    if available_funds is not None:
        if not available_funds.is_finite() or available_funds < zero:
            raise ValueError("available_funds must be finite and nonnegative")
        if available_funds != available_funds.quantize(zero):
            raise ValueError("available_funds must be precise to kopecks")
        available_funds = available_funds.quantize(zero)

    def shortfall(due: Decimal) -> Decimal | None:
        if due == zero:
            return zero
        if available_funds is None:
            return None
        return max(zero, due - available_funds)

    def status(due: Decimal):
        gap = shortfall(due)
        return "unknown" if gap is None else "shortfall" if gap > zero else "covered"

    return RepaymentCoverageResponse(
        as_of=calendar.as_of,
        available_funds=available_funds,
        total_outstanding=calendar.total_outstanding,
        overdue_amount=calendar.overdue_amount,
        overdue_shortfall=shortfall(calendar.overdue_amount),
        total_shortfall=shortfall(calendar.total_outstanding),
        status=status(calendar.total_outstanding),
        next_deadline=calendar.next_deadline,
        months=[
            RepaymentCoverageMonth(
                month=m.month, amount_due=m.amount_due, cumulative_due=m.cumulative_due,
                shortfall=shortfall(m.cumulative_due), status=status(m.cumulative_due),
            )
            for m in calendar.months
        ],
    )
