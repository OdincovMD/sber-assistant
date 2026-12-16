"""Pure calculation of billing-period debt and lifecycle state."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Iterable, Iterator, Optional, Union


Numeric = Union[Decimal, int, float, str]


@dataclass(frozen=True)
class BillingPeriodState:
    total_spent: Decimal
    total_paid: Decimal
    outstanding: Decimal
    is_closed: bool


@dataclass(frozen=True)
class PeriodBalance:
    period_id: int
    month: date
    grace_deadline: date
    total_spent: Decimal | None
    total_paid: Decimal


def calculate_billing_period_state(
    total_spent: Optional[Numeric],
    total_paid: Optional[Numeric],
) -> BillingPeriodState:
    """Return normalized debt and whether a period has been fully repaid."""
    spent = max(Decimal("0"), Decimal(str(total_spent or 0)))
    paid = max(Decimal("0"), Decimal(str(total_paid or 0)))
    outstanding = max(Decimal("0"), spent - paid)

    return BillingPeriodState(
        total_spent=spent,
        total_paid=paid,
        outstanding=outstanding,
        is_closed=outstanding == 0,
    )


def iter_unpaid_periods(
    balances: Iterable[PeriodBalance],
) -> Iterator[tuple[PeriodBalance, Decimal]]:
    """Yield actual debts in repayment order, regardless of stored closure flags."""
    for period in sorted(balances, key=lambda p: (p.grace_deadline, p.period_id)):
        state = calculate_billing_period_state(period.total_spent, period.total_paid)
        if not state.is_closed:
            yield period, state.outstanding
