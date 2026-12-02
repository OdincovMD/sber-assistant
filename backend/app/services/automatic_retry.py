"""Bounded exponential backoff for retryable processing failures."""

import os
from datetime import datetime, timedelta


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


AUTOMATIC_RETRY_MAX_ATTEMPTS = _positive_int(
    "AUTOMATIC_RETRY_MAX_ATTEMPTS",
    3,
)
AUTOMATIC_RETRY_BASE_SECONDS = _positive_int(
    "AUTOMATIC_RETRY_BASE_SECONDS",
    60,
)
AUTOMATIC_RETRY_MAX_SECONDS = _positive_int(
    "AUTOMATIC_RETRY_MAX_SECONDS",
    900,
)
AUTOMATIC_RETRY_BATCH_SIZE = _positive_int(
    "AUTOMATIC_RETRY_BATCH_SIZE",
    100,
)


def get_retry_delay_seconds(
    completed_attempts: int,
    *,
    base_seconds: int = AUTOMATIC_RETRY_BASE_SECONDS,
    max_seconds: int = AUTOMATIC_RETRY_MAX_SECONDS,
) -> int:
    """Return the delay before the next attempt using capped exponential backoff."""
    safe_attempts = max(0, completed_attempts)
    return min(base_seconds * (2**safe_attempts), max_seconds)


def schedule_next_automatic_retry(
    transaction,
    *,
    failed_at: datetime,
    max_attempts: int = AUTOMATIC_RETRY_MAX_ATTEMPTS,
    base_seconds: int = AUTOMATIC_RETRY_BASE_SECONDS,
    max_seconds: int = AUTOMATIC_RETRY_MAX_SECONDS,
) -> datetime | None:
    """Schedule a retryable failure, or leave it terminal after the limit."""
    if (
        not transaction.failure_retryable
        or transaction.automatic_retry_attempts >= max_attempts
    ):
        transaction.next_retry_at = None
        return None

    delay = get_retry_delay_seconds(
        transaction.automatic_retry_attempts,
        base_seconds=base_seconds,
        max_seconds=max_seconds,
    )
    transaction.next_retry_at = failed_at + timedelta(seconds=delay)
    return transaction.next_retry_at
