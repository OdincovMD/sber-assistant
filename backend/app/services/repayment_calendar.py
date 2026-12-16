"""Monthly schedule of outstanding credit card repayments."""

from datetime import date
from decimal import Decimal
from typing import Iterable

from app.schemas import RepaymentCalendarMonth, RepaymentCalendarResponse
from app.services.billing_period_state import PeriodBalance, iter_unpaid_periods


def build_repayment_calendar(
    balances: Iterable[PeriodBalance],
    as_of: date,
) -> RepaymentCalendarResponse:
    zero = Decimal("0.00")
    overdue_amount = zero
    next_deadline = None
    due_by_month: dict[date, Decimal] = {}
    for period, outstanding in iter_unpaid_periods(balances):
        deadline = period.grace_deadline
        if deadline < as_of:
            overdue_amount += outstanding
            continue
        if next_deadline is None:
            next_deadline = deadline
        month = deadline.replace(day=1)
        due_by_month[month] = due_by_month.get(month, zero) + outstanding

    cumulative_due = overdue_amount
    months = []
    for month, amount_due in due_by_month.items():
        cumulative_due += amount_due
        months.append(
            RepaymentCalendarMonth(
                month=month.strftime("%Y-%m"),
                amount_due=amount_due,
                cumulative_due=cumulative_due,
            )
        )

    return RepaymentCalendarResponse(
        as_of=as_of,
        total_outstanding=cumulative_due,
        overdue_amount=overdue_amount,
        next_deadline=next_deadline,
        months=months,
    )
