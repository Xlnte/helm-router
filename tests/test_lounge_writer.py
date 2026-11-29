"""R2 O-5 (brief §3.5, §3.8; review C-13, N-13): lounge DB writer, spool, boot recovery.

lib.helm_lounge.LoungeWriter runs against a FAKE connection that records SQL and can raise; the
proxy glue (_lounge_writer_start, _lounge_db_put, ...) is AST-extracted from helm-proxy-v2.py into
a namespace with fakes. Nothing reaches :18790, :11434, a pool or Postgres (the env-gated round
trip lives in tests/test_lounge_db_integration.py)."""
import ast
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
from lib import helm_lounge as hl  # noqa: E402
from _proxy_paths import add_proxy_paths  # noqa: E402

_SRC = _REPO / "helm-proxy-v2.py"
_TREE = ast.parse(_SRC.read_text())
BOOT = "11111111-1111-4111-8111-111111111111"


class OperationalError(Exception):
    """Named like psycopg2's: default_is_conn_error classifies by class name."""


class FakeCursor:
    def __init__(self, conn):
        self.conn, self.rowcount = conn, 0

    def execute(self, sql, params=None):
        if self.conn.pool.down:
            raise OperationalError("server closed the connection unexpectedly")
        self.conn.pool.sql.append((sql, params))
        self.rowcount = self.conn.pool.rowcount(sql, params)


class FakeConn:
    def __init__(self, pool):
        self.pool = pool

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.pool.sql.append(("COMMIT", None))

    def rollback(self):
        self.pool.sql.append(("ROLLBACK", None))


class FakePool:
    def __init__(self, rowcount=None):
        self.down, self.sql = False, []
        self.rowcount = rowcount or (lambda sql, params: 0)

    def getconn(self):
        if self.down:
            raise OperationalError("could not connect to server: Connection refused")
        return FakeConn(self)

    def putconn(self, conn, close=False):
        pass


def _exec_values(cur, sql, rows):
    cur.execute(sql, list(rows))


def _writer(tmp_path, pool=None, events=None, alarms=None, clock=None, **kw):
    pool = pool or FakePool()
    ev = events if events is not None else []
    w = hl.LoungeWriter(boot_id=BOOT, pool_factory=lambda: pool, execute_values=_exec_values,
                        spool_path=str(tmp_path / "lounge-spool.jsonl"), log=ev.append,
                        alarm=(lambda t, k: alarms.append(k)) if alarms is not None else None,
                        mono=(lambda: clock[0]) if clock is not None else time.monotonic, **kw)
    return w, pool, ev


def _op(ticket, state, **cols):
    return {"op": "passenger", "row": {"ticket": ticket, "kind": "live", "state": state,
                                       "priority": 2, "path": "/route", **cols}}


def _upserts(pool):
    return [(s, p) for s, p in pool.sql if s.startswith("INSERT INTO helm.lounge_passengers")]


def _spool_lines(w):
    try:
        return [json.loads(x) for x in Path(w.spool_path).read_text().splitlines() if x.strip()]
    except FileNotFoundError:
        return []


# ------------------------------------------------------------------- writer core ----

def test_batch_coalesces_ops_per_ticket_into_upserts(tmp_path):
    w, pool, _ = _writer(tmp_path)
    w.tick([])                                   # boot first, so only the batch is under test
    pool.sql.clear()
    for op in (_op("a" * 32, "queued", arrived_at="2026-10-30T10:00:00+00:00", agent_id="x"),
               _op("a" * 32, "boarded", boarded_at="2026-10-30T10:00:01+00:00"),
               _op("a" * 32, "served", response_status=200),
               _op("b" * 32, "queued")):
        assert w.put(op) is True
    w.tick(w.drain())
    ups = _upserts(pool)
    rows = [dict(zip(s.split("(", 1)[1].split(")", 1)[0].split(", "), r)) for s, p in ups for r in p]
    by = {r["ticket"]: r for r in rows}
    assert len(rows) == 2 and set(by) == {"a" * 32, "b" * 32}          # one row per ticket
    assert by["a" * 32]["state"] == "served" and by["a" * 32]["response_status"] == 200
    assert by["a" * 32]["arrived_at"] and by["a" * 32]["helm_boot_id"] == BOOT
    for s, _p in ups:
        assert "ON CONFLICT (ticket) DO UPDATE SET" in s and "updated_at = now()" in s
        assert "arrived_at = EXCLUDED.arrived_at" not in s and "ticket = EXCLUDED" not in s
    assert pool.sql[-1] == ("COMMIT", None)


