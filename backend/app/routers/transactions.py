"""Transaction status, history, and recovery endpoints."""

import logging
from datetime import date
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import AsyncORM
from app.schemas import (
    AccountType,
    BulkTransactionRetryResponse,
    ProcessingSLOFreshnessResponse,
    ProcessingSLOGapHistoryResponse,
    ProcessingSLOIncidentAnalyticsResponse,
    ProcessingSLOIncidentEventHistoryResponse,
    ProcessingSLOIncidentEventResponse,
    ProcessingSLOIncidentHistoryResponse,
    ProcessingSLOIncidentResponse,
    TransactionHistoryResponse,
    TransactionProcessingEventHistoryResponse,
    TransactionProcessingEventResponse,
    TransactionProcessingMetricsResponse,
    TransactionProcessingSLOResponse,
    TransactionProcessingSummaryResponse,
    TransactionRetryResponse,
    TransactionStatusResponse,
)
from app.services.processing_health import (
    determine_processing_health,
    get_queue_stale_minutes,
)
from app.services.transaction_retry import (
    mark_retry_queue_failure,
    prepare_transaction_for_retry,
)
from app.services.processing_events import record_processing_event
from app.services.processing_slo import (
    PROCESSING_SLO_PROBE_STALE_AFTER_SECONDS,
    evaluate_processing_slo,
    get_processing_slo_thresholds,
    list_processing_slo_gaps,
    summarize_processing_slo_coverage,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["transactions"])


def _enum_value(value):
    return value.value if hasattr(value, "value") else value


def _to_response(transaction) -> TransactionStatusResponse:
    return TransactionStatusResponse(
        id=transaction.id,
        status=transaction.processing_status,
        created_at=transaction.created_at,
        queued_at=transaction.queued_at,
        queue_recovery_attempts=transaction.queue_recovery_attempts,
        processed_at=transaction.processed_at,
        failure_notified_at=transaction.failure_notified_at,
        failure_code=transaction.failure_code,
        failure_retryable=transaction.failure_retryable,
        automatic_retry_attempts=transaction.automatic_retry_attempts,
        next_retry_at=transaction.next_retry_at,
        account_type=_enum_value(transaction.account_type),
        amount=(
            float(transaction.amount)
            if transaction.amount is not None
            else None
        ),
        transaction_type=_enum_value(transaction.transaction_type),
        merchant=transaction.merchant,
        category=transaction.category,
        is_expense=transaction.is_expense,
        is_grace_safe=transaction.is_grace_safe,
        billing_period_id=transaction.billing_period_id,
        grace_deadline=transaction.grace_deadline,
        error=transaction.processing_error,
    )


def _event_to_response(event) -> TransactionProcessingEventResponse:
    return TransactionProcessingEventResponse(
        id=event.id,
        transaction_id=event.transaction_id,
        event_type=event.event_type,
        source=event.source,
        from_status=event.from_status,
        to_status=event.to_status,
        failure_code=event.failure_code,
        detail=event.detail,
        context=event.event_metadata or {},
        occurred_at=event.occurred_at,
    )


def _slo_incident_to_response(
    incident,
    *,
    generated_at: datetime,
) -> ProcessingSLOIncidentResponse:
    ended_at = incident.resolved_at or generated_at
    duration_seconds = max(
        0.0,
        (ended_at - incident.started_at).total_seconds(),
    )
    return ProcessingSLOIncidentResponse(
        id=incident.id,
        state="resolved" if incident.resolved_at is not None else "open",
        severity=incident.peak_status,
        last_status=incident.current_status,
        signature=incident.signature,
        window_hours=incident.window_hours,
        sample_size=incident.sample_size,
        sample_qualified=incident.sample_qualified,
        violations=incident.violations or [],
        metrics=incident.metrics_snapshot or {},
        thresholds=incident.thresholds_snapshot or {},
        started_at=incident.started_at,
        last_observed_at=incident.last_observed_at,
        resolved_at=incident.resolved_at,
        duration_seconds=round(duration_seconds, 3),
        last_notified_at=incident.last_notified_at,
        recovery_notified_at=incident.recovery_notified_at,
        notification_count=incident.notification_count,
    )


def _slo_incident_event_to_response(
    event,
) -> ProcessingSLOIncidentEventResponse:
    return ProcessingSLOIncidentEventResponse(
        id=event.id,
        incident_id=event.incident_id,
        event_type=event.event_type,
        status=event.status,
        signature=event.signature,
        context=event.event_metadata or {},
        occurred_at=event.occurred_at,
    )


