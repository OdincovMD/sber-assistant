"""Stable failure codes and shared terminal-state transitions."""

from datetime import datetime


FAILURE_LLM_PARSE = "llm_parse_error"
FAILURE_WORKER = "worker_error"
FAILURE_QUEUE_UNAVAILABLE = "queue_unavailable"
FAILURE_QUEUE_RECOVERY_EXHAUSTED = "queue_recovery_exhausted"
FAILURE_UNKNOWN = "unknown_failure"


def mark_transaction_failed(
    transaction,
    *,
    code: str,
    retryable: bool,
    error: str,
    failed_at: datetime,
) -> None:
    """Persist a classified failure and reopen its notification cycle."""
    transaction.processing_status = "failed"
    transaction.processing_error = error
    transaction.processed_at = failed_at
    transaction.failure_code = code
    transaction.failure_retryable = retryable
    transaction.failure_notified_at = None
    transaction.next_retry_at = None
