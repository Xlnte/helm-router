#!/usr/bin/env python3
"""HELM telemetry ingester: /var/log/helm/route.jsonl -> Postgres helm.* tables.
Checkpointed by byte offset plus a head fingerprint of the file the offset belongs to.
Runbook 20260622-helm-mmwr-fold.
THS-126: bounded input, atomic checkpoint and systemic-error containment.
HELM-142: weekly logrotate (copytruncate) is handled: the rotated tail in route.jsonl.1 is
drained first, then the checkpoint resets to byte 0 of the live file. See CONTAINMENT.md."""
import hashlib
import json
import re, os, sys, time
from collections import namedtuple
import psycopg2, psycopg2.extras

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dsn import find_dsn  # noqa: E402
# HELM-495: the route-log default comes from lib/config_paths (HELM_LOG, else the default log dir).
_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)   # after telemetry/ (it keeps first claim on module names), before site-packages
from lib import config_paths as _config_paths  # noqa: E402

LOG = _config_paths.route_log()   # HELM-495: HELM_LOG, else <default log dir>/route.jsonl
SRC = "route.jsonl"

def pgurl():
    u = find_dsn()          # HELM-413: shared with residency_poll.py and helm_priorities_sync.py
    if u: return u
    raise SystemExit("no DSN: set POSTGRES_URL in env, or HELM_TELEMETRY_DSN_VAR's key (default HELM_TELEMETRY_DSN) in HELM_TELEMETRY_ENV_FILE")

def num(v):
    try: return float(v)
    except Exception: return None

def prio(v):
    """Coerce a HELM priority to the integer helm.route_events.priority expects.

    Producers are inconsistent: most emit an int (2, 3), but some emit the documented
    string tag form ("P2") that CLAUDE.md section 3.1 tells agents to use. Before this,
    a single "P2" row aborted the whole batch INSERT with InvalidTextRepresentation, so
    one mislabelled event silently stopped ALL telemetry ingest until someone noticed the
    failed unit. Accept both forms; drop anything else to NULL rather than lose the batch.
    """
    if v is None or isinstance(v, bool): return None
    if isinstance(v, int): return v
    try: return int(v)
    except (TypeError, ValueError): pass
    m = re.match(r'^\s*[Pp](\d+)\s*$', str(v))
    return int(m.group(1)) if m else None

def toint(v):
    """Defensive int coercion for the integer columns inserted raw until HELM-121
    (tokens_prompt, tokens_completion, status) ; same posture as prio()/num():
    a malformed producer value degrades to NULL in its typed column (the full
    original event still lands in raw jsonb) instead of aborting the batch.
    Rejects bools (JSON true/false adapt to text Postgres won't take for int),
    accepts numeric strings and floats, and drops anything outside int4 range
    (NumericValueOutOfRange would poison the batch just like a bad type).
    """
    if v is None or isinstance(v, bool): return None
    try: i = int(v)
    except (TypeError, ValueError):
        try: i = int(float(v))
        except (TypeError, ValueError, OverflowError): return None
    return i if -2147483648 <= i <= 2147483647 else None

# Only explicitly understood input errors may discard a telemetry row. All other
# failures abort the chunk, including unknown Python errors and connection loss.
ROW_ERROR_CODES = frozenset({"22P02", "22003", "22007", "22008"})
NULLABLE_INPUT_ERRORS = frozenset({"ts", "run_id", "model", "provenance"})
MAX_RECORDS = 1000
MAX_BYTES = 4 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_MODEL_ROWS = 1000
WRITER_LOCK = (1212501069, 1)  # HELM namespace, route.jsonl writer

# HELM-142 rotation identity. helm.ingest_state has one bigint per source key, so the
# head fingerprint and the durable counters live in companion rows keyed
# "route.jsonl#<name>". Every existing reader filters source='route.jsonl' and is
# unaffected; no DDL is needed to deploy this.
ROTATED_SUFFIX = ".1"          # logrotate delaycompress keeps .1 uncompressed for a week
HEAD_BYTES = 4096
HEAD_KEY = SRC + "#head_fp"
COUNTERS = ("rotation_recovered", "rotation_tail_lost", "rotation_partial_tail",
            "record_oversize_skipped", "model_fanout_skipped")
