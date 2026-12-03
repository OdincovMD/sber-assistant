import unittest
from datetime import datetime, timezone

from app.services.processing_events import _json_safe, _normalize_detail


class ProcessingEventTests(unittest.TestCase):
    def test_detail_is_normalized_and_bounded(self):
        detail = _normalize_detail("  Redis\n\n" + "x" * 700)

        self.assertEqual(len(detail), 500)
        self.assertTrue(detail.startswith("Redis x"))
        self.assertTrue(detail.endswith("…"))
        self.assertNotIn("\n", detail)

    def test_context_converts_datetimes_recursively(self):
        moment = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)

        self.assertEqual(
            _json_safe({"next_retry_at": moment, "attempts": [1, 2]}),
            {
                "next_retry_at": "2026-12-03T10:00:00+00:00",
                "attempts": [1, 2],
            },
        )
