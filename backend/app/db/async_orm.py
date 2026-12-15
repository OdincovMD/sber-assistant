"""
AsyncORM — единый класс для всех взаимодействий с базой данных.

Включает:
- Инициализацию движка и сессий
- CRUD операции для Transaction и BillingPeriod

Схема базы данных управляется Alembic до запуска приложения.
"""

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, Sequence

from sqlalchemy import and_, exists, or_, select, func
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    async_sessionmaker,
    AsyncSession,
    AsyncEngine,
)

from app.config import get_settings
from app.db.models import (
    Transaction, WebhookEvent, TransactionProcessingEvent, TransactionType,
    AccountType, BillingPeriod, BudgetLimit,
    CreditPayment, UnallocatedCredit, InvestmentLot, InvestmentPrice, FundType,
    ProcessingSLOCheck,
    ProcessingSLOIncident,
    ProcessingSLOIncidentEvent,
)
from app.services.billing_period_state import (
    BillingPeriodState,
    calculate_billing_period_state,
)
from app.services.failure_classification import (
    FAILURE_QUEUE_RECOVERY_EXHAUSTED,
    mark_transaction_failed,
)
from app.services.transaction_retry import prepare_transaction_for_retry
from app.services.processing_events import record_processing_event
from app.services.processing_metrics import optional_round, percentage
from app.services.processing_slo import summarize_processing_slo_incidents
from app.services.repayment_preview import PeriodBalance

logger = logging.getLogger(__name__)