EXIT_ROTATION_DATA_LOSS = 3
SKIP_PIECE = 64 * 1024


class RotationDataLoss(Exception):
    """Raised AFTER the checkpoint reset is committed: the rotated tail was not
    found, so the unread bytes between the checkpoint and the rotation are not
    ingested. The run exits non-zero so the unit fails and OnFailure alerts."""


def head_fp(data):
    """Signed 64-bit fingerprint of the first min(offset, HEAD_BYTES) bytes.
    Bytes before a checkpoint never change in an append-only file, so this pins
    which file the checkpoint belongs to."""
    return int.from_bytes(hashlib.sha256(data).digest()[:8], "big", signed=True)


EMPTY_FP = head_fp(b"")

Source = namedtuple("Source", "path mode verified reason")  # mode: live|rotated|lost


def _log_error(error_id, **fields):
    detail = " ".join(f"{k}={v}" for k, v in fields.items())
    sys.stderr.write(f"[ingest] error_id={error_id} {detail}\n")


def _file_head(path, offset):
    """(size, first min(offset, HEAD_BYTES) bytes or None if shorter), or (None, None) if absent."""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            need = min(offset, HEAD_BYTES)
            head = os.pread(f.fileno(), need, 0) if size >= need else None
            return size, head
    except FileNotFoundError:
        return None, None


def _matches(path, offset, stored_fp):
    size, head = _file_head(path, offset)
    if size is None:
        return False, "missing"
    if size < offset:
        return False, f"shorter than checkpoint size={size}"
    if head is None or head_fp(head) != stored_fp:
        return False, "head mismatch"
    return True, "head verified"


def _legacy_boundary(path, offset):
    """No stored fingerprint (checkpoint written by the THS-126 writer): accept a
    rotated file only if it covers the checkpoint and the checkpoint sits right
    after a complete JSON record."""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if size < offset:
                return False, f"shorter than checkpoint size={size}"
            window = min(offset, MAX_LINE_BYTES + 1)
            data = os.pread(f.fileno(), window, offset - window)
    except FileNotFoundError:
        return False, "missing"
    if not data.endswith(b"\n"):
        return False, "checkpoint not on a record boundary"
    body = data[:-1]
    cut = body.rfind(b"\n")
    if cut < 0 and window < offset:
        return False, "previous record not found"
    try:
        record = json.loads(body[cut + 1:])
    except (ValueError, UnicodeDecodeError):
        return False, "previous record is not JSON"
    if not isinstance(record, dict):
        return False, "previous record is not an object"
    return True, "boundary verified, head unverified"


def resolve_source(offset, stored_fp):
    """Decide which file the checkpoint belongs to.

    live     the checkpoint belongs to LOG; continue appending.
    rotated  the checkpoint belongs to LOG.1 (copytruncate or rename rotation);
             drain its tail, then reset to byte 0 of LOG.
    lost     neither file can be proven to hold the checkpoint; reset to 0 loudly.
    """
    live, rotated = LOG, LOG + ROTATED_SUFFIX
    if offset == 0:
        return Source(live, "live", True, "checkpoint at start")
    if stored_fp is None:
        size, _ = _file_head(live, offset)
        if size is not None and size >= offset:
            # Pre-HELM-142 contract; the first commit stores a fingerprint.
            return Source(live, "live", False, "no stored head, size covers checkpoint")
        ok, why = _legacy_boundary(rotated, offset)
        if ok:
            return Source(rotated, "rotated", False, why)
        return Source(live, "lost", False, f"live shorter than checkpoint; rotated {why}")
    ok, live_why = _matches(live, offset, stored_fp)
    if ok:
        return Source(live, "live", True, live_why)
    ok, why = _matches(rotated, offset, stored_fp)
    if ok:
        return Source(rotated, "rotated", True, why)
    return Source(live, "lost", True, f"live {live_why}; rotated {why}")


def _skip_record(f):
    """Consume through the next newline without holding the record in memory.
    Returns False if EOF comes first (record incomplete)."""
    while True:
        piece = f.readline(SKIP_PIECE)
        if not piece:
            return False
        if piece.endswith(b"\n"):
            return True


def _set_state(cur, key, value):
    cur.execute("""INSERT INTO helm.ingest_state (source,byte_offset,updated_at) VALUES (%s,%s,now())
                   ON CONFLICT (source) DO UPDATE SET byte_offset=EXCLUDED.byte_offset, updated_at=now()""",
                (key, value))


