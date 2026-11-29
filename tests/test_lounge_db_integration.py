"""R2 O-5 env-gated integration test: LoungeWriter against a REAL Postgres, inside one transaction
that is always rolled back (DDL is transactional; nothing persists).

SKIPPED unless HELM_LOUNGE_TEST_PG_URL (or the brief's name HELM_TEST_PG_URL) is set. The
controller runs it at C-1 (brief §7), e.g. as the operator:
    HELM_LOUNGE_TEST_PG_URL="$DATABASE_URL" python3 -m pytest -q tests/test_lounge_db_integration.py
The DSN is never printed. If helm.lounge_passengers does not exist yet, sql/003_lounge.sql is run
inside the same transaction first. Note: recovery UPDATEs other boots' open rows inside the
transaction (rolled back), so run it when no writer is mid-batch."""
import os
import sys
import uuid
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
from lib import helm_lounge as hl  # noqa: E402

_URL = os.environ.get("HELM_LOUNGE_TEST_PG_URL") or os.environ.get("HELM_TEST_PG_URL")


@pytest.mark.skipif(not _URL, reason="HELM_LOUNGE_TEST_PG_URL not set (controller-run integration test)")
def test_round_trip_in_rolled_back_txn(tmp_path):
    psycopg2 = pytest.importorskip("psycopg2")
    import psycopg2.extras  # noqa: F401

    conn = psycopg2.connect(_URL)
    conn.autocommit = False

    class OneTxnConn:          # the writer's commit is a no-op; everything is rolled back at the end
        def cursor(self):
            return conn.cursor()

        def commit(self):
            pass

        def rollback(self):
            raise AssertionError("writer hit a database error inside the test transaction")

    class OnePool:
        def getconn(self):
            return OneTxnConn()

        def putconn(self, c, close=False):
            pass

    try:
        cur = conn.cursor()
        cur.execute("select to_regclass('helm.lounge_passengers')")
        if cur.fetchone()[0] is None:
            cur.execute((_REPO / "sql" / "003_lounge.sql").read_text())
        boot = str(uuid.uuid4())
        events = []
        w = hl.LoungeWriter(boot_id=boot, pool_factory=OnePool, execute_values=psycopg2.extras.execute_values,
                            spool_path=str(tmp_path / "spool.jsonl"), log=events.append, version="test")
        w.tick([])                                                     # boot row + recovery
        t_live, t_bag = uuid.uuid4().hex, uuid.uuid4().hex
        w.tick([{"op": "passenger", "row": {"ticket": t_live, "kind": "live", "state": "queued", "priority": 3,
                                            "path": "/route", "agent_id": "helm-r2-itest",
                                            "arrived_at": "2026-10-30T10:00:00+00:00"}},
                {"op": "passenger", "row": {"ticket": t_live, "kind": "live", "state": "served", "priority": 3,
                                            "path": "/route", "response_status": 200}},
                {"op": "passenger", "row": {"ticket": t_bag, "kind": "bag", "state": "queued", "priority": 7,
                                            "path": "/v1/bags", "agent_id": "helm-r2-itest",
                                            "request": {"prompt": "Say OK."}, "idempotency_key": "k1"}},
                {"op": "minute", "key": ["2026-10-30T10:00:00+00:00", "P3", "embed", "m", "a"],
                 "vals": {"arrived": 5, "served": 5, "left_count": 0, "wait_ms_sum": 50, "wait_ms_max": 20}}])
        w.tick([{"op": "minute", "key": ["2026-10-30T10:00:00+00:00", "P3", "embed", "m", "a"],
                 "vals": {"arrived": 3, "served": 3, "left_count": 0, "wait_ms_sum": 9, "wait_ms_max": 5}}])
        cur.execute("select state, response_status, helm_boot_id::text, lounge from helm.lounge_passengers "
                    "where ticket = %s", (t_live,))
        assert cur.fetchone() == ("served", 200, boot, "P3")
        cur.execute("select request->>'prompt', idempotency_key from helm.lounge_passengers where ticket = %s",
                    (t_bag,))
        assert cur.fetchone() == ("Say OK.", "k1")
        cur.execute("select arrived, wait_ms_max from helm.lounge_minutes where lounge = 'P3' and model = 'm' "
                    "and agent_id = 'a' and minute = '2026-10-30T10:00:00+00:00'")
        assert cur.fetchone() == (5, 20)                                # GREATEST: a replay never double counts
        cur.execute("select count(*) from helm.lounge_boots where boot_id = %s", (boot,))
        assert cur.fetchone()[0] == 1
        assert w.status()["up"] is True and [e for e in events if e["event"] == "lounge_restart_recovery"]
    finally:
        conn.rollback()
        conn.close()
