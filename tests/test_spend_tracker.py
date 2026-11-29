"""Tests for spend_tracker threshold detection."""

import os
import sys
import tempfile
import unittest

# Point DB to a temp file for testing
_tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
_tmp.close()
os.environ["HELM_DB_PATH"] = _tmp.name

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from helm_monitor.models import OpenRouterUsageRecord
from helm_monitor import repository, spend_tracker


def _make_record(cost: float, agent: str = "test-agent") -> OpenRouterUsageRecord:
    return OpenRouterUsageRecord(
        ts="2026-04-16T12:00:00Z",
        agent_name=agent,
        model_name="test/model",
        endpoint="/v1/chat/completions",
        cost_usd=cost,
        cost_source="response",
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
    )


class TestSpendTracker(unittest.TestCase):

    def setUp(self):
        # Reset DB for each test
        repository._initialized = False
        import sqlite3
        conn = sqlite3.connect(os.environ["HELM_DB_PATH"])
        for table in ("or_request_log", "or_daily_state", "or_alert_log", "or_reconciliation_log"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
        conn.close()

    def test_single_threshold_crossing(self):
        """9.1: Initial spend $4.90, request $0.25 → one alert for $5."""
        # Seed initial spend
        rec1 = _make_record(4.90)
        repository.insert_request_log(rec1)
        events1 = spend_tracker.process_usage(rec1)
        # $4.90 < $5, no alert yet
        self.assertEqual(len(events1), 0)

        # Push over $5
        rec2 = _make_record(0.25)
        repository.insert_request_log(rec2)
        events2 = spend_tracker.process_usage(rec2)
        self.assertEqual(len(events2), 1)
        self.assertAlmostEqual(events2[0].threshold_usd, 5.0)

    def test_multi_threshold_crossing(self):
        """9.2: Initial spend $4.80, request $5.50 → two alerts ($5 and $10)."""
        rec1 = _make_record(4.80)
        repository.insert_request_log(rec1)
        spend_tracker.process_usage(rec1)

        rec2 = _make_record(5.50)
        repository.insert_request_log(rec2)
        events = spend_tracker.process_usage(rec2)
        self.assertEqual(len(events), 2)
        self.assertAlmostEqual(events[0].threshold_usd, 5.0)
        self.assertAlmostEqual(events[1].threshold_usd, 10.0)

    def test_no_alert_below_threshold(self):
        """Spend below $5 should not trigger any alert."""
        rec = _make_record(3.00)
        repository.insert_request_log(rec)
        events = spend_tracker.process_usage(rec)
        self.assertEqual(len(events), 0)

    def test_state_accumulates(self):
        """Multiple requests accumulate correctly."""
        for cost in [1.0, 1.5, 1.0]:
            rec = _make_record(cost)
            repository.insert_request_log(rec)
            spend_tracker.process_usage(rec)

        state = repository.get_today_state()
        self.assertAlmostEqual(state.total_spend_usd, 3.5)
        self.assertEqual(state.total_requests, 3)


class TestDayBoundary(unittest.TestCase):
    """9.8: Day boundary — new day starts fresh."""

    def setUp(self):
        repository._initialized = False
        import sqlite3
        conn = sqlite3.connect(os.environ["HELM_DB_PATH"])
        for table in ("or_request_log", "or_daily_state", "or_alert_log", "or_reconciliation_log"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
        conn.close()

    def test_fresh_day_state(self):
        """First request of a new day initializes at $0 / next_alert=$5."""
        state = repository.get_today_state()
        self.assertAlmostEqual(state.total_spend_usd, 0.0)
        self.assertAlmostEqual(state.next_alert_usd, 5.0)
        self.assertEqual(state.total_requests, 0)


if __name__ == "__main__":
    unittest.main()