def _add_counter(cur, name, amount):
    if amount:
        cur.execute("""INSERT INTO helm.ingest_state (source,byte_offset,updated_at) VALUES (%s,%s,now())
                       ON CONFLICT (source) DO UPDATE SET byte_offset=helm.ingest_state.byte_offset+EXCLUDED.byte_offset,
                       updated_at=now()""", (f"{SRC}#{name}", amount))


def _get_state(cur, key):
    cur.execute("SELECT byte_offset FROM helm.ingest_state WHERE source=%s", (key,))
    row = cur.fetchone()
    return row[0] if row else None


def row_error(exc):
    code = getattr(exc, "pgcode", None)
    return code in ROW_ERROR_CODES or (
        code == "23502" and
        getattr(getattr(exc, "diag", None), "column_name", None) in NULLABLE_INPUT_ERRORS)


def rollback_savepoint(cur, name, original):
    # ROLLBACK TO retains the target savepoint. RELEASE prevents nested copies
    # of the same name accumulating on the next rejected row.
    try:
        cur.execute("ROLLBACK TO SAVEPOINT " + name)
        cur.execute("RELEASE SAVEPOINT " + name)
    except Exception as cleanup:
        sys.stderr.write(f"[ingest] savepoint cleanup failed type={type(cleanup).__name__} "
                         f"sqlstate={getattr(cleanup, 'pgcode', None)}\n")
        raise original from cleanup


def insert_batch(cur, table, sql, template, rows):
    """Isolate known bad input only, within the caller's bounded transaction."""
    if not rows:
        return 0, 0
    cur.execute("SAVEPOINT ingest_batch")
    try:
        psycopg2.extras.execute_values(cur, sql, rows, template=template)
        cur.execute("RELEASE SAVEPOINT ingest_batch")
        return len(rows), 0
    except Exception as exc:
        if not row_error(exc):
            raise
        rollback_savepoint(cur, "ingest_batch", exc)
    inserted = skipped = 0
    row_sql = sql.replace("VALUES %s", "VALUES " + template)
    for row in rows:
        cur.execute("SAVEPOINT ingest_row")
        try:
            cur.execute(row_sql, row)
            cur.execute("RELEASE SAVEPOINT ingest_row")
            inserted += 1
        except Exception as exc:
            if not row_error(exc):
                raise
            rollback_savepoint(cur, "ingest_row", exc)
            skipped += 1
            if skipped <= 3:
                sys.stderr.write(f"[ingest] rejected table={table} sqlstate={exc.pgcode}\n")
    if skipped:
        sys.stderr.write(f"[ingest] rejected table={table} count={skipped}\n")
    return inserted, skipped

BENCH_RUNS_SQL = ("INSERT INTO helm.bench_runs (ts,run_id,bench_key,mode,exit_code,wall_seconds,"
                  "isolation_verified,blocked_total,exempt_total,raw) VALUES %s "
                  "ON CONFLICT (run_id) DO NOTHING")
BENCH_RUNS_TEMPLATE = "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)"
# Row-count fuse (HELM-114 §5.4): keep the newest N runs. Under the cap the
# subselect is NULL, COALESCE yields -1, the DELETE matches nothing ; zero cost
# in the normal case, and it only runs on ticks that actually inserted a run.
# Child rows go by ON DELETE CASCADE. HELM_BENCH_RUNS_KEEP=0 disables trimming.
BENCH_RUNS_TRIM_SQL = """
    DELETE FROM helm.bench_runs
     WHERE id <= COALESCE(
             (SELECT id FROM helm.bench_runs ORDER BY id DESC OFFSET %s LIMIT 1),
             -1)
"""

def bench_run_models_from_raw(raw):
    """Fan the observed/declared model list out of a helm_isolation_run event.
    Returns [(model, first_ts, last_ts, samples, provenance)]. Tolerant."""
    try: e = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (TypeError, ValueError): return []
    out, seen = [], set()
    for m in (e.get("models_observed") or []):
        if not isinstance(m, dict) or not m.get("model"): continue
        name = str(m["model"]); seen.add(name)
        out.append((name, m.get("first_ts"), m.get("last_ts"), toint(m.get("samples")),
                    str(m.get("provenance") or "observed")))
    for name in (e.get("models_declared") or []):
        name = str(name)
        if name in seen: continue
        seen.add(name)
        out.append((name, None, None, None, "declared"))
    return out

