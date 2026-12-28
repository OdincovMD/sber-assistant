"""Monthly schedule of outstanding credit card repayments."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable

from app.schemas import (
    RepaymentCalendarMonth, RepaymentCalendarResponse, ReserveTermResponse, ReserveTopUp,
    ReserveWindowResponse,
)
from app.services.billing_period_state import PeriodBalance, iter_unpaid_periods


def build_reserve_window(
    balances: Iterable[PeriodBalance], as_of: date, unavailable_through: date, reserve: Decimal,
) -> ReserveWindowResponse:
    """Keep enough cash on hand for every outstanding deadline through the cutoff."""
    zero = Decimal("0.00")
    due_through = due_later = zero
    for period, outstanding in iter_unpaid_periods(balances):
        if period.grace_deadline <= unavailable_through:
            due_through += outstanding
        else:
            due_later += outstanding

    return ReserveWindowResponse(
        as_of=as_of, unavailable_through=unavailable_through, reserve=reserve,
        due_through=due_through, available_to_place=max(zero, reserve - due_through),
        shortfall=max(zero, due_through - reserve), due_later=due_later,
    )


def build_reserve_term(
    balances: Iterable[PeriodBalance], as_of: date, reserve: Decimal, placement_amount: Decimal,
    *, partial_withdrawal_allowed: bool = True,
    funds_available_on: date | None = None,
) -> ReserveTermResponse:
    """Find the first deadline that retained cash cannot cover in full."""
    retained = reserve - placement_amount
    zero = Decimal("0.00")
    cumulative_due = zero
    first_uncovered = None
    debts = list(iter_unpaid_periods(balances))
    shortfall_before_return = None
    topups = None
    if funds_available_on is not None:
        cash_left = retained
        gaps_by_date: dict[date, Decimal] = {}
        for period, debt in debts:
            deadline = period.grace_deadline
            if deadline >= funds_available_on:
                break
            covered = min(debt, cash_left)
            cash_left -= covered
            if covered < debt:
                gaps_by_date[deadline] = gaps_by_date.get(deadline, zero) + (debt - covered)
        topups = [ReserveTopUp(deadline=day, amount=gap) for day, gap in gaps_by_date.items()]
        shortfall_before_return = sum(gaps_by_date.values(), zero)

    for period, outstanding in debts:
        if first_uncovered is not None and period.grace_deadline > max(first_uncovered, as_of):
            break
        cumulative_due += outstanding
        if first_uncovered is None and cumulative_due > retained:
            first_uncovered = period.grace_deadline

    if first_uncovered is not None:
        needed_now = first_uncovered <= as_of
        gap = cumulative_due - retained
        amount_to_return = min(placement_amount, gap) if partial_withdrawal_allowed else placement_amount
        return ReserveTermResponse(
            as_of=as_of, cash_retained=retained,
            status="needed_now" if needed_now else "return_by_date",
            first_uncovered_deadline=first_uncovered,
            latest_unavailable_through=None if needed_now else first_uncovered - timedelta(days=1),
            amount_to_return=amount_to_return,
            additional_cash_needed=max(zero, gap - amount_to_return),
            excess_withdrawal=max(zero, amount_to_return - gap),
            shortfall_before_return=shortfall_before_return,
            topups_before_return=topups,
        )
    return ReserveTermResponse(
        as_of=as_of, cash_retained=retained, status="no_known_deadline",
        first_uncovered_deadline=None, latest_unavailable_through=None,
        amount_to_return=zero, additional_cash_needed=zero, excess_withdrawal=zero,
        shortfall_before_return=shortfall_before_return,
        topups_before_return=topups,
    )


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
