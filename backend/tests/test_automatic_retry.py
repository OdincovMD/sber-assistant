import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from app.services.automatic_retry import (
    get_retry_delay_seconds,
    schedule_next_automatic_retry,
)


class AutomaticRetryTests(unittest.TestCase):
    def test_backoff_doubles_and_respects_cap(self):
        self.assertEqual(
            [
                get_retry_delay_seconds(
                    attempt,
                    base_seconds=60,
                    max_seconds=180,
                )
                for attempt in range(4)
            ],
            [60, 120, 180, 180],
        )

    def test_schedule_stops_after_configured_attempts(self):
        failed_at = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        transaction = SimpleNamespace(
            failure_retryable=True,
            automatic_retry_attempts=2,
            next_retry_at=None,
        )

        scheduled = schedule_next_automatic_retry(
            transaction,
            failed_at=failed_at,
            max_attempts=3,
            base_seconds=60,
            max_seconds=900,
        )
        self.assertEqual(scheduled, failed_at + timedelta(seconds=240))

        transaction.automatic_retry_attempts = 3
        self.assertIsNone(
            schedule_next_automatic_retry(
                transaction,
                failed_at=failed_at,
                max_attempts=3,
            )
        )
        self.assertIsNone(transaction.next_retry_at)

    def test_invalid_environment_values_fall_back_safely(self):
        with patch.dict(
            os.environ,
            {
                "AUTOMATIC_RETRY_MAX_ATTEMPTS": "invalid",
                "AUTOMATIC_RETRY_BASE_SECONDS": "0",
            },
        ):
            from app.services.automatic_retry import _positive_int

            self.assertEqual(_positive_int("AUTOMATIC_RETRY_MAX_ATTEMPTS", 3), 3)
            self.assertEqual(_positive_int("AUTOMATIC_RETRY_BASE_SECONDS", 60), 60)