def ingest_bench_runs(cur, rows):
    """helm.bench_runs via the same poison-row-tolerant insert_batch, then the
    bench_run_models fan-out (idempotent per run: rows are replaced), then the
    inline row-count trim ; all INSIDE the caller's checkpointed transaction.
    Returns (inserted, skipped) counted on bench_runs only."""
    if not rows: return 0, 0
    inserted, skipped = insert_batch(cur, "helm.bench_runs", BENCH_RUNS_SQL, BENCH_RUNS_TEMPLATE, rows)
    model_skipped = 0
    for row in rows:
        run_id, raw = row[1], row[-1]
        try:
            cur.execute("SAVEPOINT ingest_models")
            cur.execute("SELECT id FROM helm.bench_runs WHERE run_id=%s", (run_id,))
            got = cur.fetchone()
            if got:
                models = bench_run_models_from_raw(raw)
                cur.execute("DELETE FROM helm.bench_run_models WHERE run_pk=%s", (got[0],))
                if models:
                    psycopg2.extras.execute_values(
                        cur, "INSERT INTO helm.bench_run_models (run_pk,model,first_ts,last_ts,samples,provenance) VALUES %s",
                        [(got[0],) + m for m in models], template="(%s,%s,%s,%s,%s,%s)")
            cur.execute("RELEASE SAVEPOINT ingest_models")
        except Exception as exc:
            if not row_error(exc):
                raise
            rollback_savepoint(cur, "ingest_models", exc)
            model_skipped += 1
            if model_skipped <= 3:
                sys.stderr.write(f"[ingest] rejected table=helm.bench_run_models sqlstate={exc.pgcode}\n")
    if model_skipped:
        sys.stderr.write(f"[ingest] rejected table=helm.bench_run_models runs={model_skipped}\n")
    keep = toint(os.environ.get("HELM_BENCH_RUNS_KEEP", "5000"))
    if keep is not None and keep > 0:
        cur.execute(BENCH_RUNS_TRIM_SQL, (keep,))
    return inserted, skipped

def preflight(cur):
    """Reject schema/privilege drift before input errors can be misclassified."""
    type_oids = {name: oid for oid, names in (
        (1184, "ts updated_at first_ts last_ts"),
        (20, "id byte_offset bytes_freed blocked_total exempt_total run_pk"),
        (23, "priority status tokens_prompt tokens_completion inflight exit_code wall_seconds samples"),
        (16, "gpu_blocked drained isolation_verified"),
        (1700, "latency_ms gpu_util"), (3802, "raw"),
    ) for name in names.split()}
    for table, columns in (
        ("ingest_state", "source,byte_offset,updated_at"),
        ("route_events", "ts,event,classification,tier,model,agent_id,priority,status,gpu_blocked,latency_ms,tokens_prompt,tokens_completion,source_ip,raw"),
        ("pressure_samples", "ts,state,gpu_util,inflight,raw"),
        ("eviction_events", "ts,victim_model,bytes_freed,reason,drained,for_model,raw"),
        ("bench_runs", "id,ts,run_id,bench_key,mode,exit_code,wall_seconds,isolation_verified,blocked_total,exempt_total,raw"),
        ("bench_run_models", "id,run_pk,model,first_ts,last_ts,samples,provenance"),
    ):
        cur.execute(f"SELECT {columns} FROM helm.{table} LIMIT 0")
        if [c.type_code for c in cur.description] != [
                type_oids.get(name, 25) for name in columns.split(",")]:
            raise RuntimeError(f"incompatible column types in helm.{table}")
        permissions = ["INSERT"]
        if table == "ingest_state":
            permissions.append("UPDATE")
        if table in {"bench_runs", "bench_run_models"}:
            permissions.append("DELETE")
        for permission in permissions:
            cur.execute("SELECT has_table_privilege(%s,%s)", ("helm." + table, permission))
            if not cur.fetchone()[0]:
                raise RuntimeError(f"missing {permission} privilege on helm.{table}")
        if table != "ingest_state":
            cur.execute("SELECT has_sequence_privilege(pg_get_serial_sequence(%s,'id'),'USAGE')",
                        ("helm." + table,))
            if cur.fetchone()[0] is not True:
                raise RuntimeError(f"missing id sequence or USAGE privilege for helm.{table}")
    # A missing conflict index otherwise fails only after route inserts. Check
    # the exact single-column, nonpartial unique key expected by the migration.
    cur.execute("""SELECT EXISTS (
        SELECT 1 FROM pg_index i JOIN pg_attribute a
          ON a.attrelid=i.indrelid AND a.attname='run_id'
        WHERE i.indrelid='helm.bench_runs'::regclass AND i.indisunique
          AND i.indisvalid AND i.indimmediate AND i.indpred IS NULL
          AND i.indexprs IS NULL AND i.indnkeyatts=1 AND i.indkey[0]=a.attnum)""")
    if not cur.fetchone()[0]:
        raise RuntimeError("helm.bench_runs requires the unique run_id migration index")
    cur.execute("""SELECT EXISTS (
        SELECT 1 FROM pg_constraint c
        WHERE c.conrelid='helm.bench_run_models'::regclass AND c.contype='f'
          AND c.confrelid='helm.bench_runs'::regclass AND c.confdeltype='c'
          AND c.convalidated AND NOT c.condeferrable
          AND c.conkey=ARRAY[(SELECT attnum FROM pg_attribute
              WHERE attrelid=c.conrelid AND attname='run_pk')]
          AND c.confkey=ARRAY[(SELECT attnum FROM pg_attribute
              WHERE attrelid=c.confrelid AND attname='id')])""")
    if not cur.fetchone()[0]:
        raise RuntimeError("helm.bench_run_models requires the cascading run foreign key")


