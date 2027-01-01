"""Monthly schedule of outstanding credit card repayments."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable, Sequence

from app.schemas import (
    PlannedInflow, RepaymentCalendarMonth, RepaymentCalendarResponse, ReserveFundingAction,
    ReserveFundingProjection, ReserveTermResponse, ReserveTopUp, ReserveWindowResponse,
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


def _withdrawal_amount(gap: Decimal, placement_amount: Decimal, partial_allowed: bool) -> Decimal:
    if gap and not partial_allowed:
        return placement_amount
    return min(gap, placement_amount)


def _build_funding_schedule(
    topups: list[ReserveTopUp], inflows: Iterable[PlannedInflow],
    as_of: date, funds_available_on: date, placement_amount: Decimal,
    partial_withdrawal_allowed: bool,
) -> list[ReserveFundingAction]:
    """Schedule disbursements against gaps left by the initial cash reserve."""
    zero = Decimal("0.00")
    due_by_date = defaultdict(lambda: zero)
    income_by_date = defaultdict(lambda: zero)
    for row in topups:
        due_by_date[max(as_of, row.deadline)] += row.amount
    for flow in inflows:
        income_by_date[max(as_of, flow.available_on)] += flow.amount

    deposit = placement_amount
    cash = zero
    actions = []
    for day in sorted(due_by_date.keys() | income_by_date.keys() | {funds_available_on}):
        cash += income_by_date[day]
        due = due_by_date[day]
        if day == funds_available_on:
            released = deposit
        else:
            released = _withdrawal_amount(max(zero, due - cash), deposit, partial_withdrawal_allowed)
        deposit -= released
        cash += released - due
        extra = max(zero, -cash)
        if released or extra:
            actions.append(ReserveFundingAction(
                action_date=day, amount_from_deposit=released,
                additional_cash_needed=extra, deposit_remaining=deposit,
            ))
        cash += extra
    return actions


def _project_topups(
    topups: list[ReserveTopUp], inflows: Iterable[PlannedInflow],
    as_of: date, funds_available_on: date, *,
    placement_amount: Decimal, partial_withdrawal_allowed: bool,
) -> ReserveFundingProjection:
    scheduled = sorted(inflows, key=lambda flow: flow.available_on)
    pending = iter(scheduled)
    upcoming = next(pending, None)
    zero = Decimal("0.00")
    cash = zero
    remaining = []
    for topup in topups:
        while upcoming is not None and upcoming.available_on <= topup.deadline:
            cash += upcoming.amount
            upcoming = next(pending, None)
        covered = min(cash, topup.amount)
        cash -= covered
        if covered < topup.amount:
            remaining.append(ReserveTopUp(deadline=topup.deadline, amount=topup.amount - covered))
    first_uncovered = remaining[0].deadline if remaining else None
    before_return = [row for row in remaining if row.deadline < funds_available_on]
    gap = zero
    if first_uncovered is not None:
        action_day = max(as_of, first_uncovered)
        # Today's inflows can settle overdue balances even though their original deadlines were missed.
        due = sum((row.amount for row in topups if row.deadline <= action_day), zero)
        available = sum((flow.amount for flow in scheduled if flow.available_on <= action_day), zero)
        gap = max(zero, due - available)
    amount_to_return = _withdrawal_amount(gap, placement_amount, partial_withdrawal_allowed)
    return ReserveFundingProjection(
        amount_to_return=amount_to_return,
        additional_cash_needed=max(zero, gap - amount_to_return),
        excess_withdrawal=max(zero, amount_to_return - gap),
        shortfall_before_return=sum((row.amount for row in before_return), zero),
        topups_before_return=before_return,
        funding_schedule=_build_funding_schedule(
            topups, scheduled, as_of, funds_available_on, placement_amount, partial_withdrawal_allowed,
        ),
        first_uncovered_deadline=first_uncovered,
        latest_unavailable_through=(
            first_uncovered - timedelta(days=1) if first_uncovered and first_uncovered > as_of else None
        ),
    )


def build_reserve_term(
    balances: Iterable[PeriodBalance], as_of: date, reserve: Decimal, placement_amount: Decimal,
    *, partial_withdrawal_allowed: bool = True,
    funds_available_on: date | None = None,
    planned_inflows: Sequence[PlannedInflow] = (),
) -> ReserveTermResponse:
    """Find the first deadline that retained cash cannot cover in full."""
    retained = reserve - placement_amount
    zero = Decimal("0.00")
    cumulative_due = zero
    first_uncovered = None
    debts = list(iter_unpaid_periods(balances))
    shortfall_before_return = None
    topups = None
    projection = None
    if funds_available_on is not None:
        cash_left = retained
        gaps_by_date: dict[date, Decimal] = {}
        for period, debt in debts:
            deadline = period.grace_deadline
            if not planned_inflows and deadline >= funds_available_on:
                break
            covered = min(debt, cash_left)
            cash_left -= covered
            if covered < debt:
                gaps_by_date[deadline] = gaps_by_date.get(deadline, zero) + (debt - covered)
        all_topups = [ReserveTopUp(deadline=day, amount=gap) for day, gap in gaps_by_date.items()]
        topups = [row for row in all_topups if row.deadline < funds_available_on]
        shortfall_before_return = sum((row.amount for row in topups), zero)
        if planned_inflows:
            projection = _project_topups(
                all_topups, planned_inflows, as_of, funds_available_on,
                placement_amount=placement_amount, partial_withdrawal_allowed=partial_withdrawal_allowed,
            )

    for period, outstanding in debts:
        if first_uncovered is not None and period.grace_deadline > max(first_uncovered, as_of):
            break
        cumulative_due += outstanding
        if first_uncovered is None and cumulative_due > retained:
            first_uncovered = period.grace_deadline

    if first_uncovered is not None:
        needed_now = first_uncovered <= as_of
        gap = cumulative_due - retained
        amount_to_return = _withdrawal_amount(gap, placement_amount, partial_withdrawal_allowed)
        return ReserveTermResponse(
            as_of=as_of, cash_retained=retained,
            status="needed_now" if needed_now else "return_by_date",
            first_uncovered_deadline=first_uncovered,
            latest_unavailable_through=None if needed_now else first_uncovered - timedelta(days=1),
            amount_to_return=amount_to_return,
            additional_cash_needed=max(zero, gap - amount_to_return),
            excess_withdrawal=max(zero, amount_to_return - gap),
            shortfall_before_return=shortfall_before_return,
            topups_before_return=topups, with_planned_inflows=projection,
        )
    return ReserveTermResponse(
        as_of=as_of, cash_retained=retained, status="no_known_deadline",
        first_uncovered_deadline=None, latest_unavailable_through=None,
        amount_to_return=zero, additional_cash_needed=zero, excess_withdrawal=zero,
        shortfall_before_return=shortfall_before_return,
        topups_before_return=topups, with_planned_inflows=projection,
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
