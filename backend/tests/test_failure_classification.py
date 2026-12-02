import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from app.services.failure_classification import mark_transaction_failed


class FailureClassificationTests(unittest.TestCase):
    def test_mark_failed_persists_machine_readable_retry_policy(self):
        notified_at = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)
        failed_at = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        transaction = SimpleNamespace(
            failure_notified_at=notified_at,
            next_retry_at=notified_at,
        )

        mark_transaction_failed(
            transaction,
            code="worker_error",
            retryable=True,
            error="Background processing failed: RuntimeError",
            failed_at=failed_at,
        )

        self.assertEqual(transaction.processing_status, "failed")
        self.assertEqual(transaction.failure_code, "worker_error")
        self.assertTrue(transaction.failure_retryable)
        self.assertEqual(transaction.processed_at, failed_at)
        self.assertIsNone(transaction.failure_notified_at)
        self.assertIsNone(transaction.next_retry_at)