def read_chunk(offset, path=None, final=False, expect_fp=None):
    """Return at most one bounded chunk of complete binary JSONL records.

    final=True means path is a rotated file nobody appends to: an incomplete last
    line is a cut record (counted), not a record still being written.
    expect_fp re-checks, on the opened handle, the head fingerprint that
    resolve_source verified, closing the window between resolving and opening.
    Returns (batches, new_offset, records, info); info carries exhausted,
    partial_tail_bytes, oversize, fanout and head_fp (fingerprint at new_offset).
    """
    path = path or LOG
    routes, pressures, evictions, bench_runs = [], [], [], []
    records = model_rows = 0
    info = {"exhausted": False, "partial_tail_bytes": 0, "oversize": 0, "fanout": 0}
    name = os.path.basename(path)
    with open(path, "rb") as f:
        identity = os.fstat(f.fileno())
        if identity.st_size < offset:
            raise ValueError("source truncated below checkpoint; checkpoint unchanged")
        if expect_fp is not None and head_fp(
                os.pread(f.fileno(), min(offset, HEAD_BYTES), 0)) != expect_fp:
            raise ValueError("source changed before reading; checkpoint unchanged")
        f.seek(offset)
        new_offset = offset
        while records < MAX_RECORDS:
            start = f.tell()
            line = f.readline(MAX_LINE_BYTES + 1)
            if not line:
                info["exhausted"] = True
                break
            if len(line) > MAX_LINE_BYTES:
                # HELM-142 (review T4): one oversized record used to halt ALL
                # telemetry until someone intervened. Skip it by byte range,
                # counted; the source line stays in the log for investigation.
                if not (line.endswith(b"\n") or _skip_record(f)):
                    if final:
                        info["exhausted"] = True
                        info["partial_tail_bytes"] = identity.st_size - new_offset
                    break  # live: writer may still be appending this record
                new_offset = f.tell()
                info["oversize"] += 1
                _log_error("HELM-INGEST-RECORD-OVERSIZE", source=name, start=start,
                           bytes=new_offset - start, limit=MAX_LINE_BYTES, action="skipped")
                if new_offset - offset > MAX_BYTES:
                    break
                continue
            if not line.endswith(b"\n"):
                if final:
                    info["exhausted"] = True
                    info["partial_tail_bytes"] = identity.st_size - new_offset
                break  # writer may still be appending this record
            if f.tell() - offset > MAX_BYTES:
                break  # consume this entire record on the next invocation
            new_offset = f.tell()
            records += 1
            try:
                e = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(e, dict) or not e.get("ts"):
                continue
            ev = e.get("event"); ts = e.get("ts")
            if ev == "helm_pressure":
                pressures.append((ts, e.get("state"), None, e.get("running"), json.dumps(e)))
            elif ev == "eviction":
                evictions.append((ts, e.get("victim_model") or e.get("model"), e.get("bytes_freed"),
                                  e.get("reason"), e.get("drained"), e.get("for_model"), json.dumps(e)))
            elif ev == "helm_isolation_run":
                # HELM-114: one row per benchmark-isolation window. WITHOUT this
                # elif the event would fall into the `else` catch-all below and
                # land in route_events with 13 NULL columns and a fat raw blob ;
                # it would LOOK ingested and be unqueryable. An OFF diagnostic
                # with no run_id is keyed by its token so the unique index holds.
                derived = len(bench_run_models_from_raw(e))
                if derived > MAX_MODEL_ROWS:
                    # HELM-142: same stall-forever shape as the oversize record.
                    info["fanout"] += 1
                    _log_error("HELM-INGEST-MODEL-FANOUT-OVERSIZE", source=name, start=start,
                               bytes=new_offset - start, models=derived,
                               limit=MAX_MODEL_ROWS, action="skipped")
                    continue
                if model_rows + derived > MAX_MODEL_ROWS:
                    new_offset = start
                    records -= 1
                    break  # valid record belongs to the next bounded chunk
                model_rows += derived
                bench_runs.append((ts, e.get("run_id") or e.get("token") or ts,
                                   e.get("bench") or e.get("bench_key"), e.get("mode"),
                                   toint(e.get("exit_code")), toint(e.get("wall_seconds")),
                                   e.get("isolation_verified"), toint(e.get("blocked_total")),
                                   toint(e.get("exempt_total")), json.dumps(e)))
            else:
                routes.append((ts, ev, e.get("classification"), e.get("tier") or None, e.get("model") or None,
                               e.get("agent_id"), prio(e.get("priority")), toint(e.get("status")), e.get("gpu_blocked"),
                               num(e.get("latency_ms")), toint(e.get("tokens_prompt")), toint(e.get("tokens_completion")),
                               e.get("client") or e.get("source_ip"), json.dumps(e)))
        info["head_fp"] = head_fp(os.pread(f.fileno(), min(new_offset, HEAD_BYTES), 0))
        current = os.stat(path)
        after = os.fstat(f.fileno())
        if ((identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino)
                or after.st_size < identity.st_size):
            raise ValueError("source changed while reading; checkpoint unchanged")
    return (routes, pressures, evictions, bench_runs), new_offset, records, info


