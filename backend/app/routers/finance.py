"""
Роутер для финансовых данных и статистики.

Эндпоинты:
- GET /api/finance/summary — полная финансовая сводка
- GET /api/finance/limit — доступный кредитный лимит
- GET /api/finance/bonus — статус бонусного порога
- GET /api/finance/periods — список открытых периодов
- POST /api/finance/repayment-preview — расчёт распределения платежа
- GET /api/finance/repayment-calendar — календарь погашений
"""

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import AsyncORM
from app.config import get_settings
from app.services.credit_logic import CreditCardService
from app.services.repayment_calendar import build_repayment_calendar, build_reserve_term, build_reserve_window
from app.services.repayment_preview import build_repayment_preview
from app.services.transaction_datetime import MOSCOW_TIMEZONE
from app.schemas import (
    FinancialSummaryResponse,
    RepaymentCalendarResponse,
    RepaymentPreviewRequest,
    RepaymentPreviewResponse,
    ReserveTermRequest,
    ReserveTermResponse,
    ReserveWindowRequest,
    ReserveWindowResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/finance", tags=["finance"])

settings = get_settings()


@router.get("/summary", response_model=FinancialSummaryResponse)
async def get_summary(db: AsyncSession = Depends(AsyncORM.get_db)):
    """Полная финансовая сводка."""
    return await CreditCardService.get_financial_summary(db)


@router.get("/limit")
async def get_limit(db: AsyncSession = Depends(AsyncORM.get_db)):
    """Доступный кредитный лимит и статус."""
    available = await CreditCardService.get_available_limit(db)
    total_unpaid = await AsyncORM.get_total_unpaid_expenses(db)
    unallocated_credit = await AsyncORM.get_total_unallocated_credit(db)
    return {
        "available_limit": float(available),
        "credit_limit": float(settings.credit_limit),
        "total_unpaid": float(total_unpaid),
        "unallocated_credit": float(unallocated_credit),
        "usage_percent": round(float(total_unpaid) / settings.credit_limit * 100, 1) if settings.credit_limit > 0 else 0,
    }


@router.get("/bonus")
async def get_bonus(db: AsyncSession = Depends(AsyncORM.get_db)):
    """Статус бонусного порога."""
    return await CreditCardService.get_bonus_target_status(db)


@router.get("/alerts")
async def get_grace_alerts(db: AsyncSession = Depends(AsyncORM.get_db)):
    """Предупреждения о ближайших и просроченных платежах по кредитке."""
    return await CreditCardService.get_grace_deadline_alerts(db)


@router.post("/repayment-preview", response_model=RepaymentPreviewResponse)
async def preview_repayment(
    request: RepaymentPreviewRequest, db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Показать распределение платежа по срокам без изменения долга и аванса."""
    balances = await AsyncORM.get_billing_period_balances(db)
    return build_repayment_preview(request.amount, balances)


@router.get("/repayment-calendar", response_model=RepaymentCalendarResponse)
async def get_repayment_calendar(db: AsyncSession = Depends(AsyncORM.get_db)):
    """Вернуть суммы к погашению по месяцам и просроченный остаток."""
    as_of = datetime.now(MOSCOW_TIMEZONE).date()
    balances = await AsyncORM.get_billing_period_balances(db)
    return build_repayment_calendar(balances, as_of)


@router.post("/reserve-window", response_model=ReserveWindowResponse)
async def preview_reserve_window(
    request: ReserveWindowRequest, db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Рассчитать сумму для временного размещения из резерва на погашение."""
    today = datetime.now(MOSCOW_TIMEZONE).date()
    if request.unavailable_through < today:
        raise HTTPException(422, "Последний день размещения должен быть сегодня или позже")
    balances = await AsyncORM.get_billing_period_balances(db)
    return build_reserve_window(balances, today, request.unavailable_through, request.reserve)


@router.post("/reserve-term", response_model=ReserveTermResponse)
async def preview_reserve_term(
    request: ReserveTermRequest, db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Определить последний день размещения заданной суммы по учтённым грейс-дедлайнам."""
    if request.placement_amount > request.reserve:
        raise HTTPException(422, "Сумма размещения превышает резерв")
    today = datetime.now(MOSCOW_TIMEZONE).date()
    if request.funds_available_on is not None and request.funds_available_on < today:
        raise HTTPException(422, "Дата зачисления должна быть сегодня или позже")
    if request.planned_inflows and request.funds_available_on is None:
        raise HTTPException(422, "Для графика поступлений укажите дату возврата размещённых средств")
    if any(flow.available_on < today for flow in request.planned_inflows):
        raise HTTPException(422, "Дата планируемого поступления должна быть сегодня или позже")
    balances = await AsyncORM.get_billing_period_balances(db)
    return build_reserve_term(
        balances, today, request.reserve, request.placement_amount,
        partial_withdrawal_allowed=request.partial_withdrawal_allowed,
        funds_available_on=request.funds_available_on, planned_inflows=request.planned_inflows,
    )


@router.get("/periods")
async def get_periods(db: AsyncSession = Depends(AsyncORM.get_db)):
    """Все открытые (незакрытые) биллинг-периоды."""
    periods = await AsyncORM.get_open_billing_periods(db)
    from datetime import date as date_type

    result = []
    for period in periods:
        total_spent = period.total_spent or 0
        total_paid = await AsyncORM.get_period_total_payments(db, period.id)
        outstanding = await AsyncORM.get_period_outstanding(db, period.id)
        result.append(
            {
                "id": period.id,
                "month": period.month.strftime("%Y-%m"),
                "total_spent": float(total_spent),
                "total_paid": float(total_paid),
                "outstanding": float(outstanding),
                "grace_deadline": period.grace_deadline.isoformat(),
                "days_left": (period.grace_deadline - date_type.today()).days,
                "is_closed": period.is_closed,
            }
        )
    return result


@router.get("/budgets")
async def get_budgets(db: AsyncSession = Depends(AsyncORM.get_db)):
    """Получить все установленные бюджеты по категориям."""
    from sqlalchemy import select
    from app.db.models import BudgetLimit

    result = await db.execute(
        select(BudgetLimit).where(BudgetLimit.is_active == True)
    )
    budgets = result.scalars().all()

    return [
        {
            "id": b.id,
            "category": b.category,
            "monthly_limit": float(b.monthly_limit),
        }
        for b in budgets
    ] if budgets else []


@router.post("/budgets/{category}")
async def set_budget(category: str, limit: float, db: AsyncSession = Depends(AsyncORM.get_db)):
    """Установить месячный бюджет для категории расходов."""
    from decimal import Decimal
    budget = await AsyncORM.set_budget_limit(db, category, Decimal(str(limit)))
    await db.commit()
    return {
        "success": True,
        "category": budget.category,
        "monthly_limit": float(budget.monthly_limit),
    }


@router.get("/spending/by-category")
async def get_spending_by_category(db: AsyncSession = Depends(AsyncORM.get_db)):
    """Распределение расходов по категориям за текущий месяц."""
    from datetime import date as date_type
    from sqlalchemy import select, func
    from app.db.models import Transaction

    current_month = date_type.today().replace(day=1)

    result = await db.execute(
        select(
            Transaction.category,
            func.sum(func.abs(Transaction.amount)).label("total")
        )
        .where(Transaction.is_expense == True)
        .where(Transaction.is_parsed == True)
        .where(Transaction.account_type == "debit")
        .where(func.date_trunc('month', Transaction.created_at) == current_month)
        .group_by(Transaction.category)
        .order_by(func.sum(func.abs(Transaction.amount)).desc())
    )

    rows = result.all()
    return [
        {
            "category": row[0] or "Неизвестно",
            "spent": float(row[1]) if row[1] else 0,
        }
        for row in rows
    ]
