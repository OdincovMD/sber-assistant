from datetime import datetime, date
from decimal import Decimal
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field


class AccountType(str, Enum):
    """Тип банковского счёта/карты."""
    CREDIT = "credit"
    DEBIT = "debit"
    SAVINGS = "savings"


# ─── Request ───────────────────────────────────────────────────

class SmsWebhookRequest(BaseModel):
    """Входящий вебхук от iOS Shortcuts с текстом СМС."""
    sms_text: str = Field(..., min_length=1, max_length=2000, description="Текст СМС от Сбера")
    idempotency_key: Optional[str] = Field(
        None,
        min_length=1,
        max_length=256,
        description="Опциональный уникальный ID события от клиента",
    )


# ─── Ollama ────────────────────────────────────────────────────

class OllamaParseResult(BaseModel):
    """Результат парсинга СМС через Ollama LLM (v2 — мульти-аккаунт)."""
    card_tail: Optional[str] = Field(None, description="Последние 4 цифры карты/счёта")
    account_type: Optional[str] = Field(None, description="Тип счёта: credit / debit / savings")
    amount: Optional[Decimal] = Field(None, description="Сумма транзакции")
    merchant: Optional[str] = Field(None, description="Получатель / мерчант / источник")
    category: Optional[str] = Field(None, description="Категория операции (Продукты, Здоровье, Перевод между счетами, ...)")
    is_expense: Optional[bool] = Field(None, description="True = расход (списание), False = доход (пополнение)")
    balance_after: Optional[Decimal] = Field(None, description="Баланс после операции")

    # Обратная совместимость (legacy-поля, заполняются из card_tail + account_type)
    type: Optional[str] = Field(None, description="Тип: purchase / payment / transfer / deposit / withdrawal / fee / unknown")
    is_grace_safe: Optional[bool] = Field(None, description="Безопасна ли для грейс-периода")
    card: Optional[str] = Field(None, description="Маска карты/счёта из сообщения")


# ─── Response ──────────────────────────────────────────────────

class SmsWebhookResponse(BaseModel):
    """Ответ на вебхук. Обработка происходит асинхронно в Celery."""
    status: str = "queued"
    transaction_id: Optional[int] = None


class TransactionStatusResponse(BaseModel):
    """Состояние и безопасные результаты фоновой обработки СМС."""
    id: int
    status: Literal["queued", "completed", "rejected", "failed"]
    created_at: datetime
    queued_at: datetime
    queue_recovery_attempts: int
    processed_at: Optional[datetime] = None
    failure_notified_at: Optional[datetime] = None
    failure_code: Optional[str] = None
    failure_retryable: Optional[bool] = None
    automatic_retry_attempts: int
    next_retry_at: Optional[datetime] = None
    account_type: Optional[str] = None
    amount: Optional[float] = None
    transaction_type: Optional[str] = None
    merchant: Optional[str] = None
    category: Optional[str] = None
    is_expense: Optional[bool] = None
    is_grace_safe: Optional[bool] = None
    billing_period_id: Optional[int] = None
    grace_deadline: Optional[date] = None
    error: Optional[str] = None


class TransactionHistoryResponse(BaseModel):
    """Страница истории транзакций с метаданными пагинации."""
    items: list[TransactionStatusResponse]
    total: int
    limit: int
    offset: int


class TransactionProcessingEventResponse(BaseModel):
    """One immutable event in a transaction processing timeline."""
    id: int
    transaction_id: int
    event_type: str
    source: str
    from_status: Optional[str] = None
    to_status: Optional[str] = None
    failure_code: Optional[str] = None
    detail: Optional[str] = None
    context: dict
    occurred_at: datetime


class TransactionProcessingEventHistoryResponse(BaseModel):
    """Paginated transaction processing timeline."""
    items: list[TransactionProcessingEventResponse]
    total: int
    limit: int
    offset: int


class TransactionProcessingSummaryResponse(BaseModel):
    """Оперативная сводка состояния фоновой обработки транзакций."""
    health: Literal["ok", "degraded", "critical"]
    generated_at: datetime
    stale_after_minutes: int
    total: int
    queued: int
    completed: int
    rejected: int
    failed: int
    retryable_failed: int
    non_retryable_failed: int
    scheduled_retries: int
    stale_queued: int
    unnotified_failures: int
    oldest_queued_at: Optional[datetime] = None


class TransactionProcessingMetricsResponse(BaseModel):
    """Operational processing metrics for a bounded time window."""
    generated_at: datetime
    window_started_at: datetime
    window_hours: int
    received_transactions: int
    duplicate_deliveries: int
    processed_transactions: int
    completed_transactions: int
    rejected_transactions: int
    terminal_failed_transactions: int
    pending_retry_transactions: int
    failure_events: int
    queue_publish_failures: int
    retry_events: int
    automatic_retry_events: int
    manual_retry_events: int
    bulk_retry_events: int
    watchdog_retry_events: int
    recovered_transactions: int
    automatic_retry_transactions: int
    automatic_retry_successes: int
    completion_rate_percent: float
    automatic_retry_success_rate_percent: float
    average_processing_seconds: Optional[float] = None
    p95_processing_seconds: Optional[float] = None


