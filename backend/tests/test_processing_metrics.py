import unittest

from app.services.processing_metrics import optional_round, percentage


class ProcessingMetricsTests(unittest.TestCase):
    def test_percentage_handles_empty_windows_and_rounds(self):
        self.assertEqual(percentage(0, 0), 0.0)
        self.assertEqual(percentage(2, 3), 66.67)

    def test_optional_round_preserves_missing_latency(self):
        self.assertIsNone(optional_round(None))
        self.assertEqual(optional_round(1.23456), 1.235)
