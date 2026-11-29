"""TDD suite for ingest.py batch resilience (HELM-121).

The bug class: ingest.py batches parsed route.jsonl events and inserts each
batch with ONE execute_values call in a single transaction. A single row with
a value Postgres rejects (wrong type for an integer column, malformed ts,
bad jsonb) aborted the whole batch, rolled back the transaction, and left the
byte offset stuck ; the timer then re-attempted the SAME bad line forever,
silently losing all telemetry behind it. prio() already patched ONE instance
of this class (the production "P2" InvalidTextRepresentation incident); this
suite pins the GENERAL fix: bulk insert per batch, per-row savepoint fallback
on failure, log+skip rows Postgres still rejects, always advance the offset.

No real DB: ingest.psycopg2 is monkeypatched with a fake that emulates the
Postgres behaviors that matter here ; column type validation (integer /
timestamptz / jsonb), statement-level abort of a bad execute_values, savepoint
rollback, and the "current transaction is aborted" state that follows an
error until a rollback. This is ingest/parsing logic; the fake is the
contract, the live service run is the integration check.
"""
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ingest  # noqa: E402


# ------------------------------------------------------------------ fake PG


class FakePGError(Exception):
    pass


class InvalidTextRepresentation(FakePGError):
    pgcode = "22P02"


class NotNullViolation(FakePGError):
    pgcode = "23502"
    diag = types.SimpleNamespace(column_name="ts")


class NumericValueOutOfRange(FakePGError):
    pgcode = "22003"


class InFailedSqlTransaction(FakePGError):
    pass


INT4_MAX = 2 ** 31 - 1
INT8_MAX = 2 ** 63 - 1


def _chk_int(v, limit=INT4_MAX):
    """Emulate PG integer-column input: None, int, or digit-string only.
    psycopg2 adapts bools as true/false and floats as '12.0' ; both are
    invalid input syntax for type integer, exactly the production failure."""
    if v is None:
        return
    if isinstance(v, bool) or isinstance(v, float):
        raise InvalidTextRepresentation(f"invalid input syntax for type integer: {v!r}")
    if isinstance(v, int):
        if abs(v) > limit:
            raise NumericValueOutOfRange(f"integer out of range: {v}")
        return
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return
    raise InvalidTextRepresentation(f"invalid input syntax for type integer: {v!r}")


def _chk_numeric(v):
    if v is None or isinstance(v, (int, float)) and not isinstance(v, bool):
        return
    try:
        float(v)
    except (TypeError, ValueError):
        raise InvalidTextRepresentation(f"invalid input syntax for type numeric: {v!r}")


def _chk_ts(v):
    if v is None:
        raise NotNullViolation("null value in column ts")
    if not (isinstance(v, str) and len(v) >= 10 and v[:4].isdigit() and v[4] == "-"):
        raise InvalidTextRepresentation(f"invalid input syntax for type timestamptz: {v!r}")


def _chk_jsonb(v):
    try:
        json.loads(v)
    except (TypeError, ValueError):
        raise InvalidTextRepresentation(f"invalid input syntax for type json: {v!r}")


def _validate_route(row):
    assert len(row) == 14, row
    _chk_ts(row[0])
    for i in (6, 7, 10, 11):  # priority, status, tokens_prompt, tokens_completion
        _chk_int(row[i])
    _chk_numeric(row[9])  # latency_ms
    _chk_jsonb(row[13])


def _validate_pressure(row):
    assert len(row) == 5, row
    _chk_ts(row[0])
    _chk_int(row[3])  # inflight
    _chk_jsonb(row[4])


def _validate_eviction(row):
    assert len(row) == 7, row
    _chk_ts(row[0])
    _chk_int(row[2], limit=INT8_MAX)  # bytes_freed bigint
    _chk_jsonb(row[6])


def _validate_bench_run(row):
    # HELM-114: (ts,run_id,bench_key,mode,exit_code,wall_seconds,isolation_verified,
    #            blocked_total,exempt_total,raw)
    assert len(row) == 10, row
    _chk_ts(row[0])
    if row[1] is None:
        raise NotNullViolation("null value in column run_id")
    for i in (4, 5):
        _chk_int(row[i])
    for i in (7, 8):
        _chk_int(row[i], limit=INT8_MAX)
    _chk_jsonb(row[9])


def _validate_bench_run_model(row):
    # HELM-114: (run_pk, model, first_ts, last_ts, samples, provenance)
    assert len(row) == 6, row
    _chk_int(row[0], limit=INT8_MAX)
    if row[1] is None:
        raise NotNullViolation("null value in column model")
    _chk_int(row[4])


