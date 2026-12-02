"""State transitions shared by individual and bulk transaction retries."""

from datetime import datetime

from app.services.automatic_retry import schedule_next_automatic_retry
from app.services.failure_classification import (
    FAILURE_QUEUE_UNAVAILABLE,
    mark_transaction_failed,
)


def prepare_transaction_for_retry(
    transaction,
    *,
    queued_at: datetime,
    reset_automatic_attempts: bool = True,
) -> None:
    """Reset terminal processing metadata before publishing a new task."""
    transaction.processing_status = "queued"
    transaction.processing_error = None
    transaction.processed_at = None
    transaction.queued_at = queued_at
    transaction.queue_recovery_attempts = 0
    transaction.failure_notified_at = None
    transaction.failure_code = None
    transaction.failure_retryable = None
    transaction.next_retry_at = None
    if reset_automatic_attempts:
        transaction.automatic_retry_attempts = 0


def mark_retry_queue_failure(
    transaction,
    *,
    failed_at: datetime,
    error_type: str,
) -> None:
    """Restore a retry to failed when its Celery task could not be published."""
    mark_transaction_failed(
        transaction,
        code=FAILURE_QUEUE_UNAVAILABLE,
        retryable=True,
        error=f"Background queue unavailable: {error_type}",
        failed_at=failed_at,
    )
    schedule_next_automatic_retry(transaction, failed_at=failed_at)
