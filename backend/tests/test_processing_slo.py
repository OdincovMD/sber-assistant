import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.services.processing_slo import (
    DEFAULT_SLO_THRESHOLDS,
    ProcessingSLOThresholds,
    build_processing_slo_message,
    evaluate_processing_slo,
    get_processing_slo_thresholds,
    list_processing_slo_gaps,
)


class ProcessingSLOTests(unittest.TestCase):
    def metrics(self, **overrides):
        values = {
            "completed_transactions": 10,
            "rejected_transactions": 0,
            "terminal_failed_transactions": 0,
            "queue_publish_failures": 0,
            "failure_events": 0,
            "completion_rate_percent": 100.0,
            "p95_processing_seconds": 2.5,
        }
        values.update(overrides)
        return values

    def test_healthy_metrics_have_no_violations(self):
        result = evaluate_processing_slo(
            self.metrics(),
            DEFAULT_SLO_THRESHOLDS,
        )

        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["sample_size"], 10)
        self.assertTrue(result["sample_qualified"])
        self.assertEqual(result["violations"], [])

    def test_terminal_and_queue_failures_are_critical(self):
        result = evaluate_processing_slo(
            self.metrics(
                terminal_failed_transactions=1,
                queue_publish_failures=2,
                completion_rate_percent=90.91,
            ),
            DEFAULT_SLO_THRESHOLDS,
        )

        self.assertEqual(result["status"], "critical")
        self.assertEqual(
            {item["metric"] for item in result["violations"]},
            {
                "terminal_failed_transactions",
                "queue_publish_failures",
                "completion_rate_percent",
            },
        )

    def test_rate_waits_for_minimum_sample_and_latency_degrades(self):
        thresholds = ProcessingSLOThresholds(
            minimum_finalized_transactions=20,
        )
        low_sample = evaluate_processing_slo(
            self.metrics(completion_rate_percent=50.0),
            thresholds,
        )
        slow = evaluate_processing_slo(
            self.metrics(p95_processing_seconds=45.0),
            thresholds,
        )

        self.assertEqual(low_sample["status"], "healthy")
        self.assertFalse(low_sample["sample_qualified"])
        self.assertEqual(slow["status"], "degraded")

    def test_invalid_environment_values_fall_back(self):
        with patch.dict(
            os.environ,
            {
                "PROCESSING_SLO_WINDOW_HOURS": "0",
                "PROCESSING_SLO_MIN_COMPLETION_RATE_PERCENT": "101",
                "PROCESSING_SLO_MAX_P95_SECONDS": "nan",
            },
            clear=True,
        ):
            thresholds = get_processing_slo_thresholds()

        self.assertEqual(thresholds, DEFAULT_SLO_THRESHOLDS)

    def test_alert_message_contains_only_aggregate_context(self):
        evaluation = evaluate_processing_slo(
            self.metrics(queue_publish_failures=1),
            DEFAULT_SLO_THRESHOLDS,
        )
        message = build_processing_slo_message(
            evaluation,
            window_hours=24,
        )

        self.assertIn("SLO ОБРАБОТКИ: CRITICAL", message)
        self.assertIn("Сбои публикации в очередь: 1", message)
        self.assertIn("GET /api/transactions/slo", message)

    def test_exact_cadence_creates_no_gap_between_checks(self):
        start = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        first_check = start + timedelta(minutes=5)
        second_check = first_check + timedelta(minutes=15)
        gaps = list_processing_slo_gaps(
            [(second_check, "critical"), (first_check, "healthy")],
            window_started_at=start,
            generated_at=second_check + timedelta(minutes=15),
        )

        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["started_at"], start)
        self.assertEqual(gaps[0]["ended_at"], first_check)
        self.assertEqual(gaps[0]["reason"], "no_check_history")
        self.assertEqual(gaps[0]["duration_seconds"], 300)


if __name__ == "__main__":
    unittest.main()