def test_db_down_spools_then_replays_in_order(tmp_path):
    clock = [100.0]
    w, pool, ev = _writer(tmp_path, clock=clock)
    pool.down = True
    w.put(_op("a" * 32, "queued"))
    w.put(_op("b" * 32, "queued"))
    w.tick(w.drain())
    assert [o["row"]["ticket"] for o in _spool_lines(w)] == ["a" * 32, "b" * 32]
    st = w.status()
    assert st["up"] is False and st["down_total"] == 1 and st["spool_depth"] == 2 and st["down_since"]
    down = [e for e in ev if e["event"] == "lounge_db_down"]
    assert len(down) == 1 and "OperationalError" in down[0]["error"]
    pool.down = False
    clock[0] += hl.DOWN_RETRY_S + 1
    w.put(_op("a" * 32, "served", response_status=200))
    w.tick(w.drain())
    ups = _upserts(pool)
    assert len(ups) >= 2
    first_tickets = {r[0] for r in ups[0][1]}
    assert first_tickets == {"a" * 32, "b" * 32}                         # the spool replays first
    assert any("served" in r for r in ups[-1][1])                        # then the new batch
    assert _spool_lines(w) == [] and w.status()["spool_depth"] == 0
    assert [e for e in ev if e["event"] == "lounge_db_up"][0]["spooled_ops_replayed"] == 2


def test_full_queue_drops_live_never_bags(tmp_path):
    w, _pool, ev = _writer(tmp_path, queue_max=2)
    assert w.put(_op("a" * 32, "queued")) and w.put(_op("b" * 32, "queued"))
    assert w.put(_op("c" * 32, "queued")) is False
    assert w.put(_op("d" * 32, "queued")) is False
    bag = {"op": "passenger", "durable": True,
           "row": {"ticket": "e" * 32, "kind": "bag", "state": "queued", "priority": 7, "path": "/v1/bags"}}
    assert w.put(bag) is True                                            # spooled (fsync), not dropped
    assert [o["row"]["ticket"] for o in _spool_lines(w)] == ["e" * 32]
    assert w.status()["dropped_total"] == 2
    assert len([e for e in ev if e["event"] == "lounge_queue_dropped"]) == 1   # once per minute


def test_boot_order_replay_then_recovery_attempts_once(tmp_path):
    counts = {hl.RECOVER_LIVE_SQL: 3, hl.RECOVER_BAGS_SQL: 2, hl.PARK_BAGS_SQL: 1}
    pool = FakePool(rowcount=lambda sql, p: counts.get(sql, 0))
    w, pool, ev = _writer(tmp_path, pool=pool)
    w.spool_append([_op("f" * 32, "queued", helm_boot_id="00000000-0000-4000-8000-000000000000")])
    w.tick([])
    order = [s for s, _ in pool.sql if s != "COMMIT"]
    idx = [next(i for i, s in enumerate(order) if s.startswith(k)) for k in (
        "INSERT INTO helm.lounge_passengers", hl.BOOT_INSERT_SQL, hl.RECOVER_LIVE_SQL,
        hl.RECOVER_BAGS_SQL, hl.PARK_BAGS_SQL, hl.BOOT_COUNTS_SQL)]
    assert idx == sorted(idx)                                            # replay -> boot row -> recovery
    bag_params = next(p for s, p in pool.sql if s == hl.RECOVER_BAGS_SQL)
    assert "attempts = attempts + 1" in hl.RECOVER_BAGS_SQL and bag_params == (BOOT, BOOT)
    assert next(p for s, p in pool.sql if s == hl.PARK_BAGS_SQL) == (BOOT, 3)
    rec = [e for e in ev if e["event"] == "lounge_restart_recovery"]
    assert len(rec) == 1 and rec[0]["lost_live"] == 3 and rec[0]["requeued_bags"] == 2
    assert rec[0]["parked_bags"] == 1 and rec[0]["spooled_ops_replayed"] == 1
    n = len(pool.sql)
    w.tick([])
    w.tick([_op("g" * 32, "queued")])
    assert not any(s in (hl.RECOVER_LIVE_SQL, hl.RECOVER_BAGS_SQL) for s, _ in pool.sql[n:])


def test_spool_created_mode_0600(tmp_path):
    w, _pool, _ = _writer(tmp_path)
    old = os.umask(0)
    try:
        assert w.spool_append([_op("a" * 32, "queued")])
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(w.spool_path).st_mode) == 0o600
    other = tmp_path / "pre-existing.jsonl"
    other.write_text("")
    other.chmod(0o644)
    w2, _p2, _ = _writer(tmp_path)
    w2.spool_path = str(other)
    assert w2.spool_append([_op("b" * 32, "queued")])
    assert stat.S_IMODE(other.stat().st_mode) == 0o600