class ProcessingSLOThresholdsResponse(BaseModel):
    """Thresholds used for one processing SLO evaluation."""
    window_hours: int
    minimum_finalized_transactions: int
    minimum_completion_rate_percent: float
    maximum_terminal_failures: int
    maximum_queue_publish_failures: int
    maximum_failure_events: int
    maximum_p95_processing_seconds: float
    alert_cooldown_minutes: int


class ProcessingSLOViolationResponse(BaseModel):
    """One breached processing SLO threshold."""
    metric: str
    severity: Literal["degraded", "critical"]
    observed: float
    threshold: float
    comparison: Literal["maximum", "minimum"]


class TransactionProcessingSLOResponse(BaseModel):
    """Evaluated processing SLO with the underlying metrics."""
    status: Literal["healthy", "degraded", "critical"]
    generated_at: datetime
    window_started_at: datetime
    window_hours: int
    sample_size: int
    sample_qualified: bool
    thresholds: ProcessingSLOThresholdsResponse
    violations: list[ProcessingSLOViolationResponse]
    metrics: TransactionProcessingMetricsResponse


class ProcessingSLOIncidentResponse(BaseModel):
    """One persistent processing SLO incident lifecycle."""
    id: int
    state: Literal["open", "resolved"]
    severity: Literal["degraded", "critical"]
    last_status: Literal["degraded", "critical"]
    signature: str
    window_hours: int
    sample_size: int
    sample_qualified: bool
    violations: list[ProcessingSLOViolationResponse]
    metrics: dict
    thresholds: ProcessingSLOThresholdsResponse
    started_at: datetime
    last_observed_at: datetime
    resolved_at: Optional[datetime] = None
    duration_seconds: float
    last_notified_at: Optional[datetime] = None
    recovery_notified_at: Optional[datetime] = None
    notification_count: int


class ProcessingSLOIncidentHistoryResponse(BaseModel):
    """Paginated SLO incident history."""
    items: list[ProcessingSLOIncidentResponse]
    total: int
    limit: int
    offset: int
    generated_at: datetime


class ProcessingSLOViolationFrequencyResponse(BaseModel):
    """Number of distinct incidents affected by one threshold breach."""
    metric: str
    incident_count: int


class ProcessingSLOFreshnessResponse(BaseModel):
    """Freshness of the latest periodic SLO evaluation."""
    status: Literal["fresh", "stale", "no_checks"]
    generated_at: datetime
    stale_after_seconds: int
    last_checked_at: datetime | None = None
    last_slo_status: Literal["healthy", "degraded", "critical"] | None = None
    age_seconds: float | None = None


class ProcessingSLOCoverageResponse(BaseModel):
    """Coverage and freshness of periodic SLO evaluations."""
    check_interval_minutes: int
    last_checked_at: Optional[datetime] = None
    last_status: Optional[Literal["healthy", "degraded", "critical"]] = None
    last_check_stale: Optional[bool] = None
    observed_seconds: float
    unknown_seconds: float
    coverage_percent: float
    healthy_percent_of_observed: Optional[float] = None


class ProcessingSLOGapResponse(BaseModel):
    """Unobserved period inside the requested window."""
    started_at: datetime
    ended_at: Optional[datetime] = None
    previous_checked_at: Optional[datetime] = None
    reason: Literal["no_check_history", "stale_check"]
    duration_seconds: float


class ProcessingSLOGapHistoryResponse(BaseModel):
    """Paginated uncovered periods, newest first."""
    window_days: int
    window_started_at: datetime
    generated_at: datetime
    limit: int
    offset: int
    total: int
    items: list[ProcessingSLOGapResponse]


class ProcessingSLOIncidentAnalyticsResponse(BaseModel):
    """Reliability statistics derived from the recorded incident history."""
    window_days: int
    window_started_at: datetime
    generated_at: datetime
    incident_count: int
    started_count: int
    resolved_count: int
    open_count: int
    mttr_seconds: Optional[float] = None
    violation_seconds: float
    incident_free_percent: float
    top_violations: list[ProcessingSLOViolationFrequencyResponse]
    coverage: ProcessingSLOCoverageResponse


class ProcessingSLOIncidentEventResponse(BaseModel):
    """One immutable event in an SLO incident timeline."""
    id: int
    incident_id: int
    event_type: Literal[
        "opened",
        "updated",
        "notification_sent",
        "resolved",
        "recovery_notified",
    ]
    status: Optional[Literal["healthy", "degraded", "critical"]] = None
    signature: Optional[str] = None
    context: dict
    occurred_at: datetime