class AsyncORM:
    """Асинхронный ORM-менеджер — все взаимодействия с БД через этот класс."""

    _engine: Optional[AsyncEngine] = None
    _session_factory: Optional[async_sessionmaker] = None

    # ─── Инициализация / Завершение ─────────────────────────────

    @classmethod
    async def init(cls) -> None:
        """Инициализация движка, сессий и создание таблиц."""
        settings = get_settings()

        cls._engine = create_async_engine(
            settings.database_url,
            echo=settings.app_debug,
            pool_size=5,
            max_overflow=10,
        )

        cls._session_factory = async_sessionmaker(
            cls._engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

        logger.info("Database connection pool initialized")

    @classmethod
    async def close(cls) -> None:
        """Закрытие пула соединений."""
        if cls._engine:
            await cls._engine.dispose()
            logger.info("Database connection pool closed")

    @classmethod
    def get_session(cls) -> async_sessionmaker:
        """Получить фабрику сессий."""
        if cls._session_factory is None:
            raise RuntimeError("AsyncORM not initialized. Call AsyncORM.init() first.")
        return cls._session_factory

    @classmethod
    async def get_db(cls) -> AsyncSession:
        """FastAPI dependency — async DB session с авто-коммитом/роллбэком."""
        async with cls.get_session()() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    # ─── Health Check ───────────────────────────────────────────

    @classmethod
    async def health_check(cls) -> bool:
        """Проверка подключения к БД."""
        try:
            async with cls.get_session()() as session:
                result = await session.execute(select(1))
                result.scalar()
                return True
        except Exception as e:
            logger.error(f"DB health check failed: {e}")
            return False

    # ─── Transaction CRUD ───────────────────────────────────────

    @classmethod
    async def create_transaction(
        cls,
        session: AsyncSession,
        sms_text: str,
        billing_period_id: Optional[int] = None,
    ) -> Transaction:
        """Создать транзакцию с сырым текстом СМС."""
        transaction = Transaction(
            sms_text=sms_text,
            billing_period_id=billing_period_id,
        )
        session.add(transaction)
        await session.flush()
        return transaction

    @classmethod
    async def update_transaction_parsed(
        cls,
        session: AsyncSession,
        transaction: Transaction,
        *,
        card_tail: Optional[str] = None,
        account_type: Optional[str] = None,
        amount: Optional[Decimal] = None,
        transaction_type: TransactionType = TransactionType.UNKNOWN,
        merchant: Optional[str] = None,
        category: Optional[str] = None,
        is_grace_safe: Optional[bool] = None,
        is_expense: Optional[bool] = None,
        balance_after: Optional[Decimal] = None,
        card: Optional[str] = None,
        grace_deadline: Optional[date] = None,
        billing_period_id: Optional[int] = None,
        raw_llm_response: Optional[str] = None,
        is_parsed: bool = False,
    ) -> Transaction:
        """Обновить транзакцию результатами парсинга LLM (v2 — с маршрутизацией по счетам)."""
        transaction.card_tail = card_tail
        transaction.account_type = (
            AccountType(account_type) if account_type is not None else None
        )
        transaction.amount = amount
        transaction.transaction_type = transaction_type
        transaction.merchant = merchant
        transaction.category = category
        transaction.is_grace_safe = is_grace_safe
        transaction.is_expense = is_expense
        transaction.balance_after = balance_after
        transaction.card = card
        transaction.raw_llm_response = raw_llm_response
        transaction.is_parsed = is_parsed
        if grace_deadline is not None:
            transaction.grace_deadline = grace_deadline
        if billing_period_id is not None:
            transaction.billing_period_id = billing_period_id
        await session.flush()
        return transaction

    @classmethod
    async def get_transaction_by_id(
        cls, session: AsyncSession, transaction_id: int
    ) -> Optional[Transaction]:
        """Найти транзакцию по ID."""
        result = await session.execute(
            select(Transaction).where(Transaction.id == transaction_id)
        )
        return result.scalar_one_or_none()

    @classmethod
    async def get_transaction_by_id_for_update(
        cls, session: AsyncSession, transaction_id: int
    ) -> Optional[Transaction]:
        """Найти и заблокировать транзакцию до завершения обработки."""
        result = await session.execute(
            select(Transaction)
            .where(Transaction.id == transaction_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    @classmethod
    async def claim_failed_transactions_for_retry(
        cls,
        session: AsyncSession,
        *,
        limit: int,
        retryable_only: bool,
    ) -> list[Transaction]:
        """Заблокировать ограниченную пачку failed-транзакций для retry."""
        filters = [
            Transaction.processing_status == "failed",
            Transaction.is_parsed.is_not(True),
            Transaction.next_retry_at.is_(None),
        ]
        if retryable_only:
            filters.append(Transaction.failure_retryable.is_(True))

        result = await session.execute(
            select(Transaction)
            .where(*filters)
            .order_by(Transaction.processed_at, Transaction.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(result.scalars().all())

    @classmethod
    async def claim_due_automatic_retries(
        cls,
        session: AsyncSession,
        *,
        due_at: datetime,
        limit: int,
    ) -> list[int]:
        """Move due retryable failures back to queued under row locks."""
        result = await session.execute(
            select(Transaction)
            .where(
                Transaction.processing_status == "failed",
                Transaction.failure_retryable.is_(True),
                Transaction.is_parsed.is_not(True),
                Transaction.next_retry_at.is_not(None),
                Transaction.next_retry_at <= due_at,
            )
            .order_by(Transaction.next_retry_at, Transaction.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        transactions = list(result.scalars().all())
        for transaction in transactions:
            previous_status = transaction.processing_status
            prepare_transaction_for_retry(
                transaction,
                queued_at=due_at,
                reset_automatic_attempts=False,
            )
            transaction.automatic_retry_attempts += 1
            record_processing_event(
                session,
                transaction_id=transaction.id,
                event_type="retry_queued",
                source="automatic_retry",
                from_status=previous_status,
                to_status="queued",
                context={
                    "automatic_retry_attempt": (
                        transaction.automatic_retry_attempts
                    ),
                },
                occurred_at=due_at,
            )

        await session.flush()
        return [transaction.id for transaction in transactions]

    @classmethod
    async def get_transactions_by_ids_for_update(
        cls,
        session: AsyncSession,
        transaction_ids: list[int],
    ) -> list[Transaction]:
        """Повторно заблокировать строки и обновить их состояние из БД."""
        if not transaction_ids:
            return []
        result = await session.execute(
            select(Transaction)
            .where(Transaction.id.in_(transaction_ids))
            .order_by(Transaction.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    @classmethod
    async def claim_stale_queued_transactions(
        cls,
        session: AsyncSession,
        *,
        stale_before: datetime,
        max_recovery_attempts: int,
        limit: int,
    ) -> tuple[list[int], list[int]]:
        """Забрать зависшие queued-транзакции для повтора или завершения.

        ``SKIP LOCKED`` не позволяет watchdog-задаче повторно поставить в
        очередь транзакцию, которую в этот момент действительно обрабатывает
        worker: worker держит строковую блокировку до коммита.
        """
        result = await session.execute(
            select(Transaction)
            .where(
                Transaction.processing_status == "queued",
                Transaction.is_parsed.is_not(True),
                Transaction.queued_at <= stale_before,
            )
            .order_by(Transaction.queued_at, Transaction.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        transactions = list(result.scalars().all())
        requeue_ids: list[int] = []
        failed_ids: list[int] = []
        now = datetime.now(timezone.utc)

        for transaction in transactions:
            if transaction.queue_recovery_attempts >= max_recovery_attempts:
                mark_transaction_failed(
                    transaction,
                    code=FAILURE_QUEUE_RECOVERY_EXHAUSTED,
                    retryable=True,
                    error=(
                        "Background task was lost after "
                        f"{max_recovery_attempts} automatic recovery attempts"
                    ),
                    failed_at=now,
                )
                record_processing_event(
                    session,
                    transaction_id=transaction.id,
                    event_type="failed",
                    source="watchdog",
                    from_status="queued",
                    to_status="failed",
                    failure_code=transaction.failure_code,
                    detail=transaction.processing_error,
                    context={
                        "queue_recovery_attempts": (
                            transaction.queue_recovery_attempts
                        ),
                    },
                    occurred_at=now,
                )
                failed_ids.append(transaction.id)
                continue

            transaction.queue_recovery_attempts += 1
            transaction.queued_at = now
            record_processing_event(
                session,
                transaction_id=transaction.id,
                event_type="retry_queued",
                source="watchdog",
                from_status="queued",
                to_status="queued",
                context={
                    "queue_recovery_attempt": (
                        transaction.queue_recovery_attempts
                    ),
                },
                occurred_at=now,
            )
            requeue_ids.append(transaction.id)

        await session.flush()
        return requeue_ids, failed_ids

    @classmethod
    async def get_unnotified_failed_transaction_ids(
        cls,
        session: AsyncSession,
        *,
        limit: int,
    ) -> list[int]:
        """Вернуть failed-транзакции, о которых ещё не уведомили."""
        result = await session.execute(
            select(Transaction.id)
            .where(
                Transaction.processing_status == "failed",
                Transaction.failure_notified_at.is_(None),
                Transaction.next_retry_at.is_(None),
            )
            .order_by(Transaction.processed_at, Transaction.id)
            .limit(limit)
        )
        return list(result.scalars().all())

    @classmethod
    async def claim_failed_transaction_for_notification(
        cls,
        session: AsyncSession,
        transaction_id: int,
    ) -> Optional[Transaction]:
        """Заблокировать ещё не оповещённую failed-транзакцию."""
        result = await session.execute(
            select(Transaction)
            .where(
                Transaction.id == transaction_id,
                Transaction.processing_status == "failed",
                Transaction.failure_notified_at.is_(None),
                Transaction.next_retry_at.is_(None),
            )
            .with_for_update(skip_locked=True)
        )
        return result.scalar_one_or_none()

    @classmethod
    async def get_transaction_processing_summary(
        cls,
        session: AsyncSession,
        *,
        stale_before: datetime,
    ) -> dict:
        """Вернуть агрегированное состояние фоновой обработки одним запросом."""
        status = Transaction.processing_status
        queued = status == "queued"
        failed = status == "failed"
        scheduled_retry = and_(failed, Transaction.next_retry_at.is_not(None))
        result = await session.execute(
            select(
                func.count(Transaction.id).label("total"),
                func.count(Transaction.id).filter(queued).label("queued"),
                func.count(Transaction.id)
                .filter(status == "completed")
                .label("completed"),
                func.count(Transaction.id)
                .filter(status == "rejected")
                .label("rejected"),
                func.count(Transaction.id).filter(failed).label("failed"),
                func.count(Transaction.id)
                .filter(and_(failed, Transaction.failure_retryable.is_(True)))
                .label("retryable_failed"),
                func.count(Transaction.id)
                .filter(and_(failed, Transaction.failure_retryable.is_not(True)))
                .label("non_retryable_failed"),
                func.count(Transaction.id)
                .filter(scheduled_retry)
                .label("scheduled_retries"),
                func.count(Transaction.id)
                .filter(and_(queued, Transaction.queued_at <= stale_before))
                .label("stale_queued"),
                func.count(Transaction.id)
                .filter(
                    and_(
                        failed,
                        Transaction.failure_notified_at.is_(None),
                        Transaction.next_retry_at.is_(None),
                    )
                )
                .label("unnotified_failures"),
                func.min(Transaction.queued_at)
                .filter(queued)
                .label("oldest_queued_at"),
            )
        )
        row = result.one()
        return {
            "total": row.total,
            "queued": row.queued,
            "completed": row.completed,
            "rejected": row.rejected,
            "failed": row.failed,
            "retryable_failed": row.retryable_failed,
            "non_retryable_failed": row.non_retryable_failed,
            "scheduled_retries": row.scheduled_retries,
            "stale_queued": row.stale_queued,
            "unnotified_failures": row.unnotified_failures,
            "oldest_queued_at": row.oldest_queued_at,
        }

    @classmethod
    async def get_transaction_history(
        cls,
        session: AsyncSession,
        *,
        limit: int,
        offset: int,
        processing_status: Optional[str] = None,
        account_type: Optional[str] = None,
        transaction_type: Optional[str] = None,
        is_expense: Optional[bool] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
    ) -> tuple[list[Transaction], int]:
        """Вернуть страницу истории операций и общее число совпадений."""
        filters = []
        if processing_status is not None:
            filters.append(Transaction.processing_status == processing_status)
        if account_type is not None:
            filters.append(Transaction.account_type == AccountType(account_type))
        if transaction_type is not None:
            filters.append(
                Transaction.transaction_type == TransactionType(transaction_type)
            )
        if is_expense is not None:
            filters.append(Transaction.is_expense == is_expense)

        # Финансовый день пользователя считается в московском часовом поясе.
        transaction_day = func.date(
            func.timezone("Europe/Moscow", Transaction.created_at)
        )
        if date_from is not None:
            filters.append(transaction_day >= date_from)
        if date_to is not None:
            filters.append(transaction_day <= date_to)

        total_result = await session.execute(
            select(func.count(Transaction.id)).where(*filters)
        )
        total = total_result.scalar_one()

        result = await session.execute(
            select(Transaction)
            .where(*filters)
            .order_by(Transaction.created_at.desc(), Transaction.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all()), total

    @classmethod
    async def get_transaction_processing_events(
        cls,
        session: AsyncSession,
        *,
        transaction_id: int,
        limit: int,
        offset: int,
    ) -> tuple[list[TransactionProcessingEvent], int]:
        """Return an immutable processing timeline in chronological order."""
        total_result = await session.execute(
            select(func.count(TransactionProcessingEvent.id)).where(
                TransactionProcessingEvent.transaction_id == transaction_id
            )
        )
        total = total_result.scalar_one()
        result = await session.execute(
            select(TransactionProcessingEvent)
            .where(
                TransactionProcessingEvent.transaction_id == transaction_id
            )
            .order_by(
                TransactionProcessingEvent.occurred_at,
                TransactionProcessingEvent.id,
            )
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all()), total

    @classmethod
    async def get_transaction_processing_metrics(
        cls,
        session: AsyncSession,
        *,
        window_started_at: datetime,
        generated_at: datetime,
    ) -> dict:
        """Aggregate outcomes, retries, recoveries, and latency for a window."""
        processed_in_window = and_(
            Transaction.processed_at >= window_started_at,
            Transaction.processed_at <= generated_at,
        )
        status = Transaction.processing_status
        outcome_result = await session.execute(
            select(
                func.count(Transaction.id)
                .filter(
                    and_(
                        processed_in_window,
                        status.in_(["completed", "rejected", "failed"]),
                    )
                )
                .label("processed"),
                func.count(Transaction.id)
                .filter(and_(processed_in_window, status == "completed"))
                .label("completed"),
                func.count(Transaction.id)
                .filter(and_(processed_in_window, status == "rejected"))
                .label("rejected"),
                func.count(Transaction.id)
                .filter(
                    and_(
                        processed_in_window,
                        status == "failed",
                        Transaction.next_retry_at.is_(None),
                    )
                )
                .label("terminal_failed"),
                func.count(Transaction.id)
                .filter(
                    and_(
                        processed_in_window,
                        status == "failed",
                        Transaction.next_retry_at.is_not(None),
                    )
                )
                .label("pending_retry"),
            )
        )
        outcomes = outcome_result.one()

        event = TransactionProcessingEvent
        event_in_window = and_(
            event.occurred_at >= window_started_at,
            event.occurred_at <= generated_at,
        )
        retry_event = event.event_type == "retry_queued"
        automatic_retry = and_(retry_event, event.source == "automatic_retry")
        event_result = await session.execute(
            select(
                func.count(event.id)
                .filter(and_(event_in_window, event.event_type == "received"))
                .label("received"),
                func.count(event.id)
                .filter(
                    and_(
                        event_in_window,
                        event.event_type == "duplicate_received",
                    )
                )
                .label("duplicates"),
                func.count(event.id)
                .filter(and_(event_in_window, event.event_type == "failed"))
                .label("failures"),
                func.count(event.id)
                .filter(
                    and_(
                        event_in_window,
                        or_(
                            event.event_type == "queue_publish_failed",
                            and_(
                                event.event_type == "failed",
                                event.failure_code == "queue_unavailable",
                            ),
                        ),
                    )
                )
                .label("queue_publish_failures"),
                func.count(event.id)
                .filter(and_(event_in_window, retry_event))
                .label("retries"),
                func.count(event.id)
                .filter(and_(event_in_window, automatic_retry))
                .label("automatic_retries"),
                func.count(func.distinct(event.transaction_id))
                .filter(and_(event_in_window, automatic_retry))
                .label("automatic_retry_transactions"),
                func.count(event.id)
                .filter(
                    and_(
                        event_in_window,
                        retry_event,
                        event.source == "manual_retry",
                    )
                )
                .label("manual_retries"),
                func.count(event.id)
                .filter(
                    and_(
                        event_in_window,
                        retry_event,
                        event.source == "bulk_retry",
                    )
                )
                .label("bulk_retries"),
                func.count(event.id)
                .filter(
                    and_(
                        event_in_window,
                        retry_event,
                        event.source == "watchdog",
                    )
                )
                .label("watchdog_retries"),
            )
        )
        events = event_result.one()

        completed_event = aliased(TransactionProcessingEvent)
        prior_failure = aliased(TransactionProcessingEvent)
        prior_automatic_retry = aliased(TransactionProcessingEvent)
        completed_in_window = and_(
            completed_event.event_type == "completed",
            completed_event.occurred_at >= window_started_at,
            completed_event.occurred_at <= generated_at,
        )
        recovery_result = await session.execute(
            select(
                func.count(func.distinct(completed_event.transaction_id))
                .filter(
                    exists(
                        select(1).where(
                            prior_failure.transaction_id
                            == completed_event.transaction_id,
                            prior_failure.event_type == "failed",
                            prior_failure.occurred_at
                            < completed_event.occurred_at,
                        )
                    )
                )
                .label("recovered"),
                func.count(func.distinct(completed_event.transaction_id))
                .filter(
                    exists(
                        select(1).where(
                            prior_automatic_retry.transaction_id
                            == completed_event.transaction_id,
                            prior_automatic_retry.event_type == "retry_queued",
                            prior_automatic_retry.source == "automatic_retry",
                            prior_automatic_retry.occurred_at
                            >= window_started_at,
                            prior_automatic_retry.occurred_at
                            < completed_event.occurred_at,
                        )
                    )
                )
                .label("automatic_retry_successes"),
            ).where(completed_in_window)
        )
        recoveries = recovery_result.one()

        lifecycle = (
            select(
                event.transaction_id.label("transaction_id"),
                func.min(event.occurred_at)
                .filter(event.event_type == "received")
                .label("received_at"),
                func.max(event.occurred_at)
                .filter(event.event_type.in_(["completed", "rejected"]))
                .label("finished_at"),
            )
            .group_by(event.transaction_id)
            .subquery()
        )
        duration_seconds = func.extract(
            "epoch",
            lifecycle.c.finished_at - lifecycle.c.received_at,
        )
        latency_result = await session.execute(
            select(
                func.avg(duration_seconds).label("average_seconds"),
                func.percentile_cont(0.95)
                .within_group(duration_seconds)
                .label("p95_seconds"),
            ).where(
                lifecycle.c.received_at.is_not(None),
                lifecycle.c.finished_at >= window_started_at,
                lifecycle.c.finished_at <= generated_at,
            )
        )
        latency = latency_result.one()

        finalized = (
            outcomes.completed + outcomes.rejected + outcomes.terminal_failed
        )
        return {
            "received_transactions": events.received,
            "duplicate_deliveries": events.duplicates,
            "processed_transactions": outcomes.processed,
            "completed_transactions": outcomes.completed,
            "rejected_transactions": outcomes.rejected,
            "terminal_failed_transactions": outcomes.terminal_failed,
            "pending_retry_transactions": outcomes.pending_retry,
            "failure_events": events.failures,
            "queue_publish_failures": events.queue_publish_failures,
            "retry_events": events.retries,
            "automatic_retry_events": events.automatic_retries,
            "manual_retry_events": events.manual_retries,
            "bulk_retry_events": events.bulk_retries,
            "watchdog_retry_events": events.watchdog_retries,
            "recovered_transactions": recoveries.recovered,
            "automatic_retry_transactions": (
                events.automatic_retry_transactions
            ),
            "automatic_retry_successes": (
                recoveries.automatic_retry_successes
            ),
            "completion_rate_percent": percentage(
                outcomes.completed,
                finalized,
            ),
            "automatic_retry_success_rate_percent": percentage(
                recoveries.automatic_retry_successes,
                events.automatic_retry_transactions,
            ),
            "average_processing_seconds": optional_round(
                latency.average_seconds
            ),
            "p95_processing_seconds": optional_round(latency.p95_seconds),
        }

    @staticmethod
    def _record_processing_slo_incident_event(
        session: AsyncSession,
        *,
        incident_id: int,
        event_type: str,
        occurred_at: datetime,
        status: Optional[str] = None,
        signature: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> None:
        session.add(
            ProcessingSLOIncidentEvent(
                incident_id=incident_id,
                event_type=event_type,
                status=status,
                signature=signature,
                event_metadata=metadata or {},
                occurred_at=occurred_at,
            )
        )

    @classmethod
    async def observe_processing_slo(
        cls,
        session: AsyncSession,
        *,
        evaluation: dict,
        metrics: dict,
        thresholds: dict,
        window_hours: int,
        observed_at: datetime,
        cooldown_minutes: int,
    ) -> tuple[Optional[ProcessingSLOIncident], bool, bool]:
        """Persist one SLO observation and decide whether to notify."""
        # Serialize concurrent beat/manual invocations inside PostgreSQL too.
        await session.execute(select(func.pg_advisory_xact_lock(20261208)))
        session.add(
            ProcessingSLOCheck(
                checked_at=observed_at,
                status=evaluation["status"],
            )
        )
        open_result = await session.execute(
            select(ProcessingSLOIncident)
            .where(ProcessingSLOIncident.resolved_at.is_(None))
            .order_by(ProcessingSLOIncident.started_at.desc())
            .limit(1)
            .with_for_update()
        )
        incident = open_result.scalar_one_or_none()

        if evaluation["status"] == "healthy":
            if incident is not None:
                incident.last_observed_at = observed_at
                incident.resolved_at = observed_at
                if incident.last_notified_at is None:
                    incident.recovery_notified_at = observed_at
                cls._record_processing_slo_incident_event(
                    session,
                    incident_id=incident.id,
                    event_type="resolved",
                    occurred_at=observed_at,
                    status="healthy",
                    signature=evaluation["signature"],
                    metadata={"sample_size": evaluation["sample_size"]},
                )
                await session.flush()
                should_notify = (
                    incident.last_notified_at is not None
                    and incident.recovery_notified_at is None
                )
                return incident, should_notify, should_notify

            pending_recovery_result = await session.execute(
                select(ProcessingSLOIncident)
                .where(
                    ProcessingSLOIncident.resolved_at.is_not(None),
                    ProcessingSLOIncident.last_notified_at.is_not(None),
                    ProcessingSLOIncident.recovery_notified_at.is_(None),
                )
                .order_by(ProcessingSLOIncident.resolved_at.desc())
                .limit(1)
                .with_for_update()
            )
            pending_recovery = pending_recovery_result.scalar_one_or_none()
            return (
                pending_recovery,
                pending_recovery is not None,
                pending_recovery is not None,
            )

        if incident is None:
            incident = ProcessingSLOIncident(
                current_status=evaluation["status"],
                peak_status=evaluation["status"],
                signature=evaluation["signature"],
                window_hours=window_hours,
                sample_size=evaluation["sample_size"],
                sample_qualified=evaluation["sample_qualified"],
                violations=evaluation["violations"],
                metrics_snapshot=metrics,
                thresholds_snapshot=thresholds,
                started_at=observed_at,
                last_observed_at=observed_at,
            )
            session.add(incident)
            await session.flush()
            cls._record_processing_slo_incident_event(
                session,
                incident_id=incident.id,
                event_type="opened",
                occurred_at=observed_at,
                status=evaluation["status"],
                signature=evaluation["signature"],
                metadata={
                    "sample_size": evaluation["sample_size"],
                    "violations": evaluation["violations"],
                },
            )
        else:
            previous_status = incident.current_status
            previous_signature = incident.signature
            incident.current_status = evaluation["status"]
            if evaluation["status"] == "critical":
                incident.peak_status = "critical"
            incident.signature = evaluation["signature"]
            incident.window_hours = window_hours
            incident.sample_size = evaluation["sample_size"]
            incident.sample_qualified = evaluation["sample_qualified"]
            incident.violations = evaluation["violations"]
            incident.metrics_snapshot = metrics
            incident.thresholds_snapshot = thresholds
            incident.last_observed_at = observed_at
            if (
                previous_status != evaluation["status"]
                or previous_signature != evaluation["signature"]
            ):
                cls._record_processing_slo_incident_event(
                    session,
                    incident_id=incident.id,
                    event_type="updated",
                    occurred_at=observed_at,
                    status=evaluation["status"],
                    signature=evaluation["signature"],
                    metadata={
                        "previous_status": previous_status,
                        "previous_signature": previous_signature,
                        "sample_size": evaluation["sample_size"],
                        "violations": evaluation["violations"],
                    },
                )

        changed_since_notification = (
            incident.last_notified_status != evaluation["status"]
            or incident.last_notified_signature != evaluation["signature"]
        )
        reminder_due = (
            incident.last_notified_at is not None
            and incident.last_notified_at
            <= observed_at - timedelta(minutes=cooldown_minutes)
        )
        should_notify = (
            incident.last_notified_at is None
            or changed_since_notification
            or reminder_due
        )
        return incident, should_notify, False

    @classmethod
    async def mark_processing_slo_incident_notified(
        cls,
        session: AsyncSession,
        *,
        incident_id: int,
        notified_at: datetime,
        recovered: bool,
    ) -> Optional[ProcessingSLOIncident]:
        """Record a successfully delivered incident or recovery alert."""
        result = await session.execute(
            select(ProcessingSLOIncident)
            .where(ProcessingSLOIncident.id == incident_id)
            .with_for_update()
        )
        incident = result.scalar_one_or_none()
        if incident is None:
            return None

        incident.notification_count += 1
        if recovered:
            incident.recovery_notified_at = notified_at
        else:
            incident.last_notified_at = notified_at
            incident.last_notified_status = incident.current_status
            incident.last_notified_signature = incident.signature
        cls._record_processing_slo_incident_event(
            session,
            incident_id=incident.id,
            event_type=("recovery_notified" if recovered else "notification_sent"),
            occurred_at=notified_at,
            status=("healthy" if recovered else incident.current_status),
            signature=incident.signature,
            metadata={"notification_count": incident.notification_count},
        )
        await session.flush()
        return incident

    @classmethod
    async def get_processing_slo_incidents(
        cls,
        session: AsyncSession,
        *,
        limit: int,
        offset: int,
        state: Optional[str] = None,
        severity: Optional[str] = None,
    ) -> tuple[list[ProcessingSLOIncident], int]:
        """Return paginated SLO incident history, newest first."""
        filters = []
        if state == "open":
            filters.append(ProcessingSLOIncident.resolved_at.is_(None))
        elif state == "resolved":
            filters.append(ProcessingSLOIncident.resolved_at.is_not(None))
        if severity is not None:
            filters.append(ProcessingSLOIncident.peak_status == severity)

        total_result = await session.execute(
            select(func.count(ProcessingSLOIncident.id)).where(*filters)
        )
        result = await session.execute(
            select(ProcessingSLOIncident)
            .where(*filters)
            .order_by(
                ProcessingSLOIncident.started_at.desc(),
                ProcessingSLOIncident.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all()), total_result.scalar_one()

    @classmethod
    async def get_processing_slo_incident_analytics(
        cls,
        session: AsyncSession,
        *,
        window_started_at: datetime,
        generated_at: datetime,
    ) -> dict:
        """Read overlapping incidents and their in-window threshold breaches."""
        incident = ProcessingSLOIncident
        event = ProcessingSLOIncidentEvent
        evaluation_events = ("opened", "updated")
        previous_event = aliased(event)
        # Carry forward only the last evaluation at the start of the window.
        carry_in_event_id = (
            select(previous_event.id)
            .where(
                previous_event.incident_id == incident.id,
                previous_event.event_type.in_(evaluation_events),
                previous_event.occurred_at <= window_started_at,
            )
            .order_by(previous_event.occurred_at.desc(), previous_event.id.desc())
            .limit(1)
            .correlate(incident)
            .scalar_subquery()
        )
        result = await session.execute(
            select(
                incident.id,
                incident.started_at,
                incident.resolved_at,
                event.event_metadata["violations"],
            )
            .select_from(incident)
            .outerjoin(
                event,
                and_(
                    event.incident_id == incident.id,
                    event.event_type.in_(evaluation_events),
                    event.occurred_at >= incident.started_at,
                    event.occurred_at < generated_at,
                    or_(
                        incident.resolved_at.is_(None),
                        event.occurred_at <= incident.resolved_at,
                    ),
                    or_(
                        event.occurred_at > window_started_at,
                        event.id == carry_in_event_id,
                    ),
                ),
            )
            .where(
                incident.started_at < generated_at,
                or_(
                    incident.resolved_at.is_(None),
                    incident.resolved_at > window_started_at,
                ),
            )
            .order_by(incident.started_at, incident.id)
        )
        return summarize_processing_slo_incidents(
            result.tuples(),
            window_started_at=window_started_at,
            generated_at=generated_at,
        )

    @classmethod
    async def get_latest_processing_slo_check(
        cls,
        session: AsyncSession,
        *,
        as_of: datetime,
    ) -> ProcessingSLOCheck | None:
        """Return the newest committed check at or before the snapshot time."""
        check = ProcessingSLOCheck
        result = await session.execute(
            select(check)
            .where(check.checked_at <= as_of)
            .order_by(check.checked_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    @classmethod
    async def get_processing_slo_checks(
        cls,
        session: AsyncSession,
        *,
        window_started_at: datetime,
        generated_at: datetime,
    ) -> Sequence[tuple[datetime, str]]:
        """Return in-window checks and the last earlier check, newest first."""
        check = ProcessingSLOCheck
        previous_check_time = (
            select(func.max(check.checked_at))
            .where(check.checked_at < window_started_at)
            .correlate(None)
            .scalar_subquery()
        )
        query = (
            select(check.checked_at, check.status)
            .where(
                check.checked_at >= func.coalesce(
                    previous_check_time, window_started_at
                ),
                check.checked_at <= generated_at,
            )
            .order_by(check.checked_at.desc())
        )
        result = await session.execute(query)
        return result.tuples().all()

    @classmethod
    async def get_processing_slo_incident_events(
        cls,
        session: AsyncSession,
        *,
        incident_id: int,
        limit: int,
        offset: int,
    ) -> tuple[list[ProcessingSLOIncidentEvent], int]:
        """Return one incident's append-only timeline."""
        exists_result = await session.execute(
            select(ProcessingSLOIncident.id).where(
                ProcessingSLOIncident.id == incident_id
            )
        )
        if exists_result.scalar_one_or_none() is None:
            return [], -1

        total_result = await session.execute(
            select(func.count(ProcessingSLOIncidentEvent.id)).where(
                ProcessingSLOIncidentEvent.incident_id == incident_id
            )
        )
        result = await session.execute(
            select(ProcessingSLOIncidentEvent)
            .where(ProcessingSLOIncidentEvent.incident_id == incident_id)
            .order_by(
                ProcessingSLOIncidentEvent.occurred_at,
                ProcessingSLOIncidentEvent.id,
            )
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all()), total_result.scalar_one()

    @classmethod
    async def get_or_create_webhook_event(
        cls,
        session: AsyncSession,
        event_key: str,
    ) -> tuple[WebhookEvent, bool]:
        """Атомарно занять idempotency key или вернуть существующее событие."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = (
            pg_insert(WebhookEvent)
            .values(key=event_key)
            .on_conflict_do_nothing(index_elements=[WebhookEvent.key])
            .returning(WebhookEvent.key)
        )
        result = await session.execute(stmt)
        created = result.scalar_one_or_none() is not None

        event_result = await session.execute(
            select(WebhookEvent).where(WebhookEvent.key == event_key)
        )
        event = event_result.scalar_one()
        return event, created

    @classmethod
    async def get_transactions_by_date_range(
        cls,
        session: AsyncSession,
        start_date: date,
        end_date: date,
    ) -> list[Transaction]:
        """Получить транзакции за период."""
        result = await session.execute(
            select(Transaction)
            .where(Transaction.created_at >= start_date)
            .where(Transaction.created_at <= end_date)
            .order_by(Transaction.created_at.desc())
        )
        return list(result.scalars().all())

    @classmethod
    async def get_real_expenses_for_period(
        cls,
        session: AsyncSession,
        start_time: datetime,
        end_time: datetime,
        account_type: Optional[str] = None,
    ) -> Decimal:
        """Суммировать реальные траты за период (исключая переводы самому себе)."""
        query = select(func.coalesce(func.sum(func.abs(Transaction.amount)), 0)) \
            .where(Transaction.is_parsed == True) \
            .where(Transaction.is_expense == True) \
            .where(Transaction.category != 'Перевод между счетами') \
            .where(Transaction.created_at >= start_time) \
            .where(Transaction.created_at <= end_time)

        if account_type:
            query = query.where(Transaction.account_type == account_type)

        result = await session.execute(query)
        return result.scalar()
    @classmethod
    async def get_latest_savings_balance(cls, session: AsyncSession) -> Decimal:
        """Получить актуальный остаток по накопительному счёту."""
        result = await session.execute(
            select(Transaction.balance_after)
            .where(Transaction.account_type == "savings")
            .where(Transaction.balance_after.is_not(None))
            .order_by(Transaction.created_at.desc())
            .limit(1)
        )
        balance = result.scalar()
        return balance or Decimal("0")

    # ─── BillingPeriod CRUD ─────────────────────────────────────

    @classmethod
    async def get_or_create_billing_period(
        cls,
        session: AsyncSession,
        month: date,
        grace_deadline: date,
    ) -> BillingPeriod:
        """
        Найти или создать отчётный период по дате месяца.

        month: первое число месяца (date(2026, 4, 1))
        grace_deadline: последний день месяца+3
        """
        result = await session.execute(
            select(BillingPeriod).where(BillingPeriod.month == month)
        )
        period = result.scalar_one_or_none()

        if period is None:
            period = BillingPeriod(
                month=month,
                grace_deadline=grace_deadline,
                total_spent=Decimal("0"),
                is_closed=False,
            )
            session.add(period)
            await session.flush()
            logger.info(f"Created BillingPeriod: {month} → deadline {grace_deadline}")

        return period

    @classmethod
    async def get_billing_period_by_month(
        cls, session: AsyncSession, month: date
    ) -> Optional[BillingPeriod]:
        """Найти отчётный период по месяцу."""
        result = await session.execute(
            select(BillingPeriod).where(BillingPeriod.month == month)
        )
        return result.scalar_one_or_none()

    @classmethod
    async def get_billing_period_balances(
        cls, session: AsyncSession
    ) -> list[PeriodBalance]:
        """Read spending and repayments in one snapshot without updating is_closed."""
        result = await session.execute(
            select(
                BillingPeriod.id,
                BillingPeriod.month,
                BillingPeriod.grace_deadline,
                BillingPeriod.total_spent,
                func.coalesce(func.sum(CreditPayment.amount), 0),
            )
            .select_from(BillingPeriod)
            .outerjoin(CreditPayment, CreditPayment.billing_period_id == BillingPeriod.id)
            .group_by(BillingPeriod.id)
        )
        return [PeriodBalance(*row) for row in result]

    @classmethod
    async def get_open_billing_periods(
        cls, session: AsyncSession
    ) -> list[BillingPeriod]:
        """Получить периоды с долгом, попутно исправив устаревшие флаги."""
        result = await session.execute(
            select(BillingPeriod)
            .order_by(BillingPeriod.grace_deadline.asc(), BillingPeriod.id.asc())
        )
        periods = list(result.scalars().all())
        open_periods = []
        state_changed = False

        for period in periods:
            total_paid = await cls.get_period_total_payments(session, period.id)
            state = calculate_billing_period_state(period.total_spent, total_paid)
            if period.is_closed != state.is_closed:
                period.is_closed = state.is_closed
                state_changed = True
            if not state.is_closed:
                open_periods.append(period)

        if state_changed:
            await session.flush()

        return open_periods

    @classmethod
    async def reconcile_billing_period_status(
        cls,
        session: AsyncSession,
        period_id: int,
    ) -> Optional[BillingPeriodState]:
        """Synchronize ``is_closed`` with the period's actual outstanding debt."""
        result = await session.execute(
            select(BillingPeriod).where(BillingPeriod.id == period_id)
        )
        period = result.scalar_one_or_none()
        if period is None:
            return None

        total_paid = await cls.get_period_total_payments(session, period_id)
        state = calculate_billing_period_state(period.total_spent, total_paid)
        period.is_closed = state.is_closed
        await session.flush()
        return state

    @classmethod
    async def update_billing_period_spent(
        cls,
        session: AsyncSession,
        period_id: int,
        total_spent: Decimal,
    ) -> Optional[BillingPeriod]:
        """Обновить сумму трат в периоде."""
        result = await session.execute(
            select(BillingPeriod).where(BillingPeriod.id == period_id)
        )
        period = result.scalar_one_or_none()
        if period:
            period.total_spent = total_spent
            await session.flush()
        return period

    @classmethod
    async def close_billing_period(
        cls,
        session: AsyncSession,
        period_id: int,
    ) -> Optional[BillingPeriod]:
        """Отметить период как закрытый (долг погашен)."""
        result = await session.execute(
            select(BillingPeriod).where(BillingPeriod.id == period_id)
        )
        period = result.scalar_one_or_none()
        if period:
            period.is_closed = True
            await session.flush()
        return period

    @classmethod
    async def get_total_unpaid_expenses(
        cls, session: AsyncSession
    ) -> Decimal:
        """Остаток долга по всем периодам с учётом частичных платежей."""
        periods = await cls.get_open_billing_periods(session)
        total = Decimal("0")
        for period in periods:
            total += await cls.get_period_outstanding(session, period.id)
        return total

    @classmethod
    async def get_month_expenses_total(
        cls,
        session: AsyncSession,
        month: date,
    ) -> Decimal:
        """Сумма расходов за конкретный месяц (по billing_period)."""
        result = await session.execute(
            select(func.coalesce(func.sum(func.abs(Transaction.amount)), 0))
            .join(BillingPeriod, Transaction.billing_period_id == BillingPeriod.id)
            .where(BillingPeriod.month == month)
            .where(Transaction.is_expense == True)
            .where(Transaction.is_parsed == True)
        )
        return result.scalar()

    # ─── Лимиты и бюджеты ────────────────────────────────────────

    @classmethod
    async def get_budget_limit(
        cls, session: AsyncSession, category: str
    ) -> Optional[BudgetLimit]:
        """Получить лимит по категории расходов."""
        result = await session.execute(
            select(BudgetLimit)
            .where(BudgetLimit.category == category)
            .where(BudgetLimit.is_active == True)
        )
        return result.scalar_one_or_none()

    @classmethod
    async def get_month_category_expenses(
        cls,
        session: AsyncSession,
        category: str,
        month: date,
    ) -> Decimal:
        """Сумма расходов по категории за месяц."""
        result = await session.execute(
            select(func.coalesce(func.sum(func.abs(Transaction.amount)), 0))
            .where(Transaction.category == category)
            .where(Transaction.is_expense == True)
            .where(Transaction.is_parsed == True)
            .where(func.date_trunc('month', Transaction.created_at) == month)
        )
        return result.scalar()

    @classmethod
    async def set_budget_limit(
        cls,
        session: AsyncSession,
        category: str,
        monthly_limit: Decimal,
    ) -> BudgetLimit:
        """Установить или обновить лимит по категории."""
        result = await session.execute(
            select(BudgetLimit).where(BudgetLimit.category == category)
        )
        budget = result.scalar_one_or_none()

        if budget:
            budget.monthly_limit = monthly_limit
            budget.is_active = True
        else:
            budget = BudgetLimit(category=category, monthly_limit=monthly_limit, is_active=True)
            session.add(budget)

        await session.flush()
        return budget

    @classmethod
    async def get_period_total_payments(
        cls,
        session: AsyncSession,
        period_id: int,
    ) -> Decimal:
        """Сумма всех платежей по периоду."""
        result = await session.execute(
            select(func.coalesce(func.sum(CreditPayment.amount), 0))
            .where(CreditPayment.billing_period_id == period_id)
        )
        return result.scalar()

    @classmethod
    async def get_period_outstanding(
        cls,
        session: AsyncSession,
        period_id: int,
    ) -> Decimal:
        """Остаток долга периода: траты минус распределённые платежи."""
        result = await session.execute(
            select(BillingPeriod.total_spent).where(BillingPeriod.id == period_id)
        )
        total_spent = result.scalar_one_or_none() or Decimal("0")
        total_paid = await cls.get_period_total_payments(session, period_id)
        return calculate_billing_period_state(total_spent, total_paid).outstanding

    @classmethod
    async def get_total_unallocated_credit(
        cls,
        session: AsyncSession,
    ) -> Decimal:
        """Сумма авансовых платежей, ещё не применённых к покупкам."""
        result = await session.execute(
            select(func.coalesce(func.sum(UnallocatedCredit.remaining_amount), 0))
            .where(UnallocatedCredit.remaining_amount > 0)
        )
        return result.scalar()

    @classmethod
    async def get_open_unallocated_credits_for_update(
        cls,
        session: AsyncSession,
    ) -> list[UnallocatedCredit]:
        """Заблокировать доступные авансы и вернуть их в порядке поступления."""
        result = await session.execute(
            select(UnallocatedCredit)
            .where(UnallocatedCredit.remaining_amount > 0)
            .order_by(
                UnallocatedCredit.payment_date.asc(),
                UnallocatedCredit.id.asc(),
            )
            .with_for_update()
        )
        return list(result.scalars().all())

    @classmethod
    async def store_unallocated_credit(
        cls,
        session: AsyncSession,
        *,
        transaction_id: int,
        amount: Decimal,
        payment_date: date,
    ) -> UnallocatedCredit:
        """Сохранить нераспределённый остаток платежа без дублирования."""
        result = await session.execute(
            select(UnallocatedCredit).where(
                UnallocatedCredit.transaction_id == transaction_id
            )
        )
        credit = result.scalar_one_or_none()
        if credit is None:
            credit = UnallocatedCredit(
                transaction_id=transaction_id,
                original_amount=amount,
                remaining_amount=amount,
                payment_date=payment_date,
            )
            session.add(credit)
            await session.flush()
        return credit

    # ─── Investment Lots ─────────────────────────────────────────

    @classmethod
    async def create_investment_lot(
        cls,
        session: AsyncSession,
        *,
        ticker: str,
        isin: Optional[str],
        fund_name: str,
        fund_type: FundType,
        quantity: Decimal,
        purchase_price: Decimal,
        purchase_date: date,
        ldv_date: date,
    ) -> InvestmentLot:
        """Добавить новый лот покупки инвестиционного инструмента."""
        lot = InvestmentLot(
            ticker=ticker,
            isin=isin,
            fund_name=fund_name,
            fund_type=fund_type,
            quantity=quantity,
            purchase_price=purchase_price,
            purchase_date=purchase_date,
            ldv_date=ldv_date,
            is_active=True,
        )
        session.add(lot)
        await session.flush()
        return lot

    @classmethod
    async def get_active_lots(cls, session: AsyncSession) -> list[InvestmentLot]:
        """Все активные лоты (не проданные)."""
        result = await session.execute(
            select(InvestmentLot)
            .where(InvestmentLot.is_active == True)
            .order_by(InvestmentLot.ticker, InvestmentLot.purchase_date)
        )
        return list(result.scalars().all())

    @classmethod
    async def get_lots_by_ticker(
        cls, session: AsyncSession, ticker: str
    ) -> list[InvestmentLot]:
        """Активные лоты по тикеру."""
        result = await session.execute(
            select(InvestmentLot)
            .where(InvestmentLot.ticker == ticker)
            .where(InvestmentLot.is_active == True)
            .order_by(InvestmentLot.purchase_date)
        )
        return list(result.scalars().all())

    @classmethod
    async def lot_exists(
        cls, session: AsyncSession, ticker: str, purchase_date: date, quantity: Decimal
    ) -> bool:
        """Проверить, существует ли лот (для идемпотентного seed)."""
        result = await session.execute(
            select(InvestmentLot)
            .where(InvestmentLot.ticker == ticker)
            .where(InvestmentLot.purchase_date == purchase_date)
            .where(InvestmentLot.quantity == quantity)
        )
        return result.scalar_one_or_none() is not None

    # ─── Investment Prices ───────────────────────────────────────

    @classmethod
    async def upsert_investment_price(
        cls,
        session: AsyncSession,
        ticker: str,
        price_date: date,
        price: Decimal,
        source: str = "moex",
    ) -> InvestmentPrice:
        """Сохранить или обновить цену инструмента на дату."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = (
            pg_insert(InvestmentPrice)
            .values(
                ticker=ticker,
                price_date=price_date,
                price=price,
                source=source,
            )
            .on_conflict_do_update(
                constraint="uq_investment_price_ticker_date",
                set_={"price": price, "source": source},
            )
            .returning(InvestmentPrice)
        )
        result = await session.execute(stmt)
        await session.flush()
        return result.scalar_one()

    @classmethod
    async def get_latest_price(
        cls, session: AsyncSession, ticker: str
    ) -> Optional[InvestmentPrice]:
        """Последняя известная цена инструмента."""
        result = await session.execute(
            select(InvestmentPrice)
            .where(InvestmentPrice.ticker == ticker)
            .order_by(InvestmentPrice.price_date.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    @classmethod
    async def get_latest_prices_all(
        cls, session: AsyncSession
    ) -> dict[str, InvestmentPrice]:
        """Словарь последних цен для всех тикеров {ticker: InvestmentPrice}."""
        from sqlalchemy import distinct

        # Для каждого тикера — максимальная дата
        subq = (
            select(
                InvestmentPrice.ticker,
                func.max(InvestmentPrice.price_date).label("max_date"),
            )
            .group_by(InvestmentPrice.ticker)
            .subquery()
        )
        result = await session.execute(
            select(InvestmentPrice)
            .join(
                subq,
                (InvestmentPrice.ticker == subq.c.ticker)
                & (InvestmentPrice.price_date == subq.c.max_date),
            )
        )
        rows = result.scalars().all()
        return {r.ticker: r for r in rows}
