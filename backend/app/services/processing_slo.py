"""SLO evaluation and notification rules for transaction processing."""

import hashlib
import math
import os
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from itertools import groupby
from operator import itemgetter
from typing import Literal

from app.services.processing_metrics import optional_round, percentage


SLOStatus = Literal["healthy", "degraded", "critical"]
PROCESSING_SLO_CHECK_INTERVAL_MINUTES = 15
PROCESSING_SLO_PROBE_STALE_AFTER_SECONDS = (
    PROCESSING_SLO_CHECK_INTERVAL_MINUTES + 5
) * 60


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


def summarize_processing_slo_incidents(
    rows: Iterable[tuple[int, datetime, datetime | None, list[dict] | None]],
    *,
    window_started_at: datetime,
    generated_at: datetime,
) -> dict:
    """Summarize incident/event rows ordered by incident start and ID."""
    started_count = open_count = resolved_count = 0
    resolved_seconds = violation_seconds = 0.0
    covered_until = window_started_at
    violation_counts: Counter[str] = Counter()

    for _, incident_rows in groupby(rows, key=itemgetter(0)):
        _, started_at, resolved_at, violations = next(incident_rows)
        if started_at >= window_started_at:
            started_count += 1
        if resolved_at is None or resolved_at > generated_at:
            open_count += 1
        else:
            resolved_count += 1
            resolved_seconds += (resolved_at - started_at).total_seconds()

        # Count only the uncovered part of each interval inside the window.
        interval_start = max(started_at, covered_until)
        interval_end = min(resolved_at or generated_at, generated_at)
        if interval_end > interval_start:
            violation_seconds += (interval_end - interval_start).total_seconds()
            covered_until = interval_end

        metrics = {violation["metric"] for violation in (violations or [])}
        for _, _, _, event_violations in incident_rows:
            metrics.update(
                violation["metric"] for violation in (event_violations or [])
            )
        violation_counts.update(metrics)

    window_seconds = (generated_at - window_started_at).total_seconds()
    return {
        "incident_count": open_count + resolved_count,
        "started_count": started_count,
        "resolved_count": resolved_count,
        "open_count": open_count,
        "mttr_seconds": optional_round(
            resolved_seconds / resolved_count if resolved_count else None
        ),
        "violation_seconds": round(violation_seconds, 3),
        "incident_free_percent": percentage(
            window_seconds - violation_seconds,
            window_seconds,
        ),
        "top_violations": [
            {"metric": metric, "incident_count": count}
            for metric, count in sorted(
                violation_counts.items(), key=lambda item: (-item[1], item[0])
            )
        ],
    }


def summarize_processing_slo_coverage(
    checks: Sequence[tuple[datetime, str]],
    *,
    window_started_at: datetime,
    generated_at: datetime,
) -> dict:
    """Carry each evaluation forward from newest-first check results."""
    interval = timedelta(minutes=PROCESSING_SLO_CHECK_INTERVAL_MINUTES)
    next_checked_at = generated_at
    observed_seconds = healthy_seconds = 0.0
    for checked_at, status in checks:
        start = max(checked_at, window_started_at)
        end = min(checked_at + interval, next_checked_at)
        seconds = max(0.0, (end - start).total_seconds())
        observed_seconds += seconds
        if status == "healthy":
            healthy_seconds += seconds
        next_checked_at = checked_at

    window_seconds = (generated_at - window_started_at).total_seconds()
    last_checked_at, last_status = checks[0] if checks else (None, None)
    return {
        "check_interval_minutes": PROCESSING_SLO_CHECK_INTERVAL_MINUTES,
        "last_checked_at": last_checked_at,
        "last_status": last_status,
        "last_check_stale": (
            generated_at >= last_checked_at + interval
            if last_checked_at is not None
            else None
        ),
        "observed_seconds": round(observed_seconds, 3),
        "unknown_seconds": round(window_seconds - observed_seconds, 3),
        "coverage_percent": percentage(observed_seconds, window_seconds),
        "healthy_percent_of_observed": (
            percentage(healthy_seconds, observed_seconds)
            if observed_seconds
            else None
        ),
    }


def list_processing_slo_gaps(
    checks: Sequence[tuple[datetime, str]],
    *,
    window_started_at: datetime,
    generated_at: datetime,
) -> list[dict]:
    """Return uncovered periods, newest first, from newest-first checks."""
    interval = timedelta(minutes=PROCESSING_SLO_CHECK_INTERVAL_MINUTES)
    next_checked_at = None
    gaps = []

    def append_gap(
        started_at: datetime,
        ended_at: datetime | None,
        previous_checked_at: datetime | None,
    ) -> None:
        end = ended_at or generated_at
        if started_at < end:
            gaps.append(
                {
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "previous_checked_at": previous_checked_at,
                    "reason": (
                        "stale_check" if previous_checked_at else "no_check_history"
                    ),
                    "duration_seconds": round((end - started_at).total_seconds(), 3),
                }
            )

    for checked_at, _ in checks:
        append_gap(
            max(checked_at + interval, window_started_at),
            next_checked_at,
            checked_at,
        )
        next_checked_at = checked_at

    append_gap(window_started_at, next_checked_at, None)
    return gaps
