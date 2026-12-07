import json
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
    notification_decision,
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

    def test_notifications_are_deduplicated_and_repeated_after_cooldown(self):
        now = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
        incident = evaluate_processing_slo(
            self.metrics(terminal_failed_transactions=1),
            DEFAULT_SLO_THRESHOLDS,
        )
        notify, recovered, state = notification_decision(
            None,
            incident,
            now=now,
            cooldown_minutes=60,
        )
        duplicate, _, duplicate_state = notification_decision(
            state,
            incident,
            now=now + timedelta(minutes=30),
            cooldown_minutes=60,
        )
        reminder, _, _ = notification_decision(
            duplicate_state,
            incident,
            now=now + timedelta(minutes=61),
            cooldown_minutes=60,
        )

        self.assertTrue(notify)
        self.assertFalse(recovered)
        self.assertFalse(duplicate)
        self.assertTrue(reminder)

    def test_recovery_is_notified_once(self):
        now = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
        incident = evaluate_processing_slo(
            self.metrics(terminal_failed_transactions=1),
            DEFAULT_SLO_THRESHOLDS,
        )
        healthy = evaluate_processing_slo(
            self.metrics(),
            DEFAULT_SLO_THRESHOLDS,
        )
        _, _, incident_state = notification_decision(
            None,
            incident,
            now=now,
            cooldown_minutes=60,
        )
        notify, recovered, healthy_state = notification_decision(
            incident_state,
            healthy,
            now=now + timedelta(minutes=5),
            cooldown_minutes=60,
        )
        duplicate, _, _ = notification_decision(
            healthy_state,
            healthy,
            now=now + timedelta(minutes=10),
            cooldown_minutes=60,
        )

        self.assertTrue(notify)
        self.assertTrue(recovered)
        self.assertFalse(duplicate)
        self.assertEqual(json.loads(healthy_state)["status"], "healthy")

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


if __name__ == "__main__":
    unittest.main()