def ingest():
    if not os.path.exists(LOG):
        return 0, 0
    started = time.monotonic()
    db = None
    failure = None
    data_loss = None
    try:
        db = psycopg2.connect(pgurl(), application_name="helm-telemetry-ingest")
        db.autocommit = False
        with db.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s,%s)", WRITER_LOCK)
            if not cur.fetchone()[0]:
                print("[ingest] writer busy; no work performed")
                return 0, 0
            cur.execute("SET LOCAL statement_timeout = '15s'")
            cur.execute("SET LOCAL lock_timeout = '2s'")
            preflight(cur)
            offset = _get_state(cur, SRC) or 0
            stored_fp = _get_state(cur, HEAD_KEY)
            source = resolve_source(offset, stored_fp)
            if source.mode == "lost":
                # HELM-142: never stall forever on a rotation. Reset, count, alarm.
                _log_error("HELM-INGEST-ROTATION-TAIL-LOST", checkpoint=offset,
                           head_verified=source.verified, reason=f"'{source.reason}'",
                           action="checkpoint reset to 0 on live file")
                _set_state(cur, SRC, 0)
                _set_state(cur, HEAD_KEY, EMPTY_FP)
                _add_counter(cur, "rotation_tail_lost", 1)
                db.commit()
                print(f"[ingest] committed reset start={offset} end=0 reason=rotation_tail_lost")
                data_loss = offset
                return 0, 0
            rotated = source.mode == "rotated"
            if not source.verified:
                _log_error("HELM-INGEST-ROTATION-UNVERIFIED-HEAD" if rotated else "HELM-INGEST-HEAD-UNVERIFIED",
                           checkpoint=offset, source=os.path.basename(source.path),
                           reason=f"'{source.reason}'")
            batches, new_offset, records, info = read_chunk(
                offset, source.path, final=rotated,
                expect_fp=stored_fp if source.verified and offset else None)
            rotation_done = rotated and info["exhausted"]
            if new_offset == offset and not rotation_done:
                db.rollback()
                return 0, 0
            routes, pressures, evictions, bench_runs = batches
            inserted = skipped = 0
            for table, sql, template, batch in (
                ("helm.route_events",
                 "INSERT INTO helm.route_events (ts,event,classification,tier,model,agent_id,priority,status,gpu_blocked,latency_ms,tokens_prompt,tokens_completion,source_ip,raw) VALUES %s",
                 "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)", routes),
                ("helm.pressure_samples",
                 "INSERT INTO helm.pressure_samples (ts,state,gpu_util,inflight,raw) VALUES %s",
                 "(%s,%s,%s,%s,%s::jsonb)", pressures),
                ("helm.eviction_events",
                 "INSERT INTO helm.eviction_events (ts,victim_model,bytes_freed,reason,drained,for_model,raw) VALUES %s",
                 "(%s,%s,%s,%s,%s,%s,%s::jsonb)", evictions),
            ):
                i, s = insert_batch(cur, table, sql, template, batch)
                inserted += i; skipped += s
            i, s = ingest_bench_runs(cur, bench_runs)
            inserted += i; skipped += s
            # Offset advances even past skipped rows ; they are logged above, and
            # re-attempting them forever (the pre-HELM-121 behavior) silently stalls
            # ALL telemetry behind the poison line. A drained rotated file hands
            # over to byte 0 of the live file in this same transaction.
            _set_state(cur, SRC, 0 if rotation_done else new_offset)
            _set_state(cur, HEAD_KEY, EMPTY_FP if rotation_done else info["head_fp"])
            _add_counter(cur, "record_oversize_skipped", info["oversize"])
            _add_counter(cur, "model_fanout_skipped", info["fanout"])
            if rotation_done:
                _add_counter(cur, "rotation_recovered", 1)
                _add_counter(cur, "rotation_partial_tail", 1 if info["partial_tail_bytes"] else 0)
            db.commit()
            print(f"[ingest] committed source={os.path.basename(source.path)} start={offset} "
                  f"end={new_offset} records={records} "
                  f"bytes={new_offset-offset} accepted={inserted} skipped={skipped} "
                  f"elapsed_s={time.monotonic()-started:.3f}")
            if rotation_done:
                if info["partial_tail_bytes"]:
                    _log_error("HELM-INGEST-ROTATION-PARTIAL-TAIL",
                               source=os.path.basename(source.path), start=new_offset,
                               bytes=info["partial_tail_bytes"], action="cut record not ingested")
                _log_error("HELM-INGEST-ROTATION-RECOVERED", source=os.path.basename(source.path),
                           drained_to=new_offset, head_verified=source.verified,
                           action="checkpoint reset to 0 on live file")
            return inserted, skipped
    except BaseException as exc:
        failure = exc
        try:
            if db is not None:
                db.rollback()
        except Exception as cleanup:
            sys.stderr.write(f"[ingest] rollback cleanup failed type={type(cleanup).__name__}\n")
        sys.stderr.write(f"[ingest] chunk aborted type={type(exc).__name__} "
                         f"sqlstate={getattr(exc, 'pgcode', None)} detail={' | '.join(str(exc).splitlines())[:200]}\n")
        raise
    finally:
        if db is not None:
            try:
                db.close()
            except Exception as cleanup:
                if failure is None:
                    raise
                sys.stderr.write(f"[ingest] close cleanup failed type={type(cleanup).__name__}\n")
        if data_loss is not None and failure is None:
            # Outside the except path on purpose: the reset is already committed.
            raise RotationDataLoss(f"rotated tail not found for checkpoint {data_loss}")


def main():
    try:
        n, sk = ingest()
    except RotationDataLoss:
        raise SystemExit(EXIT_ROTATION_DATA_LOSS)
    except Exception:
        raise SystemExit(1)
    print(f"ingested {n} events" + (f" (skipped {sk} bad rows, see stderr)" if sk else ""))


if __name__ == "__main__":
    main()
