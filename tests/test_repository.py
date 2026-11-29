"""Tests for repository DB operations."""

import os
import sys
import tempfile
import unittest

_tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
_tmp.close()
os.environ["HELM_DB_PATH"] = _tmp.name

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from helm_monitor import repository
from helm_monitor.models import OpenRouterUsageRecord, DailyState
from datetime import datetime, timezone

# get_last_request/get_top_spend_contributors filter on TODAY's UTC date; a frozen ts only
# matched the day the test was written (HELM-217 test sweep, 20261011).
_TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")


class TestRepository(unittest.TestCase):

    def setUp(self):
        repository._initialized = False
        import sqlite3
        conn = sqlite3.connect(os.environ["HELM_DB_PATH"])
        for table in ("or_request_log", "or_daily_state", "or_alert_log", "or_reconciliation_log"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
        conn.close()

    def test_init_creates_tables(self):
        repository.init_db()
        import sqlite3
        conn = sqlite3.connect(os.environ["HELM_DB_PATH"])
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        conn.close()
        self.assertIn("or_request_log", tables)
        self.assertIn("or_daily_state", tables)
        self.assertIn("or_alert_log", tables)
        self.assertIn("or_reconciliation_log", tables)

    def test_insert_and_retrieve(self):
        rec = OpenRouterUsageRecord(
            ts=f"{_TODAY}T12:00:00Z",
            agent_name="test-agent",
            model_name="test/model",
            endpoint="/v1/chat/completions",
            cost_usd=1.50,
            prompt_tokens=500,
            completion_tokens=100,
            total_tokens=600,
        )
        row_id = repository.insert_request_log(rec)
        self.assertGreater(row_id, 0)

        last = repository.get_last_request()
        self.assertIsNotNone(last)
        self.assertEqual(last["agent_name"], "test-agent")
        self.assertAlmostEqual(last["cost_usd"], 1.50)

    def test_top_contributors(self):
        for agent, cost in [("a", 5.0), ("b", 3.0), ("c", 1.0), ("a", 2.0)]:
            rec = OpenRouterUsageRecord(
                ts=f"{_TODAY}T12:00:00Z",
                agent_name=agent,
                model_name="m",
                endpoint="e",
                cost_usd=cost,
            )
            repository.insert_request_log(rec)

        top = repository.get_top_spend_contributors(limit=2)
        self.assertEqual(len(top), 2)
        self.assertEqual(top[0][0], "a")
        self.assertAlmostEqual(top[0][1], 7.0)

    def test_alert_log(self):
        rec = OpenRouterUsageRecord(
            ts=f"{_TODAY}T12:00:00Z", agent_name="t", model_name="m", endpoint="e",
        )
        rid = repository.insert_request_log(rec)
        repository.insert_alert_log(5.0, 5.38, rid, "msg123")
        # No crash = pass

    def test_credits_remaining(self):
        repository.get_today_state()  # ensure row exists
        repository.update_credits_remaining(142.11)
        state = repository.get_today_state()
        self.assertAlmostEqual(state.credits_remaining_usd, 142.11)


if __name__ == "__main__":
    unittest.main()