class ProcessingSLOIncidentEventHistoryResponse(BaseModel):
    """Paginated append-only timeline for one SLO incident."""
    items: list[ProcessingSLOIncidentEventResponse]
    total: int
    limit: int
    offset: int


class TransactionRetryResponse(BaseModel):
    """Результат повторной постановки транзакции в очередь."""
    status: Literal["queued"] = "queued"
    transaction_id: int


class BulkTransactionRetryResponse(BaseModel):
    """Результат пакетной повторной постановки failed-транзакций."""
    status: Literal["queued", "partial", "empty"]
    selected_count: int
    queued_count: int
    failed_count: int
    queued_ids: list[int]
    failed_ids: list[int]


class HealthResponse(BaseModel):
    """Ответ health check."""
    status: str
    detail: Optional[str] = None


class DependencyHealthResponse(BaseModel):
    """Состояние одной обязательной зависимости приложения."""
    status: Literal["ok", "error"]
    detail: str


class ReadinessResponse(BaseModel):
    """Готовность полного конвейера принимать и обрабатывать сообщения."""
    status: Literal["ready", "not_ready"]
    checked_at: datetime
    timeout_seconds: float
    checks: dict[str, DependencyHealthResponse]


# ─── Finance ──────────────────────────────────────────────────

class RepaymentPreviewRequest(BaseModel):
    """Сумма предполагаемого пополнения кредитной карты в рублях."""
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class RepaymentPeriodPreview(BaseModel):
    period_id: int
    month: str
    grace_deadline: date
    outstanding_before: Decimal
    allocated: Decimal
    outstanding_after: Decimal


class RepaymentPreviewResponse(BaseModel):
    """Распределение предполагаемого платежа без записи в базу."""
    amount: Decimal
    total_before: Decimal
    allocated: Decimal
    unallocated: Decimal
    total_after: Decimal
    next_deadline: date | None
    periods: list[RepaymentPeriodPreview]


class RepaymentCalendarMonth(BaseModel):
    month: str
    amount_due: Decimal
    cumulative_due: Decimal


class RepaymentCalendarResponse(BaseModel):
    as_of: date
    total_outstanding: Decimal
    overdue_amount: Decimal
    next_deadline: date | None
    months: list[RepaymentCalendarMonth]


class ReserveWindowRequest(BaseModel):
    reserve: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    unavailable_through: date


class ReserveWindowResponse(BaseModel):
    as_of: date
    unavailable_through: date
    reserve: Decimal
    due_through: Decimal
    available_to_place: Decimal
    shortfall: Decimal
    due_later: Decimal


class PlannedInflow(BaseModel):
    available_on: date
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class ReserveTermRequest(BaseModel):
    reserve: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    placement_amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    partial_withdrawal_allowed: bool = Field(default=True, strict=True)
    funds_available_on: date | None = None
    planned_inflows: list[PlannedInflow] = Field(default_factory=list, max_length=365)


class ReserveTopUp(BaseModel):
    deadline: date
    amount: Decimal


class ReserveFundingAction(BaseModel):
    action_date: date
    amount_from_deposit: Decimal
    additional_cash_needed: Decimal
    deposit_remaining: Decimal


class ReserveFundingProjection(BaseModel):
    amount_to_return: Decimal
    additional_cash_needed: Decimal
    excess_withdrawal: Decimal
    shortfall_before_return: Decimal
    topups_before_return: list[ReserveTopUp]
    funding_schedule: list[ReserveFundingAction]
    first_uncovered_deadline: date | None
    latest_unavailable_through: date | None


class ReserveTermResponse(BaseModel):
    as_of: date
    cash_retained: Decimal
    status: Literal["needed_now", "return_by_date", "no_known_deadline"]
    first_uncovered_deadline: date | None
    latest_unavailable_through: date | None
    amount_to_return: Decimal
    additional_cash_needed: Decimal
    excess_withdrawal: Decimal
    shortfall_before_return: Decimal | None = None
    topups_before_return: list[ReserveTopUp] | None = None
    with_planned_inflows: ReserveFundingProjection | None = None


class BonusStatusResponse(BaseModel):
    """Статус бонусного порога трат."""
    month: str
    total_spent: float
    target: float
    remaining: float
    is_target_reached: bool
    progress_percent: float


class SpendingStatsResponse(BaseModel):
    """Статистика реальных трат (без переводов себе)."""
    daily: float
    weekly: float
    monthly: float


class NetWorthResponse(BaseModel):
    """Чистый капитал."""
    savings_balance: float
    investment_value: float
    credit_debt: float
    total: float


class FinancialSummaryResponse(BaseModel):
    """Полная финансовая сводка."""
    available_limit: float
    credit_limit: float
    credit_usage_percent: float
    total_unpaid: float
    unallocated_credit: float
    bonus_status: BonusStatusResponse
    open_periods: list[dict]
    spending_stats: SpendingStatsResponse
    latest_savings_balance: float
    debit_monthly_limit: float
    net_worth: NetWorthResponse
