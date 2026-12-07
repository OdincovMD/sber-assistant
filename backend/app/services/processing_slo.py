"""SLO evaluation and notification rules for transaction processing."""

import hashlib
import json
import math
import os
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal


SLOStatus = Literal["healthy", "degraded", "critical"]


@dataclass(frozen=True)
class ProcessingSLOThresholds:
    window_hours: int = 24
    minimum_finalized_transactions: int = 1
    minimum_completion_rate_percent: float = 95.0
    maximum_terminal_failures: int = 0
    maximum_queue_publish_failures: int = 0
    maximum_failure_events: int = 5
    maximum_p95_processing_seconds: float = 30.0
    alert_cooldown_minutes: int = 360

    def to_dict(self) -> dict:
        return asdict(self)


DEFAULT_SLO_THRESHOLDS = ProcessingSLOThresholds()


def _integer(
    name: str,
    default: int,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    if value < minimum or (maximum is not None and value > maximum):
        return default
    return value


def _float(name: str, default: float, *, minimum: float = 0.0) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= minimum else default


def get_processing_slo_thresholds() -> ProcessingSLOThresholds:
    """Load bounded thresholds without making invalid env values fatal."""
    defaults = DEFAULT_SLO_THRESHOLDS
    completion_rate = _float(
        "PROCESSING_SLO_MIN_COMPLETION_RATE_PERCENT",
        defaults.minimum_completion_rate_percent,
    )
    if completion_rate > 100:
        completion_rate = defaults.minimum_completion_rate_percent

    return ProcessingSLOThresholds(
        window_hours=_integer(
            "PROCESSING_SLO_WINDOW_HOURS",
            defaults.window_hours,
            minimum=1,
            maximum=720,
        ),
        minimum_finalized_transactions=_integer(
            "PROCESSING_SLO_MIN_FINALIZED_TRANSACTIONS",
            defaults.minimum_finalized_transactions,
            minimum=1,
        ),
        minimum_completion_rate_percent=completion_rate,
        maximum_terminal_failures=_integer(
            "PROCESSING_SLO_MAX_TERMINAL_FAILURES",
            defaults.maximum_terminal_failures,
        ),
        maximum_queue_publish_failures=_integer(
            "PROCESSING_SLO_MAX_QUEUE_FAILURES",
            defaults.maximum_queue_publish_failures,
        ),
        maximum_failure_events=_integer(
            "PROCESSING_SLO_MAX_FAILURE_EVENTS",
            defaults.maximum_failure_events,
        ),
        maximum_p95_processing_seconds=_float(
            "PROCESSING_SLO_MAX_P95_SECONDS",
            defaults.maximum_p95_processing_seconds,
        ),
        alert_cooldown_minutes=_integer(
            "PROCESSING_SLO_ALERT_COOLDOWN_MINUTES",
            defaults.alert_cooldown_minutes,
            minimum=1,
        ),
    )


def evaluate_processing_slo(
    metrics: dict,
    thresholds: ProcessingSLOThresholds,
) -> dict:
    """Evaluate operational metrics; business rejects are not outages."""
    finalized = (
        metrics["completed_transactions"]
        + metrics["rejected_transactions"]
        + metrics["terminal_failed_transactions"]
    )
    violations: list[dict] = []

    def add(
        metric: str,
        severity: Literal["degraded", "critical"],
        observed: float,
        threshold: float,
        comparison: Literal["maximum", "minimum"],
    ) -> None:
        violations.append(
            {
                "metric": metric,
                "severity": severity,
                "observed": observed,
                "threshold": threshold,
                "comparison": comparison,
            }
        )

    if (
        metrics["terminal_failed_transactions"]
        > thresholds.maximum_terminal_failures
    ):
        add(
            "terminal_failed_transactions",
            "critical",
            metrics["terminal_failed_transactions"],
            thresholds.maximum_terminal_failures,
            "maximum",
        )
    if (
        metrics["queue_publish_failures"]
        > thresholds.maximum_queue_publish_failures
    ):
        add(
            "queue_publish_failures",
            "critical",
            metrics["queue_publish_failures"],
            thresholds.maximum_queue_publish_failures,
            "maximum",
        )
    if (
        finalized >= thresholds.minimum_finalized_transactions
        and metrics["completion_rate_percent"]
        < thresholds.minimum_completion_rate_percent
    ):
        add(
            "completion_rate_percent",
            "degraded",
            metrics["completion_rate_percent"],
            thresholds.minimum_completion_rate_percent,
            "minimum",
        )
    if metrics["failure_events"] > thresholds.maximum_failure_events:
        add(
            "failure_events",
            "degraded",
            metrics["failure_events"],
            thresholds.maximum_failure_events,
            "maximum",
        )
    p95 = metrics.get("p95_processing_seconds")
    if p95 is not None and p95 > thresholds.maximum_p95_processing_seconds:
        add(
            "p95_processing_seconds",
            "degraded",
            p95,
            thresholds.maximum_p95_processing_seconds,
            "maximum",
        )

    status: SLOStatus = "healthy"
    if any(item["severity"] == "critical" for item in violations):
        status = "critical"
    elif violations:
        status = "degraded"

    signature_source = ",".join(
        sorted(f'{item["severity"]}:{item["metric"]}' for item in violations)
    )
    signature = hashlib.sha256(signature_source.encode()).hexdigest()[:16]
    return {
        "status": status,
        "sample_size": finalized,
        "sample_qualified": (
            finalized >= thresholds.minimum_finalized_transactions
        ),
        "violations": violations,
        "signature": signature,
    }


def build_processing_slo_message(
    evaluation: dict,
    *,
    window_hours: int,
    recovered: bool = False,
) -> str:
    """Build a privacy-safe operator message without transaction details."""
    if recovered:
        return "\n".join(
            [
                "ОБРАБОТКА ОПЕРАЦИЙ ВОССТАНОВЛЕНА",
                f"Окно наблюдения: {window_hours} ч.",
                "Все контролируемые показатели снова в пределах SLO.",
                "Проверка: GET /api/transactions/slo",
            ]
        )

    labels = {
        "terminal_failed_transactions": "Окончательные ошибки",
        "queue_publish_failures": "Сбои публикации в очередь",
        "completion_rate_percent": "Completion rate, %",
        "failure_events": "События ошибок",
        "p95_processing_seconds": "p95 обработки, сек.",
    }
    lines = [
        f"SLO ОБРАБОТКИ: {evaluation['status'].upper()}",
        f"Окно наблюдения: {window_hours} ч.",
        f"Завершённых исходов: {evaluation['sample_size']}",
        "",
    ]
    for violation in evaluation["violations"]:
        comparison = ">" if violation["comparison"] == "maximum" else "<"
        lines.append(
            f"{labels[violation['metric']]}: {violation['observed']} "
            f"(порог {comparison} {violation['threshold']})"
        )
    lines.extend(["", "Проверка: GET /api/transactions/slo"])
    return "\n".join(lines)


def notification_decision(
    previous_state_json: str | None,
    evaluation: dict,
    *,
    now: datetime,
    cooldown_minutes: int,
) -> tuple[bool, bool, str]:
    """Return notify/recovered flags and the state to persist after success."""
    previous: dict = {}
    if previous_state_json:
        try:
            previous = json.loads(previous_state_json)
        except (TypeError, ValueError):
            previous = {}

    previous_status = previous.get("status")
    recovered = (
        evaluation["status"] == "healthy"
        and previous_status in {"degraded", "critical"}
    )
    changed = (
        evaluation["status"] != previous_status
        or evaluation["signature"] != previous.get("signature")
    )
    reminder_due = False
    notified_at = previous.get("notified_at")
    if notified_at and evaluation["status"] != "healthy":
        try:
            elapsed = now - datetime.fromisoformat(notified_at)
            reminder_due = elapsed.total_seconds() >= cooldown_minutes * 60
        except (TypeError, ValueError):
            reminder_due = True

    should_notify = recovered or (
        evaluation["status"] != "healthy" and (changed or reminder_due)
    )
    state = {
        "status": evaluation["status"],
        "signature": evaluation["signature"],
        "notified_at": (
            now.isoformat() if should_notify else previous.get("notified_at")
        ),
    }
    return should_notify, recovered, json.dumps(state, sort_keys=True)
