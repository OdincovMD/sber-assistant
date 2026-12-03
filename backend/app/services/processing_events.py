"""Append-only, privacy-safe transaction processing event records."""

from datetime import date, datetime
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.db.models import TransactionProcessingEvent


MAX_EVENT_DETAIL_LENGTH = 500


def _json_safe(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _normalize_detail(detail: str | None) -> str | None:
    if detail is None:
        return None
    normalized = " ".join(detail.split())
    if len(normalized) > MAX_EVENT_DETAIL_LENGTH:
        return normalized[: MAX_EVENT_DETAIL_LENGTH - 1] + "…"
    return normalized


def record_processing_event(
    session,
    *,
    transaction_id: int,
    event_type: str,
    source: str,
    from_status: str | None = None,
    to_status: str | None = None,
    failure_code: str | None = None,
    detail: str | None = None,
    context: dict | None = None,
    occurred_at: datetime | None = None,
) -> "TransactionProcessingEvent":
    """Append an operational event without copying the original SMS text."""
    from app.db.models import TransactionProcessingEvent

    event = TransactionProcessingEvent(
        transaction_id=transaction_id,
        event_type=event_type,
        source=source,
        from_status=from_status,
        to_status=to_status,
        failure_code=failure_code,
        detail=_normalize_detail(detail),
        event_metadata=_json_safe(context or {}),
    )
    if occurred_at is not None:
        event.occurred_at = occurred_at
    session.add(event)
    return event