@router.get("/transactions", response_model=TransactionHistoryResponse)
async def get_transaction_history(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status: Optional[
        Literal["queued", "completed", "rejected", "failed"]
    ] = None,
    account_type: Optional[AccountType] = None,
    transaction_type: Optional[str] = Query(
        None,
        pattern="^(purchase|payment|transfer|deposit|withdrawal|fee|unknown)$",
    ),
    is_expense: Optional[bool] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Вернуть историю операций с фильтрами и offset-пагинацией."""
    if date_from is not None and date_to is not None and date_from > date_to:
        raise HTTPException(
            status_code=422,
            detail="date_from must not be later than date_to",
        )

    transactions, total = await AsyncORM.get_transaction_history(
        db,
        limit=limit,
        offset=offset,
        processing_status=status,
        account_type=account_type.value if account_type is not None else None,
        transaction_type=transaction_type,
        is_expense=is_expense,
        date_from=date_from,
        date_to=date_to,
    )
    return TransactionHistoryResponse(
        items=[_to_response(transaction) for transaction in transactions],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/transactions/summary",
    response_model=TransactionProcessingSummaryResponse,
)
async def get_transaction_processing_summary(
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Вернуть одно агрегированное состояние очереди и ошибок обработки."""
    generated_at = datetime.now(timezone.utc)
    stale_after_minutes = get_queue_stale_minutes()
    summary = await AsyncORM.get_transaction_processing_summary(
        db,
        stale_before=generated_at - timedelta(minutes=stale_after_minutes),
    )
    health = determine_processing_health(
        queued=summary["queued"],
        stale_queued=summary["stale_queued"],
        failed=summary["failed"],
        unnotified_failures=summary["unnotified_failures"],
    )
    return TransactionProcessingSummaryResponse(
        health=health,
        generated_at=generated_at,
        stale_after_minutes=stale_after_minutes,
        **summary,
    )


@router.get(
    "/transactions/metrics",
    response_model=TransactionProcessingMetricsResponse,
)
async def get_transaction_processing_metrics(
    window_hours: int = Query(24, ge=1, le=720),
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Вернуть операционные метрики обработки за выбранное окно."""
    generated_at = datetime.now(timezone.utc)
    window_started_at = generated_at - timedelta(hours=window_hours)
    metrics = await AsyncORM.get_transaction_processing_metrics(
        db,
        window_started_at=window_started_at,
        generated_at=generated_at,
    )
    return TransactionProcessingMetricsResponse(
        generated_at=generated_at,
        window_started_at=window_started_at,
        window_hours=window_hours,
        **metrics,
    )


@router.get(
    "/transactions/slo",
    response_model=TransactionProcessingSLOResponse,
)
async def get_transaction_processing_slo(
    window_hours: Optional[int] = Query(None, ge=1, le=720),
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Оценить операционные метрики относительно настраиваемых SLO."""
    thresholds = get_processing_slo_thresholds()
    evaluated_window = window_hours or thresholds.window_hours
    generated_at = datetime.now(timezone.utc)
    window_started_at = generated_at - timedelta(hours=evaluated_window)
    metrics = await AsyncORM.get_transaction_processing_metrics(
        db,
        window_started_at=window_started_at,
        generated_at=generated_at,
    )
    evaluation = evaluate_processing_slo(metrics, thresholds)
    metrics_response = TransactionProcessingMetricsResponse(
        generated_at=generated_at,
        window_started_at=window_started_at,
        window_hours=evaluated_window,
        **metrics,
    )
    return TransactionProcessingSLOResponse(
        status=evaluation["status"],
        generated_at=generated_at,
        window_started_at=window_started_at,
        window_hours=evaluated_window,
        sample_size=evaluation["sample_size"],
        sample_qualified=evaluation["sample_qualified"],
        thresholds=thresholds.to_dict(),
        violations=evaluation["violations"],
        metrics=metrics_response,
    )


@router.get(
    "/transactions/slo/incidents",
    response_model=ProcessingSLOIncidentHistoryResponse,
)
async def get_processing_slo_incidents(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    state: Optional[Literal["open", "resolved"]] = None,
    severity: Optional[Literal["degraded", "critical"]] = None,
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Вернуть постоянную историю SLO-инцидентов."""
    generated_at = datetime.now(timezone.utc)
    incidents, total = await AsyncORM.get_processing_slo_incidents(
        db,
        limit=limit,
        offset=offset,
        state=state,
        severity=severity,
    )
    return ProcessingSLOIncidentHistoryResponse(
        items=[
            _slo_incident_to_response(item, generated_at=generated_at)
            for item in incidents
        ],
        total=total,
        limit=limit,
        offset=offset,
        generated_at=generated_at,
    )


@router.get(
    "/transactions/slo/incidents/analytics",
    response_model=ProcessingSLOIncidentAnalyticsResponse,
)
async def get_processing_slo_incident_analytics(
    window_days: int = Query(7, ge=1, le=30),
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Сводка надёжности по журналу SLO-инцидентов."""
    generated_at = datetime.now(timezone.utc)
    window_started_at = generated_at - timedelta(days=window_days)
    analytics = await AsyncORM.get_processing_slo_incident_analytics(
        db,
        window_started_at=window_started_at,
        generated_at=generated_at,
    )
    checks = await AsyncORM.get_processing_slo_checks(
        db,
        window_started_at=window_started_at,
        generated_at=generated_at,
    )
    coverage = summarize_processing_slo_coverage(
        checks,
        window_started_at=window_started_at,
        generated_at=generated_at,
    )
    return ProcessingSLOIncidentAnalyticsResponse(
        window_days=window_days,
        window_started_at=window_started_at,
        generated_at=generated_at,
        coverage=coverage,
        **analytics,
    )


@router.get(
    "/transactions/slo/coverage/freshness",
    response_model=ProcessingSLOFreshnessResponse,
    responses={503: {"model": ProcessingSLOFreshnessResponse}},
)
async def get_processing_slo_freshness(
    response: Response,
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Проверить, когда прошла последняя периодическая проверка SLO."""
    generated_at = datetime.now(timezone.utc)
    last_check = await AsyncORM.get_latest_processing_slo_check(
        db, as_of=generated_at
    )
    stale_after = PROCESSING_SLO_PROBE_STALE_AFTER_SECONDS
    age_seconds = None
    freshness: Literal["fresh", "stale", "no_checks"] = "no_checks"
    if last_check is not None:
        age_seconds = (generated_at - last_check.checked_at).total_seconds()
        freshness = "stale" if age_seconds >= stale_after else "fresh"

    response.headers["Cache-Control"] = "no-store"
    if freshness != "fresh":
        response.status_code = 503

    return ProcessingSLOFreshnessResponse(
        status=freshness,
        generated_at=generated_at,
        stale_after_seconds=stale_after,
        last_checked_at=last_check.checked_at if last_check else None,
        last_slo_status=last_check.status if last_check else None,
        age_seconds=age_seconds,
    )


@router.get(
    "/transactions/slo/coverage/gaps",
    response_model=ProcessingSLOGapHistoryResponse,
)
async def get_processing_slo_coverage_gaps(
    window_days: int = Query(7, ge=1, le=30),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """История интервалов без актуальной проверки SLO."""
    generated_at = datetime.now(timezone.utc)
    window_started_at = generated_at - timedelta(days=window_days)
    checks = await AsyncORM.get_processing_slo_checks(
        db,
        window_started_at=window_started_at,
        generated_at=generated_at,
    )
    gaps = list_processing_slo_gaps(
        checks,
        window_started_at=window_started_at,
        generated_at=generated_at,
    )
    return ProcessingSLOGapHistoryResponse(
        window_days=window_days,
        window_started_at=window_started_at,
        generated_at=generated_at,
        limit=limit,
        offset=offset,
        total=len(gaps),
        items=gaps[offset : offset + limit],
    )


@router.get(
    "/transactions/slo/incidents/{incident_id}/events",
    response_model=ProcessingSLOIncidentEventHistoryResponse,
)
async def get_processing_slo_incident_events(
    incident_id: int,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Вернуть append-only хронологию одного SLO-инцидента."""
    events, total = await AsyncORM.get_processing_slo_incident_events(
        db,
        incident_id=incident_id,
        limit=limit,
        offset=offset,
    )
    if total < 0:
        raise HTTPException(status_code=404, detail="SLO incident not found")
    return ProcessingSLOIncidentEventHistoryResponse(
        items=[_slo_incident_event_to_response(event) for event in events],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/transactions/retry-failed",
    response_model=BulkTransactionRetryResponse,
    status_code=202,
)
async def retry_failed_transactions(
    limit: int = Query(20, ge=1, le=100),
    include_non_retryable: bool = Query(False),
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Повторно поставить ограниченную пачку failed-транзакций в очередь."""
    from app.tasks.celery_worker import process_sms_task

    transactions = await AsyncORM.claim_failed_transactions_for_retry(
        db,
        limit=limit,
        retryable_only=not include_non_retryable,
    )
    if not transactions:
        return BulkTransactionRetryResponse(
            status="empty",
            selected_count=0,
            queued_count=0,
            failed_count=0,
            queued_ids=[],
            failed_ids=[],
        )

    queued_at = datetime.now(timezone.utc)
    transaction_ids = [transaction.id for transaction in transactions]
    for transaction in transactions:
        previous_status = transaction.processing_status
        prepare_transaction_for_retry(transaction, queued_at=queued_at)
        record_processing_event(
            db,
            transaction_id=transaction.id,
            event_type="retry_queued",
            source="bulk_retry",
            from_status=previous_status,
            to_status="queued",
            context={"include_non_retryable": include_non_retryable},
            occurred_at=queued_at,
        )

    # Watchdog восстановит строки, если процесс завершится между commit и delay.
    await db.commit()

    queued_ids: list[int] = []
    failed: dict[int, str] = {}
    for transaction_id in transaction_ids:
        try:
            process_sms_task.delay(transaction_id)
            queued_ids.append(transaction_id)
        except Exception as exc:
            logger.exception(
                "Could not requeue transaction %s in bulk retry",
                transaction_id,
            )
            failed[transaction_id] = type(exc).__name__

    failed_ids = list(failed)
    if failed_ids:
        failed_at = datetime.now(timezone.utc)
        failed_transactions = await AsyncORM.get_transactions_by_ids_for_update(
            db,
            failed_ids,
        )
        for transaction in failed_transactions:
            # Старое Celery-сообщение могло успеть обработать строку, пока
            # новая публикация падала. Не перезаписываем такой результат.
            if transaction.processing_status != "queued" or transaction.is_parsed:
                continue
            mark_retry_queue_failure(
                transaction,
                failed_at=failed_at,
                error_type=failed[transaction.id],
            )
            record_processing_event(
                db,
                transaction_id=transaction.id,
                event_type="failed",
                source="bulk_retry",
                from_status="queued",
                to_status="failed",
                failure_code=transaction.failure_code,
                detail=transaction.processing_error,
                context={"next_retry_at": transaction.next_retry_at},
                occurred_at=failed_at,
            )
        await db.commit()

    return BulkTransactionRetryResponse(
        status="partial" if failed_ids else "queued",
        selected_count=len(transaction_ids),
        queued_count=len(queued_ids),
        failed_count=len(failed_ids),
        queued_ids=queued_ids,
        failed_ids=failed_ids,
    )


@router.get(
    "/transactions/{transaction_id}",
    response_model=TransactionStatusResponse,
)
async def get_transaction_status(
    transaction_id: int,
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Вернуть статус обработки и распарсенные поля одной транзакции."""
    transaction = await AsyncORM.get_transaction_by_id(db, transaction_id)
    if transaction is None:
        raise HTTPException(status_code=404, detail="Transaction not found")

    return _to_response(transaction)


@router.get(
    "/transactions/{transaction_id}/events",
    response_model=TransactionProcessingEventHistoryResponse,
)
async def get_transaction_processing_events(
    transaction_id: int,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Вернуть хронологию обработки транзакции без исходного текста СМС."""
    transaction = await AsyncORM.get_transaction_by_id(db, transaction_id)
    if transaction is None:
        raise HTTPException(status_code=404, detail="Transaction not found")

    events, total = await AsyncORM.get_transaction_processing_events(
        db,
        transaction_id=transaction_id,
        limit=limit,
        offset=offset,
    )
    return TransactionProcessingEventHistoryResponse(
        items=[_event_to_response(event) for event in events],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/transactions/{transaction_id}/retry",
    response_model=TransactionRetryResponse,
    status_code=202,
)
async def retry_failed_transaction(
    transaction_id: int,
    db: AsyncSession = Depends(AsyncORM.get_db),
):
    """Повторно поставить упавшую транзакцию в очередь обработки."""
    from app.tasks.celery_worker import process_sms_task

    transaction = await AsyncORM.get_transaction_by_id_for_update(
        db,
        transaction_id,
    )
    if transaction is None:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if transaction.processing_status != "failed":
        raise HTTPException(
            status_code=409,
            detail="Only failed transactions can be retried",
        )

    previous_status = transaction.processing_status
    queued_at = datetime.now(timezone.utc)
    prepare_transaction_for_retry(
        transaction,
        queued_at=queued_at,
    )
    record_processing_event(
        db,
        transaction_id=transaction.id,
        event_type="retry_queued",
        source="manual_retry",
        from_status=previous_status,
        to_status="queued",
        occurred_at=queued_at,
    )

    # Worker должен увидеть статус queued до публикации задачи в Redis.
    await db.commit()

    try:
        process_sms_task.delay(transaction.id)
    except Exception as exc:
        logger.exception(
            "Could not requeue transaction %s",
            transaction.id,
        )
        mark_retry_queue_failure(
            transaction,
            failed_at=datetime.now(timezone.utc),
            error_type=type(exc).__name__,
        )
        record_processing_event(
            db,
            transaction_id=transaction.id,
            event_type="failed",
            source="manual_retry",
            from_status="queued",
            to_status="failed",
            failure_code=transaction.failure_code,
            detail=transaction.processing_error,
            context={"next_retry_at": transaction.next_retry_at},
            occurred_at=transaction.processed_at,
        )
        await db.commit()
        raise HTTPException(
            status_code=503,
            detail="Transaction remains failed because background processing is unavailable",
        ) from exc

    return TransactionRetryResponse(transaction_id=transaction.id)
