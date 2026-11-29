"""Tests for /helm status command output."""

import os
import sys
import tempfile
import unittest

_tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
_tmp.close()
os.environ["HELM_DB_PATH"] = _tmp.name

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from helm_monitor import repository
from helm_monitor.models import OpenRouterUsageRecord
from helm_monitor import spend_tracker
from helm_monitor.command_handlers.helm_status import handle_helm_command


class TestHelmStatus(unittest.TestCase):

    def setUp(self):
        repository._initialized = False
        import sqlite3
        conn = sqlite3.connect(os.environ["HELM_DB_PATH"])
        for table in ("or_request_log", "or_daily_state", "or_alert_log", "or_reconciliation_log"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
        conn.close()

    def test_status_contains_required_fields(self):
        """9.7: /helm output contains all required sections."""
        # Seed some data
        # Top Spend is grouped by TODAY's UTC date (repository.get_top_spend_contributors);
        # a frozen ts only matched the day the test was written (HELM-217 test sweep).
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for agent, cost in [("vp-email", 4.77), ("president", 3.92), ("vp-linkedin", 2.11)]:
            rec = OpenRouterUsageRecord(
                ts=f"{today}T12:00:00Z",
                agent_name=agent,
                model_name="test/model",
                endpoint="/v1/chat/completions",
                cost_usd=cost,
                prompt_tokens=500,
                completion_tokens=100,
                total_tokens=600,
                web_search_enabled=(agent == "president"),
                web_search_invoked=(agent == "president"),
                web_search_requests=1 if agent == "president" else 0,
            )
            repository.insert_request_log(rec)
            spend_tracker.process_usage(rec)

        report = handle_helm_command("-42")

        # Verify required sections
        self.assertIn("HELM STATUS", report)
        self.assertIn("OR Spend Today:", report)
        self.assertIn("Next Alert:", report)
        self.assertIn("Requests:", report)
        self.assertIn("Web Search:", report)
        self.assertIn("Enabled:", report)
        self.assertIn("Invoked:", report)
        self.assertIn("Top Spend:", report)
        self.assertIn("vp-email", report)
        self.assertIn("Last Request:", report)

    def test_empty_status(self):
        """Status with no data should still render cleanly."""
        report = handle_helm_command("-42")
        self.assertIn("HELM STATUS", report)
        self.assertIn("$0.00", report)


if __name__ == "__main__":
    unittest.main()