VALIDATORS = {
    "helm.route_events": _validate_route,
    "helm.pressure_samples": _validate_pressure,
    "helm.eviction_events": _validate_eviction,
    "helm.bench_runs": _validate_bench_run,
    "helm.bench_run_models": _validate_bench_run_model,
}


class FakeConn:
    def __init__(self):
        self.autocommit = None
        self.in_error = False
        self.ops = []            # pending ("row", table, tuple) / ("offset", n)
        self.savepoints = {}     # name -> len(self.ops) at SAVEPOINT time
        self.committed = {t: [] for t in VALIDATORS}
        self.state = {}          # committed helm.ingest_state: source -> byte_offset
        self.closed = False
        self.execute_values_calls = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        if self.in_error:
            raise InFailedSqlTransaction("current transaction is aborted")
        self.deletes = getattr(self, "deletes", [])
        for op in self.ops:
            if op[0] == "row":
                self.committed[op[1]].append(op[2])
            elif op[0] == "delete":
                self.deletes.append(op)
            elif op[0] == "state_add":
                self.state[op[1]] = self.state.get(op[1], 0) + op[2]
            else:
                self.state[op[1]] = op[2]
        self.ops = []

    @property
    def committed_offset(self):
        return self.state.get("route.jsonl")

    @committed_offset.setter
    def committed_offset(self, value):
        self.state["route.jsonl"] = value

    def rollback(self):
        self.ops = []
        self.in_error = False

    def close(self):
        self.closed = True


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _table_of(self, sql):
        for t in VALIDATORS:
            if f"INSERT INTO {t} " in sql or f"INSERT INTO {t}(" in sql:
                return t
        return None

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        up = s.upper()
        if self.conn.in_error and not up.startswith("ROLLBACK"):
            raise InFailedSqlTransaction("current transaction is aborted, "
                                         "commands ignored until end of transaction block")
        if up.startswith("SELECT PG_TRY_ADVISORY_LOCK") or up.startswith("SELECT EXISTS"):
            self._row = (True,)
            return
        if up.startswith("SET LOCAL") or "LIMIT 0" in up:
            return
        if up.startswith("SELECT BYTE_OFFSET"):
            off = self.conn.state.get(params[0])
            self._row = None if off is None else (off,)
            return
        if up.startswith("SAVEPOINT"):
            self.conn.savepoints[s.split()[1]] = len(self.conn.ops)
            return
        if up.startswith("RELEASE"):
            self.conn.savepoints.pop(s.split()[-1], None)
            return
        if up.startswith("ROLLBACK TO SAVEPOINT"):
            mark = self.conn.savepoints.get(s.split()[-1])
            if mark is None:
                raise FakePGError(f"savepoint does not exist: {s}")
            del self.conn.ops[mark:]
            self.conn.in_error = False
            return
        if up.startswith("ROLLBACK"):
            self.conn.rollback()
            return
        if "INSERT INTO helm.ingest_state" in s:
            kind = "state_add" if "+EXCLUDED" in s.replace(" ", "").upper() else "state_set"
            self.conn.ops.append((kind, params[0], params[1]))
            return
        # HELM-114 bench_runs fan-out + trim (test-only emulation, minimal):
        if up.startswith("SELECT ID FROM HELM.BENCH_RUNS WHERE RUN_ID"):
            rows = [op[2] for op in self.conn.ops if op[0] == "row" and op[1] == "helm.bench_runs"]
            rows += self.conn.committed["helm.bench_runs"]
            idx = next((i + 1 for i, r in enumerate(rows) if r[1] == params[0]), None)
            self._row = None if idx is None else (idx,)
            return
        if up.startswith("DELETE FROM HELM.BENCH_RUN_MODELS") or up.startswith("DELETE FROM HELM.BENCH_RUNS"):
            self.conn.ops.append(("delete", s, params))
            return
        table = self._table_of(s)
        if table is not None:  # single-row fallback INSERT
            try:
                VALIDATORS[table](tuple(params))
            except FakePGError:
                self.conn.in_error = True
                raise
            self.conn.ops.append(("row", table, tuple(params)))
            return
        raise AssertionError(f"fake cursor got unexpected SQL: {s[:120]}")

    def fetchone(self):
        return self._row

    def close(self):
        pass