def test_retention_delete_shape_and_limits(tmp_path):
    seq = {"live": [5000, 5000, 12]}

    def rc(sql, params):
        if sql == hl.RETENTION_SQL["live"]:
            return seq["live"].pop(0) if seq["live"] else 0
        if sql == hl.RETENTION_SQL["bags"]:
            return 5000                                                  # never drains: capped
        return 0
    w, pool, ev = _writer(tmp_path, pool=FakePool(rowcount=rc))
    out = w.retention(FakeConn(pool))
    live = [p for s, p in pool.sql if s == hl.RETENTION_SQL["live"]]
    bags = [p for s, p in pool.sql if s == hl.RETENTION_SQL["bags"]]
    mins = [p for s, p in pool.sql if s == hl.RETENTION_SQL["minutes"]]
    assert live == [(90,)] * 3 and bags == [(30,)] * hl.RETENTION_MAX_LOOPS and mins == [(180,)]
    assert out == {"live": 10012, "bags": 5000 * hl.RETENTION_MAX_LOOPS, "minutes": 0}
    for s in hl.RETENTION_SQL.values():
        assert "ctid IN (SELECT ctid" in s and "LIMIT 5000" in s and s.startswith("DELETE FROM helm.lounge_")
    assert "state IN ('collected','parked','expired','cancelled')" in hl.RETENTION_SQL["bags"]
    assert "kind = 'live'" in hl.RETENTION_SQL["live"]
    assert [e for e in ev if e["event"] == "lounge_retention"]


# ------------------------------------------------------------------- proxy glue -----

_GLUE = ("_lounge_raw", "_lounge_flag", "_lounge_num", "_lounge_enabled", "_lounge_db_on", "_lounge_db_put",
         "_lounge_db_alarm", "_lounge_writer_new", "_lounge_writer_start", "_lounge_db_status",
         "_lounge_db_wall", "_lounge_db_live", "_lounge_db_live_end", "_lounge_db_minute",
         "_lounge_db_embed_event", "_lounge_db_watchdog")
_GLUE_CONSTS = ("_LOUNGE_DEFAULTS", "_LOUNGE_DB_STATE", "_LOUNGE_DB_LOCK", "_LOUNGE_DB_EMBED_PATHS")


def _glue_ns(tmp_path, conf=None, importer=None):
    events, alarms = [], []
    ns = {"os": os, "time": time, "threading": threading, "uuid": __import__("uuid"), "_helm_lounge": hl,
          "_conf": dict(conf or {}), "log_line": events.append, "_events": events, "_alarms": alarms,
          "_conf_bad_value": lambda k, v, d, e: d, "_isolation_helm_version": lambda: "3.0",
          "_prio_num": lambda p, default=6: int(str(p).lstrip("P")) if p else default,
          "_priority_label": lambda p, a=None: f"P{int(str(p).lstrip('P')) if p else 6}",
          "_lounge_alarm": lambda t, k: alarms.append(k)}
    keep = [n for n in _TREE.body
            if (isinstance(n, ast.FunctionDef) and n.name in _GLUE)
            or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in _GLUE_CONSTS
                                                  for t in n.targets))]
    assert {n.name for n in keep if isinstance(n, ast.FunctionDef)} == set(_GLUE)
    add_proxy_paths(ns)  # HELM-494: names the path defaults read
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(_SRC), "exec"), ns)  # noqa: S102
    ns["_LOUNGE_DEFAULTS"]["HELM_LOUNGE_SPOOL_PATH"] = str(tmp_path / "spool.jsonl")
    ns["_LOUNGE_PG_URL"] = "postgresql://helm_lounge@127.0.0.1:5432/example_crm"
    ns["_LOUNGE_BOOT_ID"] = BOOT
    ns["_lounge_db_import"] = importer or (lambda: (_ for _ in ()).throw(AssertionError("import ran")))
    return ns


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_recovery_runs_once_on_first_enable(tmp_path):
    pool = FakePool()
    ns = _glue_ns(tmp_path, conf={"HELM_LOUNGE_DB_ENABLED": "true"},
                  importer=lambda: (lambda: pool, _exec_values))
    real_new = ns["_lounge_writer_new"]

    def fast_new(*a):
        w = real_new(*a)
        w.idle_s = 0.05
        return w
    ns["_lounge_writer_new"] = fast_new
    rec = lambda: sum(1 for s, _ in pool.sql if s == hl.RECOVER_LIVE_SQL)  # noqa: E731
    assert ns["_lounge_writer_start"]() is True
    assert _wait(lambda: rec() == 1)
    first = ns["_LOUNGE_DB_STATE"]["writer"]
    ns["_conf"]["HELM_LOUNGE_DB_ENABLED"] = "false"                     # /reload flips it off: thread exits
    assert _wait(lambda: not ns["_LOUNGE_DB_STATE"]["thread"].is_alive())
    assert ns["_lounge_writer_start"]() is False
    ns["_conf"]["HELM_LOUNGE_DB_ENABLED"] = "true"                      # ... and on again
    assert ns["_lounge_writer_start"]() is True
    assert ns["_LOUNGE_DB_STATE"]["writer"] is first and ns["_LOUNGE_DB_STATE"]["restarts_total"] == 1
    time.sleep(0.3)
    assert rec() == 1                                                    # never twice per boot
    ns["_conf"]["HELM_LOUNGE_DB_ENABLED"] = "false"
    assert _wait(lambda: not ns["_LOUNGE_DB_STATE"]["thread"].is_alive())