def fake_execute_values(cur, sql, rows, template=None):
    """Statement-level semantics: if ANY row is bad the whole statement fails
    and nothing from it lands (that is the fragility under test)."""
    cur.conn.execute_values_calls += 1
    table = cur._table_of(" ".join(sql.split()))
    try:
        for r in rows:
            VALIDATORS[table](tuple(r))
    except FakePGError:
        cur.conn.in_error = True
        raise
    for r in rows:
        cur.conn.ops.append(("row", table, tuple(r)))


# ----------------------------------------------------------------- fixtures


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Wire ingest to a tmp jsonl + fake psycopg2; returns (write_lines, conn)."""
    conn = FakeConn()
    log = tmp_path / "route.jsonl"
    fake_pg = types.SimpleNamespace(
        connect=lambda dsn, **kwargs: conn,
        extras=types.SimpleNamespace(execute_values=fake_execute_values),
    )
    monkeypatch.setattr(ingest, "psycopg2", fake_pg)
    monkeypatch.setattr(ingest, "preflight", lambda cur: None)
    monkeypatch.setattr(ingest, "LOG", str(log))
    monkeypatch.setenv("POSTGRES_URL", "postgresql://fake/fake")

    def write_lines(*events):
        with open(log, "a") as f:
            for e in events:
                f.write((e if isinstance(e, str) else json.dumps(e)) + "\n")
        return log.stat().st_size

    return write_lines, conn


def route(ts="2026-08-28T00:00:00Z", **kw):
    e = {"ts": ts, "event": "route", "classification": "triage", "tier": "LOCAL_TINY",
         "model": "huihui-e2b-16k", "agent_id": "test-agent", "priority": 2,
         "status": 200, "latency_ms": 123.4, "tokens_prompt": 10,
         "tokens_completion": 20, "client": "10.0.0.1"}
    e.update(kw)
    return e


# ------------------------------------------------- HELM-121: batch resilience


def test_one_bad_row_does_not_block_batch_or_offset(env, capsys):
    """THE bug: 3 good rows + 1 with an unparseable ts. All 3 good rows must
    land and the offset must advance past the bad line (previously: whole
    batch aborted, offset stuck, same line retried forever)."""
    write, conn = env
    size = write(route(agent_id="a1"),
                 route(ts="banana", agent_id="bad"),
                 route(agent_id="a2"),
                 route(agent_id="a3"))
    ingest.ingest()
    agents = [r[5] for r in conn.committed["helm.route_events"]]
    assert agents == ["a1", "a2", "a3"]
    assert conn.committed_offset == size


def test_skipped_row_logging_is_bounded_without_raw_json(env, capsys):
    write, conn = env
    write(route(), route(ts="banana", agent_id="the-bad-one"), route())
    ingest.ingest()
    err = capsys.readouterr().err
    assert "the-bad-one" not in err
    assert "helm.route_events" in err and "22P02" in err


def test_every_row_bad_still_advances_offset(env):
    """Even a batch of ONLY bad rows must not stall ingest."""
    write, conn = env
    size = write(route(ts="banana"), route(ts="also-not-a-date"))
    ingest.ingest()
    assert conn.committed["helm.route_events"] == []
    assert conn.committed_offset == size


def test_good_batch_uses_single_bulk_insert(env):
    """Fast path preserved: an all-good batch is ONE execute_values call,
    not row-by-row."""
    write, conn = env
    write(route(), route(), route())
    ingest.ingest()
    assert conn.execute_values_calls == 1
    assert len(conn.committed["helm.route_events"]) == 3


def test_bad_eviction_does_not_block_routes_pressures_or_offset(env, capsys):
    """Cross-batch isolation: a poison eviction row must not take down the
    route/pressure batches or the offset update that follows it."""
    write, conn = env
    size = write(route(agent_id="r1"),
                 {"ts": "2026-08-28T00:00:01Z", "event": "helm_pressure",
                  "state": "green", "running": 2},
                 {"ts": "2026-08-28T00:00:02Z", "event": "eviction",
                  "victim_model": "x", "bytes_freed": "lots", "reason": "test"},
                 route(agent_id="r2"))
    ingest.ingest()
    assert [r[5] for r in conn.committed["helm.route_events"]] == ["r1", "r2"]
    assert len(conn.committed["helm.pressure_samples"]) == 1
    assert conn.committed["helm.eviction_events"] == []
    assert conn.committed_offset == size
    assert "helm.eviction_events" in capsys.readouterr().err


def test_good_pressure_and_eviction_rows_still_land(env):
    write, conn = env
    write({"ts": "2026-08-28T00:00:01Z", "event": "helm_pressure",
           "state": "red", "running": 5},
          {"ts": "2026-08-28T00:00:02Z", "event": "eviction",
           "victim_model": "gemma", "bytes_freed": 15000000000, "reason": "pressure",
           "drained": True, "for_model": "qwen"})
    ingest.ingest()
    assert conn.committed["helm.pressure_samples"][0][1] == "red"
    assert conn.committed["helm.eviction_events"][0][1] == "gemma"


# ----------------------------------- original "P2" incident, at ingest level


def test_original_p2_incident_string_priority_lands_as_int(env):
    """Regression for the production incident prio() was written for: a
    priority arriving as "P2" must land as integer 2 ; and must never abort
    the batch."""
    write, conn = env
    write(route(priority="P2", agent_id="p2-agent"), route(priority=3))
    ingest.ingest()
    prios = {r[5]: r[6] for r in conn.committed["helm.route_events"]}
    assert prios["p2-agent"] == 2
    assert prios["test-agent"] == 3


def test_unmappable_priority_degrades_to_null_row_still_lands(env):
    write, conn = env
    write(route(priority="urgent-please"))
    ingest.ingest()
    assert conn.committed["helm.route_events"][0][6] is None


# ------------------------------- defensive coercion of raw integer columns


def test_garbage_tokens_coerced_to_null_row_still_lands(env):
    """tokens_prompt/tokens_completion had NO coercion ; a string value was
    handed straight to an integer column (same class as the P2 incident).
    Garbage degrades to NULL (original survives in raw jsonb); numeric
    strings and floats coerce."""
    write, conn = env
    write(route(tokens_prompt="a lot", tokens_completion="12", agent_id="t1"),
          route(tokens_prompt=7.0, tokens_completion=None, agent_id="t2"))
    ingest.ingest()
    rows = {r[5]: r for r in conn.committed["helm.route_events"]}
    assert rows["t1"][10] is None and rows["t1"][11] == 12
    assert rows["t2"][10] == 7 and rows["t2"][11] is None


def test_garbage_status_coerced_to_null_row_still_lands(env):
    write, conn = env
    write(route(status="ok"))
    ingest.ingest()
    assert conn.committed["helm.route_events"][0][7] is None


def test_out_of_range_tokens_do_not_abort_batch(env):
    write, conn = env
    size = write(route(tokens_prompt=10 ** 12, agent_id="big"), route(agent_id="ok"))
    ingest.ingest()
    agents = [r[5] for r in conn.committed["helm.route_events"]]
    assert "ok" in agents
    assert conn.committed_offset == size


# --------------------------------------------------- existing behavior pins


def test_prio_existing_behavior_unchanged():
    assert ingest.prio(2) == 2
    assert ingest.prio("3") == 3
    assert ingest.prio("P2") == 2
    assert ingest.prio(" p4 ") == 4
    assert ingest.prio(None) is None
    assert ingest.prio(True) is None
    assert ingest.prio("urgent") is None


def test_num_existing_behavior_unchanged():
    assert ingest.num("12.5") == 12.5
    assert ingest.num(3) == 3.0
    assert ingest.num("nope") is None
    assert ingest.num(None) is None


def test_unparseable_and_blank_lines_still_skipped(env):
    write, conn = env
    size = write("this is not json", "", route(agent_id="ok"),
                 json.dumps({"event": "route"}))  # no ts -> skipped pre-insert
    ingest.ingest()
    assert [r[5] for r in conn.committed["helm.route_events"]] == ["ok"]
    assert conn.committed_offset == size


# ------------------------------------------------- HELM-114: helm_isolation_run rail


def _isolation_run(**kw):
    e = {"ts": "2026-09-05T23:00:00Z", "event": "helm_isolation_run", "run_id": "bench-0042",
         "bench": "full-v4", "mode": "TESTING", "exit_code": 0, "wall_seconds": 4821,
         "isolation_verified": False, "blocked_total": 481233, "exempt_total": 4118,
         "models_declared": ["declared:1"],
         "models_observed": [{"model": "gnremy/qwen3.5-abliterated:35b-a3b", "first_ts": "2026-09-05T22:00:00Z",
                              "last_ts": "2026-09-05T22:59:00Z", "samples": 412, "provenance": "observed"}],
         "contamination": [{"kind": "foreign_gpu_pid"}]}
    e.update(kw)
    return e


def test_isolation_run_lands_in_bench_runs_not_route_events(env):
    """THE elif trap (design §5.3): without the dedicated branch this event
    falls into the `else` catch-all and lands in route_events with 13 NULL
    columns ; looking ingested, unqueryable."""
    write_lines, conn = env
    write_lines(route(), _isolation_run(), route())
    n, sk = ingest.ingest()
    assert (n, sk) == (3, 0)
    assert len(conn.committed["helm.route_events"]) == 2
    runs = conn.committed["helm.bench_runs"]
    assert len(runs) == 1
    ts, run_id, bench_key, mode, exit_code, wall, verified, blocked, exempt, raw = runs[0]
    assert (run_id, bench_key, mode, exit_code, wall, verified, blocked, exempt) == \
        ("bench-0042", "full-v4", "TESTING", 0, 4821, False, 481233, 4118)
    assert json.loads(raw)["contamination"][0]["kind"] == "foreign_gpu_pid"
    models = conn.committed["helm.bench_run_models"]
    assert {(m[1], m[5]) for m in models} == {("gnremy/qwen3.5-abliterated:35b-a3b", "observed"),
                                              ("declared:1", "declared")}
    assert all(m[0] == 1 for m in models)                 # run_pk resolved by run_id
    # The row-count trim ran inline, in the same transaction, only because a run was inserted.
    assert any("DELETE FROM helm.bench_runs" in d[1] and d[2] == (5000,) for d in conn.deletes)


def test_isolation_run_without_run_id_keys_on_token(env):
    write_lines, conn = env
    write_lines(_isolation_run(run_id=None, token="isol-abc", bench=None, models_observed=[],
                               models_declared=[]))
    ingest.ingest()
    assert conn.committed["helm.bench_runs"][0][1] == "isol-abc"
    assert conn.committed["helm.bench_run_models"] == []


def test_bench_runs_keep_zero_disables_trim(env, monkeypatch):
    write_lines, conn = env
    monkeypatch.setenv("HELM_BENCH_RUNS_KEEP", "0")
    write_lines(_isolation_run())
    ingest.ingest()
    assert not any("DELETE FROM helm.bench_runs" in d[1] for d in conn.deletes)


def test_no_isolation_runs_means_no_trim_and_no_bench_sql(env):
    write_lines, conn = env
    write_lines(route(), route())
    ingest.ingest()
    assert conn.committed["helm.bench_runs"] == [] and getattr(conn, "deletes", []) == []


def test_bench_run_models_from_raw_tolerates_garbage():
    assert ingest.bench_run_models_from_raw("not json") == []
    assert ingest.bench_run_models_from_raw(None) == []
    assert ingest.bench_run_models_from_raw(json.dumps({"models_observed": [{"nope": 1}, "x"],
                                                        "models_declared": ["a"]})) == [("a", None, None, None, "declared")]


def test_missing_log_file_is_noop(env, monkeypatch):
    _, conn = env
    monkeypatch.setattr(ingest, "LOG", "/nonexistent/route.jsonl")
    ingest.ingest()
    assert conn.committed_offset is None


def test_cleanup_failure_preserves_original_error():
    original = InvalidTextRepresentation('original input failure')
    class BrokenCursor:
        def execute(self, sql):
            raise OSError('cleanup connection failed')
    with pytest.raises(InvalidTextRepresentation) as got:
        ingest.rollback_savepoint(BrokenCursor(), 'ingest_row', original)
    assert got.value is original
    assert isinstance(got.value.__cause__, OSError)


def test_connection_failure_is_reported(env, monkeypatch, capsys):
    write, conn = env
    write(route())
    def fail(*args, **kwargs):
        raise OSError('synthetic connection failed')
    monkeypatch.setattr(ingest.psycopg2, 'connect', fail)
    with pytest.raises(OSError):
        ingest.ingest()
    assert 'chunk aborted type=OSError' in capsys.readouterr().err


def test_empty_primary_error_survives_rollback_and_close_failures(env, monkeypatch, capsys):
    write, conn = env
    write(route())
    primary = ValueError()
    def fail_cursor():
        raise primary
    def fail_cleanup():
        raise OSError('cleanup failure')
    monkeypatch.setattr(conn, 'cursor', fail_cursor)
    monkeypatch.setattr(conn, 'rollback', fail_cleanup)
    monkeypatch.setattr(conn, 'close', fail_cleanup)
    with pytest.raises(ValueError) as got:
        ingest.ingest()
    assert got.value is primary
    err = capsys.readouterr().err
    assert 'chunk aborted type=ValueError' in err
    assert 'rollback cleanup failed' in err and 'close cleanup failed' in err


# ------------------------------------- HELM-142: log rotation and oversize records
#
# /etc/logrotate.d/helm rotates route.jsonl weekly with copytruncate and
# delaycompress. copytruncate copies the file to route.jsonl.1 and truncates the
# live file in place (same inode). The THS-126 writer treated "live file shorter
# than the checkpoint" as fatal, so every weekly rotation stalled all telemetry
# (2026-09-13 00:01 onward). These tests pin the rotation contract:
#   * the tail of the rotated file past the checkpoint is drained first, and only
#     when route.jsonl.1 covers the checkpoint and its head matches the stored
#     head fingerprint;
#   * the checkpoint then resets to byte 0 of the live file in the same commit;
#   * a rotation whose tail cannot be found still resets (no stall forever), but
#     it is logged with an error id, counted, and the run exits non-zero.

HEAD = "route.jsonl#head_fp"


def rotated_path(log):
    return Path(str(log) + ".1")


def live_log():
    return Path(ingest.LOG)


def copytruncate():
    """What logrotate copytruncate does: copy to .1, truncate live in place."""
    live = live_log()
    rotated_path(live).write_bytes(live.read_bytes())
    ino = live.stat().st_ino
    with open(live, "r+b") as f:
        f.truncate(0)
    assert live.stat().st_ino == ino
    return rotated_path(live)


def agents(conn):
    return [r[5] for r in conn.committed["helm.route_events"]]


def test_no_rotation_appends_resume_from_checkpoint_and_store_head(env):
    write, conn = env
    first = write(route(agent_id="a1"), route(agent_id="a2"))
    ingest.ingest()
    assert conn.committed_offset == first
    assert conn.state[HEAD] == ingest.head_fp(live_log().read_bytes()[:ingest.HEAD_BYTES])
    second = write(route(agent_id="a3"))
    ingest.ingest()
    assert agents(conn) == ["a1", "a2", "a3"]
    assert conn.committed_offset == second
    assert conn.state.get("route.jsonl#rotation_recovered") is None
    assert conn.state.get("route.jsonl#rotation_tail_lost") is None


def test_copytruncate_drains_rotated_tail_then_resets_to_live_start(env, capsys):
    write, conn = env
    write(route(agent_id="old1"))
    ingest.ingest()
    checkpoint = conn.committed_offset
    write(route(agent_id="tail1"), route(agent_id="tail2"))   # unread at rotation time
    copytruncate()
    live_size = write(route(agent_id="new1"))

    ingest.ingest()   # drains .1 from the checkpoint, resets to 0 in the same commit
    assert agents(conn) == ["old1", "tail1", "tail2"]
    assert conn.committed_offset == 0
    assert conn.state["route.jsonl#rotation_recovered"] == 1
    err = capsys.readouterr()
    assert "HELM-INGEST-ROTATION-RECOVERED" in err.err
    assert f"start={checkpoint}" in err.out

    ingest.ingest()   # the truncated live file is read from byte 0
    assert agents(conn) == ["old1", "tail1", "tail2", "new1"]
    assert conn.committed_offset == live_size
    ingest.ingest()   # idempotent: nothing is replayed
    assert agents(conn) == ["old1", "tail1", "tail2", "new1"]


def test_copytruncate_detected_even_when_live_file_regrew_past_checkpoint(env):
    """The pre-HELM-142 size check could not see this: after truncation the
    writer appended more than the checkpoint, so size >= offset looked normal
    and the ingester would have resumed mid-record in a different file."""
    write, conn = env
    write(route(agent_id="old1"))
    ingest.ingest()
    write(route(agent_id="tail1"))
    copytruncate()
    live_size = write(*(route(agent_id=f"new{i}") for i in range(5)))
    assert live_size > conn.committed_offset
    ingest.ingest()
    ingest.ingest()
    assert agents(conn) == ["old1", "tail1"] + [f"new{i}" for i in range(5)]
    assert conn.committed_offset == live_size


def test_copytruncate_without_rotated_file_resets_loudly(env, capsys):
    write, conn = env
    write(route(agent_id="old1"), route(agent_id="old2"))
    ingest.ingest()
    copytruncate().unlink()          # .1 missing (compressed, deleted, or never made)
    live_size = write(route(agent_id="new1"))

    with pytest.raises(ingest.RotationDataLoss):
        ingest.ingest()
    assert conn.committed_offset == 0            # reset committed, not stalled
    assert conn.state["route.jsonl#rotation_tail_lost"] == 1
    assert "HELM-INGEST-ROTATION-TAIL-LOST" in capsys.readouterr().err

    ingest.ingest()                              # next tick is healthy
    assert agents(conn) == ["old1", "old2", "new1"]
    assert conn.committed_offset == live_size


def test_main_exits_nonzero_on_rotation_data_loss(env, monkeypatch):
    write, conn = env
    write(route())
    ingest.ingest()
    copytruncate().unlink()
    with pytest.raises(SystemExit) as got:
        ingest.main()
    assert got.value.code == ingest.EXIT_ROTATION_DATA_LOSS
    assert conn.committed_offset == 0


def test_rotated_file_with_foreign_head_is_not_drained(env, capsys):
    """.1 exists and is long enough but is a different file (for example the
    ingester was stalled across two rotations). Draining it from the saved
    offset would ingest the wrong bytes, so it counts as a lost tail."""
    write, conn = env
    write(route(agent_id="old1"))
    ingest.ingest()
    rotated = copytruncate()
    rotated.write_bytes(json.dumps(route(agent_id="foreign")).encode() * 3 + b"\n")
    write(route(agent_id="new1"))
    with pytest.raises(ingest.RotationDataLoss):
        ingest.ingest()
    assert "foreign" not in agents(conn)
    assert conn.state["route.jsonl#rotation_tail_lost"] == 1
    assert "head mismatch" in capsys.readouterr().err


def test_inode_change_rotation_drains_old_file_then_reads_new(env):
    write, conn = env
    write(route(agent_id="old1"))
    ingest.ingest()
    write(route(agent_id="tail1"))
    live = live_log()
    old_ino = live.stat().st_ino
    live.rename(rotated_path(live))              # rename + create style rotation
    live_size = write(route(agent_id="new1"), route(agent_id="new2"))
    assert live.stat().st_ino != old_ino
    ingest.ingest()
    assert conn.committed_offset == 0
    ingest.ingest()
    assert agents(conn) == ["old1", "tail1", "new1", "new2"]
    assert conn.committed_offset == live_size


def test_rotated_tail_larger_than_one_chunk_drains_over_several_runs(env, monkeypatch):
    write, conn = env
    monkeypatch.setattr(ingest, "MAX_RECORDS", 2)
    write(route(agent_id="old1"))
    ingest.ingest()
    write(*(route(agent_id=f"tail{i}") for i in range(5)))
    copytruncate()
    live_size = write(route(agent_id="new1"))
    for _ in range(3):                           # 2 + 2 + 1(+reset)
        ingest.ingest()
    assert agents(conn) == ["old1"] + [f"tail{i}" for i in range(5)]
    assert conn.committed_offset == 0
    assert conn.state["route.jsonl#rotation_recovered"] == 1
    ingest.ingest()
    assert agents(conn)[-1] == "new1" and conn.committed_offset == live_size


def test_partial_final_line_in_rotated_file_is_counted_not_awaited(env, capsys):
    write, conn = env
    write(route(agent_id="old1"))
    ingest.ingest()
    write(route(agent_id="tail1"))
    with open(live_log(), "ab") as f:
        f.write(b'{"ts": "2026-09-13T00:00:00Z", "event": "rou')   # cut by the copy
    copytruncate()
    ingest.ingest()
    assert agents(conn) == ["old1", "tail1"]
    assert conn.committed_offset == 0
    assert conn.state["route.jsonl#rotation_partial_tail"] == 1
    assert "HELM-INGEST-ROTATION-PARTIAL-TAIL" in capsys.readouterr().err


def test_legacy_checkpoint_without_head_drains_rotated_tail(env, capsys):
    """Deploy path for the 2026-09-13 outage: the THS-126 writer never stored a
    head fingerprint. The rotated file must cover the checkpoint and the
    checkpoint must sit on a record boundary right after a JSON record."""
    write, conn = env
    write(route(agent_id="old1"), route(agent_id="old2"))
    checkpoint = live_log().stat().st_size
    conn.state["route.jsonl"] = checkpoint       # as left by the THS-126 writer
    write(route(agent_id="tail1"))
    copytruncate()
    write(route(agent_id="new1"))
    ingest.ingest()
    assert agents(conn) == ["tail1"]
    assert conn.committed_offset == 0
    assert "HELM-INGEST-ROTATION-UNVERIFIED-HEAD" in capsys.readouterr().err
    ingest.ingest()
    assert agents(conn) == ["tail1", "new1"]


def test_legacy_checkpoint_off_record_boundary_is_not_drained(env):
    write, conn = env
    write(route(agent_id="old1"), route(agent_id="old2"))
    conn.state["route.jsonl"] = live_log().stat().st_size - 7   # mid-record
    copytruncate()
    write(route(agent_id="new1"))
    with pytest.raises(ingest.RotationDataLoss):
        ingest.ingest()
    assert agents(conn) == []
    assert conn.committed_offset == 0


def test_truncation_during_read_keeps_checkpoint(env, monkeypatch):
    write, conn = env
    size = write(route(agent_id="a1"))
    ingest.ingest()
    write(route(agent_id="a2"))
    real_stat = ingest.os.stat

    def replaced(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if str(path) == ingest.LOG:
            return types.SimpleNamespace(st_dev=st.st_dev, st_ino=st.st_ino + 1,
                                         st_size=st.st_size)
        return st

    monkeypatch.setattr(ingest.os, "stat", replaced)
    with pytest.raises(ValueError, match="changed while reading"):
        ingest.ingest()
    assert conn.committed_offset == size and agents(conn) == ["a1"]


def test_oversize_record_is_skipped_counted_and_does_not_stall(env, monkeypatch, capsys):
    write, conn = env
    monkeypatch.setattr(ingest, "MAX_LINE_BYTES", 512)
    size = write(route(agent_id="a1"), route(agent_id="x" * 1000), route(agent_id="a2"))
    ingest.ingest()
    assert agents(conn) == ["a1", "a2"]
    assert conn.committed_offset == size
    assert conn.state["route.jsonl#record_oversize_skipped"] == 1
    err = capsys.readouterr().err
    assert "HELM-INGEST-RECORD-OVERSIZE" in err and "xxxx" not in err


def test_incomplete_oversize_record_on_live_file_waits_for_newline(env, monkeypatch):
    write, conn = env
    monkeypatch.setattr(ingest, "MAX_LINE_BYTES", 512)
    size = write(route(agent_id="a1"))
    with open(live_log(), "ab") as f:
        f.write(b"{" + b"x" * 1000)                 # writer still appending
    ingest.ingest()
    assert conn.committed_offset == size
    assert conn.state.get("route.jsonl#record_oversize_skipped") is None


def test_excessive_model_fanout_is_skipped_and_counted(env, capsys):
    write, conn = env
    big = _isolation_run(run_id="huge")
    big["models_declared"] = [str(i) for i in range(ingest.MAX_MODEL_ROWS + 1)]
    size = write(route(agent_id="a1"), big, route(agent_id="a2"))
    ingest.ingest()
    assert agents(conn) == ["a1", "a2"]
    assert conn.committed["helm.bench_runs"] == []
    assert conn.committed_offset == size
    assert conn.state["route.jsonl#model_fanout_skipped"] == 1
    assert "HELM-INGEST-MODEL-FANOUT-OVERSIZE" in capsys.readouterr().err


def test_file_replaced_between_resolve_and_read_keeps_checkpoint(env, monkeypatch):
    write, conn = env
    write(route(agent_id="a1"))
    ingest.ingest()
    write(route(agent_id="a2"))
    checkpoint = conn.committed_offset
    real_resolve = ingest.resolve_source

    def resolve_then_rotate(offset, stored_fp):
        got = real_resolve(offset, stored_fp)
        live_log().write_bytes(json.dumps(route(agent_id="other")).encode() * 4 + b"\n")
        return got

    monkeypatch.setattr(ingest, "resolve_source", resolve_then_rotate)
    with pytest.raises(ValueError, match="changed before reading"):
        ingest.ingest()
    assert conn.committed_offset == checkpoint and agents(conn) == ["a1"]


# ------------------------------------------------- HELM-255: state-key separation
#
# 5312af0 (2026-09-24) recorded the live HELM-142 ingest.py onto main without its
# tests. The pre-HELM-142 test double treated the LAST helm.ingest_state write as
# "the offset", so once ingest.py started writing the companion head-fingerprint
# row after the checkpoint row, five tests compared a sha256 fingerprint to a byte
# count (8893728753332934491 == 1039). This pins the production contract the old
# double could not express: the checkpoint row and the fingerprint row are
# distinct keys, written in the same commit, and the checkpoint row holds a byte
# offset bounded by the file size.

def test_checkpoint_and_head_fingerprint_are_distinct_state_keys(env):
    write, conn = env
    size = write(route(agent_id="a1"), route(agent_id="a2"))
    ingest.ingest()
    assert set(conn.state) == {"route.jsonl", HEAD}
    assert conn.state["route.jsonl"] == size
    assert 0 <= conn.state["route.jsonl"] <= live_log().stat().st_size
    assert conn.state[HEAD] == ingest.head_fp(live_log().read_bytes()[:ingest.HEAD_BYTES])
    assert conn.state[HEAD] != conn.state["route.jsonl"]
    assert HEAD == ingest.HEAD_KEY == f"{ingest.SRC}#head_fp"