def test_psycopg2_import_failure_keeps_db_off_and_alarms(tmp_path):
    def broken():
        raise ImportError("No module named 'psycopg2'")
    ns = _glue_ns(tmp_path, conf={"HELM_LOUNGE_DB_ENABLED": "true"}, importer=broken)
    assert ns["_lounge_writer_start"]() is False
    assert ns["_lounge_writer_start"]() is False
    fails = [e for e in ns["_events"] if e["event"] == "lounge_db_import_failed"]
    assert fails and fails[0]["error_id"] == "HELM-LOUNGE-DB-IMPORT"
    assert ns["_alarms"] == ["helm-lounge-db-import"]                    # alarmed once
    st = ns["_lounge_db_status"]()
    assert st["import_ok"] is False and st["writer_alive"] is False and "psycopg2" in st["import_error"]
    assert ns["_LOUNGE_DB_STATE"]["writer"] is None and ns["_LOUNGE_DB_STATE"]["thread"] is None
    assert ns["_lounge_db_put"]({"op": "passenger"}) is False and st["enabled"] is True
    assert ns["_lounge_db_status"]()["not_ready_total"] == 1


def test_flag_off_makes_zero_put_nowait(tmp_path):
    # Source pin: put_nowait lives only in LoungeWriter.put; the proxy reaches the writer queue
    # only through _lounge_db_put, whose first statement is the flag check.
    proxy = _SRC.read_text()
    assert "put_nowait" not in proxy
    lib = (_REPO / "lib" / "helm_lounge.py").read_text()
    put_fn = next(n for n in ast.walk(ast.parse(lib)) if isinstance(n, ast.FunctionDef) and n.name == "put")
    assert lib.count("put_nowait(") == ast.get_source_segment(lib, put_fn).count("put_nowait(") == 1
    calls = [n for n in ast.walk(_TREE) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr in ("put", "put_nowait", "write_sync")]
    owners = {f.name for f in ast.walk(_TREE) if isinstance(f, ast.FunctionDef)
              for c in ast.walk(f) if c in calls}
    assert owners == {"_lounge_db_put", "_bags_write_sync"}, owners   # O-6: the bag submit's sync upsert
    for name in owners:
        fn = next(n for n in _TREE.body if isinstance(n, ast.FunctionDef) and n.name == name)
        first = next(s for s in fn.body if not isinstance(s, ast.Expr))
        assert ast.unparse(first.test) == "not _lounge_db_on()"
    # Behaviour: flag off (the restart state) => no put, no import, no thread.
    ns = _glue_ns(tmp_path)
    puts = []
    ns["_LOUNGE_DB_STATE"]["writer"] = type("W", (), {"put": lambda self, op: puts.append(op)})()
    payload = {"priority": 2, "agent_id": "x", "_helm_passenger": {"ticket": "a" * 32, "kind": "live",
                                                                   "arrived_mono": time.monotonic()}}
    ns["_lounge_db_live"](payload, "queued")
    ns["_lounge_db_live_end"](payload, 200, {}, "LOCAL_MID", {"provider": "ollama"})
    ns["_lounge_db_minute"]("/v1/embeddings", "x", 3, "m", "embed", True, 5)
    ns["_lounge_db_embed_event"]({"event": "embed", "status": 200})
    ns["_lounge_db_watchdog"]()
    assert puts == [] and ns["_lounge_writer_start"]() is False and ns["_events"] == []
