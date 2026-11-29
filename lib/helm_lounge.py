"""HELM R2 airport lounge (brief §3, runbook 20261029-helm-combined-pass).

Pure module: no HELM imports, no network, no database. The proxy imports it like
lib.forced_model. It holds the one genuinely new mechanism of Release 2 in a form that
can be tested without the 15k-line proxy:

- Passenger + the two state machines (live passenger, checked bag) with explicit
  ALLOWED_TRANSITIONS; an illegal move raises IllegalTransition (brief §3.2).
- parse_deadline(): the request deadline, parsed ONCE per request (C-1, §3.4).
- deadline_body(): the shaped 504 HELM_DEADLINE body (five-point rule point 2: a
  deadline leave is distinguishable by shape from every other outcome).

Vocabulary (operator decision): passenger = one request; lounge = the passengers of one priority
P1..P7, box-wide; boarding = forwarded to Ollama; held = waiting for memory with NO slot.
"""
from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass, field

PRIORITIES = ("P1", "P2", "P3", "P4", "P5", "P6", "P7")
LIVE, BAG = "live", "bag"

DEADLINE_HEADER = "X-HELM-Deadline-S"
DEADLINE_BODY_KEY = "deadline_s"
DEADLINE_MIN_S, DEADLINE_MAX_S = 1.0, 86400.0
DEADLINE_ERROR = "HELM_DEADLINE"
DEADLINE_ERROR_ID = "HELM-LOUNGE-DEADLINE"
DEADLINE_STATUS = 504

# Brief §3.2. A live passenger: arrived -> queued -> boarded (ThermalGate + WR admitted,
# slots held) -> served; boarded -> held (memfit/contig defer, slots RELEASED) -> queued
# (memory freed, re-enters the gates with its original seqs). left = 499 client_gone or
# 504 deadline or an implicit-max hold end; lost = HELM restarted under it.
# A checked bag (§3.7): submitted -> queued -> boarded -> served -> collected, with
# cancel / park / expire exits and restart re-queue (boarded -> queued).
ALLOWED_TRANSITIONS = {
    LIVE: {
        "arrived": frozenset({"queued", "left", "lost"}),
        "queued": frozenset({"boarded", "held", "left", "lost"}),
        "boarded": frozenset({"served", "held", "left", "lost"}),
        "held": frozenset({"queued", "left", "lost"}),
        "served": frozenset(),
        "left": frozenset(),
        "lost": frozenset(),
    },
    BAG: {
        "submitted": frozenset({"queued", "cancelled"}),
        "queued": frozenset({"boarded", "held", "cancelled", "parked", "expired"}),
        "held": frozenset({"queued", "cancelled", "expired", "parked"}),
        "boarded": frozenset({"served", "held", "queued", "parked", "expired"}),
        "served": frozenset({"collected", "callback_sent", "callback_failed"}),
        "callback_sent": frozenset({"collected"}),
        "callback_failed": frozenset({"collected", "callback_sent"}),
        "collected": frozenset(),
        "cancelled": frozenset(),
        "parked": frozenset(),
        "expired": frozenset(),
    },
}
INITIAL_STATE = {LIVE: "arrived", BAG: "submitted"}
WAITING_STATES = frozenset({"queued", "held"})   # I10: what protects a model from the reconciler


class IllegalTransition(ValueError):
    """A state move the passenger's state machine does not allow (a code defect, never data)."""


def new_ticket() -> str:
    """HELM generates every ticket (C-13): uuid4, hex."""
    return uuid.uuid4().hex


@dataclass
class Passenger:
    """One request in the airport. `thermal_seq` / `wr_seq` are assigned once by the
    ThermalGate / WaitingRoom on first entry and reused on every re-entry (invariant I5:
    arrival order survives a hold). `deadline` is parse_deadline()'s tuple."""
    ticket: str = field(default_factory=new_ticket)
    kind: str = LIVE
    priority: int = 6
    model_key: str | None = None
    state: str = ""
    thermal_seq: int | None = None
    wr_seq: int | None = None
    arrived_mono: float = field(default_factory=time.monotonic)
    deadline: tuple | None = None

    def __post_init__(self):
        if self.kind not in ALLOWED_TRANSITIONS:
            raise ValueError(f"unknown passenger kind {self.kind!r}")
        if not self.state:
            self.state = INITIAL_STATE[self.kind]
        elif self.state not in ALLOWED_TRANSITIONS[self.kind]:
            raise ValueError(f"unknown {self.kind} state {self.state!r}")

    @property
    def lounge(self) -> str:
        p = self.priority if isinstance(self.priority, int) and 1 <= self.priority <= 7 else 6
        return f"P{p}"


def can_transition(kind: str, old: str, new: str) -> bool:
    return new in ALLOWED_TRANSITIONS.get(kind, {}).get(old, frozenset())


def transition(p: Passenger, new: str) -> Passenger:
    """Move `p` to `new` or raise IllegalTransition (state unchanged)."""
    if not can_transition(p.kind, p.state, new):
        raise IllegalTransition(f"{p.kind} passenger {p.ticket}: {p.state!r} -> {new!r} not allowed")
    p.state = new
    return p


# --------------------------------------------------------------------- deadline ----

def _header_get(headers, name):
    """Case-insensitive header read from an http.client message, a dict, or None."""
    if headers is None:
        return None
    try:
        v = headers.get(name)
    except Exception:  # noqa: BLE001 — an exotic headers object reads as "absent"
        v = None
    if v is None and isinstance(headers, dict):
        low = name.lower()
        for k, val in headers.items():
            if isinstance(k, str) and k.lower() == low:
                return val
    return v


def coerce_deadline_value(v):
    """-> (kind, seconds). kind: 'absent' (None/blank), 'zero' (0 = use the default),
    'ok' (1..86400), 'bad' (anything else: bool, non-numeric, NaN/inf, negative, 0<v<1,
    above the cap)."""
    if v is None:
        return "absent", None
    if isinstance(v, bool):
        return "bad", None
    if isinstance(v, str):
        v = v.strip()
        if v == "":
            return "absent", None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "bad", None
    if math.isnan(f) or math.isinf(f):
        return "bad", None
    if f == 0:
        return "zero", None
    if DEADLINE_MIN_S <= f <= DEADLINE_MAX_S:
        return "ok", f
    return "bad", None


def default_deadline_s(is_memory, default_s, memory_default_s):
    """The default wait bound for this caller in seconds, or None (no deadline).
    Memory-roster callers get `memory_default_s` (0 = none, the operator ruling C)."""
    d = memory_default_s if is_memory else default_s
    try:
        d = float(d)
    except (TypeError, ValueError):
        return None
    return d if d > 0 else None


def parse_deadline(headers, body, is_memory, default_s=900.0, memory_default_s=0.0, now=None):
    """Brief §3.4. Precedence: header X-HELM-Deadline-S -> body deadline_s -> default.
    Returns (deadline_mono | None, source, explicit). source is one of 'header', 'body',
    'default', 'memory_default', 'none' (no deadline at all) or 'bad_value' (a malformed
    value: the default applies, the caller should log + count it). explicit is True only
    for a valid header/body value: only an explicit deadline also bounds the Ollama call
    (C-2)."""
    now = time.monotonic() if now is None else now
    bad = False
    hk, hs = coerce_deadline_value(_header_get(headers, DEADLINE_HEADER))
    if hk == "ok" and hs is not None:   # coerce_deadline_value: "ok" always carries a float
        return now + hs, "header", True
    bad = bad or hk == "bad"
    bk, bs = coerce_deadline_value(body.get(DEADLINE_BODY_KEY) if isinstance(body, dict) else None)
    if bk == "ok" and bs is not None and not bad:
        return now + bs, "body", True
    bad = bad or bk == "bad"
    d = default_deadline_s(is_memory, default_s, memory_default_s)
    if bad:
        return (None if d is None else now + d), "bad_value", False
    if d is None:
        return None, "none", False
    return now + d, ("memory_default" if is_memory else "default"), False


def deadline_mono(dl):
    """The absolute monotonic deadline from a parse_deadline() tuple (None-safe)."""
    if isinstance(dl, (tuple, list)) and dl and isinstance(dl[0], (int, float)) \
            and not isinstance(dl[0], bool):
        return float(dl[0])
    return None


def deadline_explicit(dl) -> bool:
    return bool(isinstance(dl, (tuple, list)) and len(dl) >= 3 and dl[2] is True)


def deadline_source(dl):
    return dl[1] if isinstance(dl, (tuple, list)) and len(dl) >= 2 else "none"


def remaining_s(dl, now=None):
    """Seconds left before the deadline (may be negative), or None without a deadline."""
    m = deadline_mono(dl)
    if m is None:
        return None
    return m - (time.monotonic() if now is None else now)


def deadline_body(where, waited_ms, deadline_s, source, lounge, extra=None):
    """The 504 HELM_DEADLINE body (brief §3.2). Nothing ran (except where='ollama_call',
    an explicit deadline that cut the call short)."""
    body = {"error": DEADLINE_ERROR, "error_id": DEADLINE_ERROR_ID, "status": "left",
            "waited_ms": waited_ms, "deadline_s": deadline_s, "deadline_source": source,
            "lounge": lounge, "where": where,
            "message": ("HELM: the request's deadline passed while it waited; it left the "
                        "lounge and nothing was run." if where != "ollama_call" else
                        "HELM: the request's explicit deadline cut the model call short.")}
    if extra:
        body.update(extra)
    return body


# ============================================================ DB writer (O-5) ====
# Brief §3.5 + §3.8 (C-13, N-13). One daemon thread drains a bounded queue in batches and
# upserts into helm.lounge_passengers / helm.lounge_minutes. Every op is an idempotent upsert keyed
# on the HELM-generated ticket, so a replayed or duplicated op is harmless. Postgres down = the
# batch goes to an append-only spool (mode 0600: bag ops hold prompts) and is replayed, in file
# order, before anything else on the next successful connection. Boot order on the first
# successful connection of a process: spool replay -> boot row -> restart recovery (once).
# No psycopg2 import here: the proxy passes a pool factory and execute_values (lazy import there).

import json as _json
import os as _os
import queue as _queue
import re as _re
import threading as _threading
from datetime import datetime as _dt, timezone as _tz

PASSENGER_COLUMNS = frozenset({
    "ticket", "kind", "state", "priority", "agent_id", "id_source", "app_id", "source_ip", "path",
    "model", "tier", "backend", "task_id", "helm_boot_id", "arrived_at", "deadline_at",
    "deadline_source", "boarded_at", "served_at", "left_at", "left_reason", "hold_reason",
    "hold_total_ms", "gate_wait_ms", "wr_wait_ms", "channel", "channels", "attempts",
    "response_status", "request", "response", "callback_url", "callback_state", "idempotency_key",
    "error"})
DB_STATES = frozenset({"queued", "held", "boarded", "served", "collected", "left", "lost",
                       "cancelled", "expired", "parked"})
JSONB_COLUMNS = frozenset({"request", "response", "error"})
INSERT_ONLY_COLUMNS = frozenset({"ticket", "arrived_at"})     # never in the DO UPDATE SET list
MINUTE_KEY = ("minute", "lounge", "backend", "model", "agent_id")
MINUTE_VALS = ("arrived", "served", "left_count", "wait_ms_sum", "wait_ms_max")
RETENTION_BATCH = 5000
RETENTION_MAX_LOOPS = 20          # <= 100k rows per table per hourly pass; the next hour continues
MINUTE_FLUSH_S = 60.0
MINUTE_KEEP_S = 300.0             # a minute's totals stay in memory this long (late embeds re-flush it)
RETENTION_EVERY_S = 3600.0
DOWN_RETRY_S = 5.0
DROP_LOG_EVERY_S = 60.0

MINUTE_UPSERT_SQL = (
    "INSERT INTO helm.lounge_minutes (minute, lounge, backend, model, agent_id, arrived, served, "
    "left_count, wait_ms_sum, wait_ms_max) VALUES %s ON CONFLICT (minute, lounge, backend, model, "
    "agent_id) DO UPDATE SET "
    + ", ".join(f"{c} = GREATEST(helm.lounge_minutes.{c}, EXCLUDED.{c})" for c in MINUTE_VALS))
# Minute values are ABSOLUTE totals and merged with GREATEST: a replayed minute op is idempotent.
BOOT_INSERT_SQL = ("INSERT INTO helm.lounge_boots (boot_id, version) VALUES (%s, %s) "
                   "ON CONFLICT (boot_id) DO NOTHING")
RECOVER_LIVE_SQL = ("UPDATE helm.lounge_passengers SET state = 'lost', left_reason = 'helm_restart', "
                    "left_at = now(), updated_at = now() WHERE kind = 'live' "
                    "AND state IN ('queued','held','boarded') AND helm_boot_id <> %s")
# Stamping the NEW boot id is what makes attempts increment exactly once per restart (C-13).
RECOVER_BAGS_SQL = ("UPDATE helm.lounge_passengers SET state = 'queued', attempts = attempts + 1, "
                    "helm_boot_id = %s, updated_at = now() WHERE kind = 'bag' "
                    "AND state IN ('queued','held','boarded') AND helm_boot_id <> %s")
PARK_BAGS_SQL = ("UPDATE helm.lounge_passengers SET state = 'parked', left_reason = 'max_attempts', "
                 "left_at = now(), updated_at = now() WHERE kind = 'bag' AND state = 'queued' "
                 "AND helm_boot_id = %s AND attempts > %s")
BOOT_COUNTS_SQL = ("UPDATE helm.lounge_boots SET lost_live = %s, requeued_bags = %s, parked_bags = %s "
                   "WHERE boot_id = %s")
RETENTION_SQL = {
    "live": ("DELETE FROM helm.lounge_passengers WHERE ctid IN (SELECT ctid FROM helm.lounge_passengers "
             "WHERE kind = 'live' AND arrived_at < now() - make_interval(days => %s) LIMIT 5000)"),
    "bags": ("DELETE FROM helm.lounge_passengers WHERE ctid IN (SELECT ctid FROM helm.lounge_passengers "
             "WHERE kind = 'bag' AND state IN ('collected','parked','expired','cancelled') "
             "AND arrived_at < now() - make_interval(days => %s) LIMIT 5000)"),
    "minutes": ("DELETE FROM helm.lounge_minutes WHERE ctid IN (SELECT ctid FROM helm.lounge_minutes "
                "WHERE minute < now() - make_interval(days => %s) LIMIT 5000)"),
}
MINUTES_RETENTION_DAYS = 180
# O-6 bag index load (post_boot, after recovery) and the GET read-through for a ticket not in memory.
BAG_LOAD_COLS = ("ticket", "state", "priority", "agent_id", "request", "arrived_epoch", "deadline_epoch",
                 "attempts", "callback_url", "callback_state", "idempotency_key", "response_status",
                 "response", "error", "helm_boot_id")
_BAG_SELECT = ("SELECT ticket::text, state, priority, agent_id, request, extract(epoch from arrived_at)::float8, "
               "extract(epoch from deadline_at)::float8, attempts, callback_url, callback_state, idempotency_key, "
               "response_status, response, error, helm_boot_id::text FROM helm.lounge_passengers WHERE kind = 'bag' ")
BAG_LOAD_SQL = _BAG_SELECT + "AND state IN ('queued','held','boarded','served','parked')"
BAG_ONE_SQL = _BAG_SELECT + "AND ticket = %s"
BAG_IDEM_SQL = ("SELECT agent_id, idempotency_key, ticket::text FROM helm.lounge_passengers "
                "WHERE kind = 'bag' AND idempotency_key IS NOT NULL")

_REDACT_URL = _re.compile(r"(://[^:/@\s]+:)[^@\s]+@")
_REDACT_KV = _re.compile(r"(password\s*=\s*)\S+", _re.IGNORECASE)


def redact(text) -> str:
    """Strip a password from an exception string (a DSN can surface in a driver error)."""
    return _REDACT_KV.sub(r"\1***", _REDACT_URL.sub(r"\1***@", str(text)))


def iso_utc(epoch=None):
    """ISO-8601 UTC for a wall-clock epoch (timestamptz literal), None-safe."""
    if epoch is None:
        return None
    return _dt.fromtimestamp(float(epoch), _tz.utc).isoformat()


def default_is_conn_error(exc) -> bool:
    """Connection-class failure (spool + down) vs a data/programming error (drop that op, counted).
    psycopg2's OperationalError / InterfaceError by NAME, so the module needs no driver import."""
    if isinstance(exc, (OSError, ConnectionError, TimeoutError)):
        return True
    return any(c.__name__ in ("OperationalError", "InterfaceError") for c in type(exc).__mro__)


def passenger_upsert_sql(cols) -> str:
    """INSERT ... ON CONFLICT (ticket) DO UPDATE SET <only the columns this op carries> (C-13)."""
    cols = list(cols)
    sets = [f"{c} = EXCLUDED.{c}" for c in cols if c not in INSERT_ONLY_COLUMNS]
    sets.append("updated_at = now()")
    return (f"INSERT INTO helm.lounge_passengers ({', '.join(cols)}) VALUES %s "
            f"ON CONFLICT (ticket) DO UPDATE SET {', '.join(sets)}")


def coalesce_ops(ops):
    """-> (passenger rows {ticket: merged row}, minute rows {key tuple: vals}). Several ops for one
    ticket in one batch become one row of merged columns, later ops winning in op order; ops with
    no ticket or an unknown state are returned in `bad` (logged + counted by the caller)."""
    rows, minutes, bad = {}, {}, []
    for op in ops:
        if not isinstance(op, dict):
            bad.append(op)
            continue
        kind = op.get("op")
        if kind == "passenger":
            row = op.get("row")
            if not isinstance(row, dict):
                row = {}
            t = row.get("ticket")
            st = row.get("state")
            if not t or (st is not None and st not in DB_STATES):
                bad.append(op)
                continue
            merged = rows.setdefault(t, {})
            merged.update({k: v for k, v in row.items() if k in PASSENGER_COLUMNS})
        elif kind == "minute":
            key = tuple(op.get("key") or ())
            if len(key) != len(MINUTE_KEY):
                bad.append(op)
                continue
            cur = minutes.setdefault(key, {c: 0 for c in MINUTE_VALS})
            for c in MINUTE_VALS:
                cur[c] = max(int(cur[c]), int((op.get("vals") or {}).get(c) or 0))
        else:
            bad.append(op)
    return rows, minutes, bad


def _sql_value(col, v):
    if col in JSONB_COLUMNS and v is not None and not isinstance(v, str):
        return _json.dumps(v, default=str)
    return v


class LoungeWriter:
    """helm-lounge-writer. The request path calls put() only (put_nowait; never blocks); bag submit
    calls write_sync() (one upsert, spool + fsync fallback). run() is the thread body.

    pool_factory() -> object with getconn() / putconn(conn, close=False) (psycopg2
    ThreadedConnectionPool(1, 4)); execute_values(cur, sql, rows) (psycopg2.extras). Both are
    injected, so this class is tested against a fake connection that records SQL and can raise."""

    def __init__(self, *, boot_id, pool_factory, execute_values, spool_path, enabled=lambda: True,
                 log=None, alarm=None, version=None, spool_max_bytes=256 << 20, queue_max=20000,
                 batch_ms=200, retention_days=lambda: 90, bag_retention_days=lambda: 30,
                 max_attempts=lambda: 3, post_boot=None, is_conn_error=None, clock=time.time,
                 mono=time.monotonic, down_alarm_s=900.0):
        self.boot_id = str(boot_id)
        self._pool_factory, self._execute_values = pool_factory, execute_values
        self.spool_path, self.spool_max_bytes = spool_path, int(spool_max_bytes)
        self.enabled, self._log, self._alarm = enabled, (log or (lambda ev: None)), alarm
        self.version = version
        self.q = _queue.Queue(maxsize=max(1, int(queue_max)))
        self.batch_s = max(0.01, float(batch_ms) / 1000.0)
        self._retention_days, self._bag_retention_days = retention_days, bag_retention_days
        self._max_attempts, self.post_boot = max_attempts, post_boot
        self._is_conn_error = is_conn_error or default_is_conn_error
        self._clock, self._mono, self.down_alarm_s = clock, mono, float(down_alarm_s)
        self._pool = None
        self._pool_lock = _threading.Lock()     # the writer thread and bag submit may race to build it
        self._lock = _threading.Lock()          # stats + state
        self._spool_lock = _threading.Lock()    # spool append vs replay/truncate
        self._stop = _threading.Event()
        self.booted = False
        self.up = None                          # None = never tried, True, False
        self._down_since = None                 # mono
        self._down_since_wall = None
        self._down_alarmed = False
        self._last_attempt = None
        self._spool_pending = False
        self._minutes, self._minutes_dirty = {}, set()
        self._last_minute_flush = self._mono()
        self._last_retention = None
        self._last_drop_log = None
        self.idle_s = 1.0                       # queue wait per loop (flag, minute flush, retention checks)
        self.stats = {"queued_total": 0, "written_rows_total": 0, "batches_total": 0,
                      "dropped_total": 0, "spooled_ops_total": 0, "spool_dropped_total": 0,
                      "spool_errors_total": 0, "replayed_ops_total": 0, "spool_bad_lines_total": 0,
                      "down_total": 0, "row_errors_total": 0, "bad_ops_total": 0,
                      "retention_deleted_total": 0, "boot_recovery": None, "last_error": None,
                      "spool_depth": self._spool_count()}

    # ------------------------------------------------------------ request side ----
    def put(self, op) -> bool:
        """Request path: never blocks. A full queue drops a LIVE op (counted, logged once a minute)
        and spools a durable (bag) op instead. The caller checked the DB flag first (§3.8)."""
        try:
            self.q.put_nowait(op)
            with self._lock:
                self.stats["queued_total"] += 1
            return True
        except _queue.Full:
            if isinstance(op, dict) and op.get("durable"):
                return self.spool_append([op], fsync=True)
            self._dropped(1, "queue_full")
            return False

    def _dropped(self, n, why):
        now = self._mono()
        with self._lock:
            self.stats["dropped_total"] += n
            total = self.stats["dropped_total"]
            log_it = self._last_drop_log is None or now - self._last_drop_log >= DROP_LOG_EVERY_S
            if log_it:
                self._last_drop_log = now
        if log_it:
            self._log({"event": "lounge_queue_dropped", "error_id": "HELM-LOUNGE-DB-DOWN",
                       "why": why, "dropped_total": total, "queue_max": self.q.maxsize})

    def write_sync(self, op):
        """Bag submit (§3.8: bags are never dropped): one upsert now; on any failure the op is
        appended to the spool with fsync. -> "db" | "spool" | None (spool write failed too)."""
        try:
            self._apply([op], isolate=False)
            return "db"
        except Exception as exc:  # noqa: BLE001 — logged + counted, then the durable spool
            self._note_error("write_sync", exc)
            if self._is_conn_error(exc):
                self._mark_down(exc)
            return "spool" if self.spool_append([op], fsync=True) else None

    # ------------------------------------------------------------------ spool -----
    def _spool_count(self) -> int:
        try:
            with open(self.spool_path, "rb") as f:
                return sum(1 for line in f if line.strip())
        except OSError:
            return 0

    def spool_append(self, ops, fsync=False) -> bool:
        """Append ops, one JSON per line, file mode 0600 (it can hold bag prompts; the directory is
        0755). At the size cap live ops are dropped (counted) and durable ops still spool."""
        ops = [o for o in ops if isinstance(o, dict)]
        if not ops:
            return True
        with self._spool_lock:
            try:
                size = _os.path.getsize(self.spool_path)
            except OSError:
                size = 0
            if size >= self.spool_max_bytes:
                keep = [o for o in ops if o.get("durable")]
                n_drop = len(ops) - len(keep)
                if n_drop:
                    with self._lock:
                        self.stats["spool_dropped_total"] += n_drop
                    self._dropped(n_drop, "spool_full")
                ops = keep
                if not ops:
                    return False
            data = "".join(_json.dumps(o, default=str, separators=(",", ":")) + "\n" for o in ops).encode()
            try:
                fd = _os.open(self.spool_path, _os.O_WRONLY | _os.O_CREAT | _os.O_APPEND, 0o600)
                try:
                    _os.fchmod(fd, 0o600)          # a pre-existing wider file is narrowed too
                    _os.write(fd, data)
                    if fsync:
                        _os.fsync(fd)
                finally:
                    _os.close(fd)
            except OSError as exc:
                with self._lock:
                    self.stats["spool_errors_total"] += 1
                self._log({"event": "lounge_spool_error", "error_id": "HELM-LOUNGE-DB-DOWN",
                           "error": f"{type(exc).__name__}: {redact(exc)}", "ops": len(ops)})
                return False
            self._spool_pending = True
            with self._lock:
                self.stats["spooled_ops_total"] += len(ops)
                self.stats["spool_depth"] += len(ops)
        return True

    def _replay(self, conn) -> int:
        """Spool -> DB in file order, one transaction, then truncate. Upserts: a partial earlier
        replay is harmless. Held under the spool lock so no append lands between read and truncate."""
        with self._spool_lock:
            try:
                with open(self.spool_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            except FileNotFoundError:
                self._spool_pending = False
                return 0
            ops, bad = [], 0
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    ops.append(_json.loads(line))
                except ValueError:
                    bad += 1
            if ops:
                self._apply_on_conn(conn, ops, isolate=True)
            _os.truncate(self.spool_path, 0)
            self._spool_pending = False
            with self._lock:
                self.stats["replayed_ops_total"] += len(ops)
                self.stats["spool_bad_lines_total"] += bad
                self.stats["spool_depth"] = 0
        if bad:
            self._log({"event": "lounge_spool_bad_lines", "error_id": "HELM-LOUNGE-DB-DOWN", "lines": bad})
        return len(ops)

    # -------------------------------------------------------------- database ------
    def _getconn(self):
        with self._pool_lock:
            if self._pool is None:
                self._pool = self._pool_factory()
            pool = self._pool
        return pool.getconn()

    def query(self, sql, params=()):
        """One read on its own pooled connection (bag GET read-through). Raises on failure."""
        conn = self._getconn()
        bad = False
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            rows = cur.fetchall()
            conn.commit()
            return rows
        except Exception as exc:
            bad = self._is_conn_error(exc)
            raise
        finally:
            self._putconn(conn, bad=bad)

    def _putconn(self, conn, bad=False):
        try:
            if self._pool is not None:
                self._pool.putconn(conn, close=bad)
        except Exception as exc:  # noqa: BLE001 — a broken pool is rebuilt on the next connect; logged
            self._note_error("putconn", exc)
            self._pool = None

    def _apply(self, ops, isolate=True):
        conn = self._getconn()
        bad = False
        try:
            self._apply_on_conn(conn, ops, isolate=isolate)
        except Exception as exc:
            bad = self._is_conn_error(exc)
            raise
        finally:
            self._putconn(conn, bad=bad)

    def _exec_batch(self, cur, rows, minutes):
        n = 0
        groups = {}
        for t, row in rows.items():
            row = dict(row)
            row["ticket"] = t
            row.setdefault("helm_boot_id", self.boot_id)
            cols = ("ticket",) + tuple(sorted(c for c in row if c != "ticket"))
            groups.setdefault(cols, []).append(tuple(_sql_value(c, row.get(c)) for c in cols))
        for cols, vals in groups.items():
            self._execute_values(cur, passenger_upsert_sql(cols), vals)
            n += len(vals)
        if minutes:
            vals = [tuple(k) + tuple(int(v[c]) for c in MINUTE_VALS) for k, v in minutes.items()]
            self._execute_values(cur, MINUTE_UPSERT_SQL, vals)
            n += len(vals)
        return n

    def _apply_on_conn(self, conn, ops, isolate=True):
        """One transaction for the batch. A data error (not a connection error) rolls back and, with
        isolate=True, retries op by op so one bad op cannot wedge the batch: the failing op is
        logged (ticket + exception class, never values) and counted, then dropped."""
        rows, minutes, bad = coalesce_ops(ops)
        if bad:
            with self._lock:
                self.stats["bad_ops_total"] += len(bad)
            self._log({"event": "lounge_db_bad_op", "error_id": "HELM-LOUNGE-STATE", "ops": len(bad)})
        if not rows and not minutes:
            return 0
        try:
            cur = conn.cursor()
            n = self._exec_batch(cur, rows, minutes)
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001,S110 — the original error below is what matters
                pass
            if self._is_conn_error(exc) or not isolate:
                raise
            n = 0
            singles = [({t: r}, {}) for t, r in rows.items()] + [({}, {k: v}) for k, v in minutes.items()]
            for r1, m1 in singles:
                try:
                    cur = conn.cursor()
                    n += self._exec_batch(cur, r1, m1)
                    conn.commit()
                except Exception as exc1:
                    try:
                        conn.rollback()
                    except Exception:  # noqa: BLE001,S110 — reported through exc1 below
                        pass
                    if self._is_conn_error(exc1):
                        raise
                    with self._lock:
                        self.stats["row_errors_total"] += 1
                    self._log({"event": "lounge_db_row_error", "error_id": "HELM-LOUNGE-STATE",
                               "ticket": next(iter(r1), None), "error_class": type(exc1).__name__})
        with self._lock:
            self.stats["written_rows_total"] += n
            self.stats["batches_total"] += 1
        return n

    def _boot(self, conn):
        """Boot order (C-13): (1) spool replay, (2) boot row, (3) recovery (live -> lost; bags from
        another boot -> queued, attempts+1, new boot id; then over the cap -> parked), (4) counts
        into the boot row + one lounge_restart_recovery line. Once per process."""
        replayed = self._replay(conn)
        cur = conn.cursor()
        cur.execute(BOOT_INSERT_SQL, (self.boot_id, self.version))
        cur.execute(RECOVER_LIVE_SQL, (self.boot_id,))
        lost = max(0, int(getattr(cur, "rowcount", 0) or 0))
        cur.execute(RECOVER_BAGS_SQL, (self.boot_id, self.boot_id))
        requeued = max(0, int(getattr(cur, "rowcount", 0) or 0))
        cur.execute(PARK_BAGS_SQL, (self.boot_id, int(self._max_attempts())))
        parked = max(0, int(getattr(cur, "rowcount", 0) or 0))
        cur.execute(BOOT_COUNTS_SQL, (lost, requeued, parked, self.boot_id))
        conn.commit()
        self.booted = True
        rec = {"lost_live": lost, "requeued_bags": requeued, "parked_bags": parked,
               "spooled_ops_replayed": replayed, "boot_id": self.boot_id}
        with self._lock:
            self.stats["boot_recovery"] = rec
        self._log({"event": "lounge_restart_recovery", **rec})
        if self.post_boot is not None:
            try:
                self.post_boot(conn)
            except Exception as exc:  # noqa: BLE001 — bag index load failure: logged + counted, boot stands
                self._note_error("post_boot", exc)
                self._log({"event": "lounge_db_post_boot_error", "error_id": "HELM-LOUNGE-DB-DOWN",
                           "error": f"{type(exc).__name__}: {redact(exc)}"})

    def _note_error(self, where, exc):
        with self._lock:
            self.stats["last_error"] = {"where": where, "error": f"{type(exc).__name__}: {redact(exc)}",
                                        "at": iso_utc(self._clock())}

    def _mark_down(self, exc):
        first = False
        with self._lock:
            if self.up is not False:
                first = True
                self.up = False
                self._down_since, self._down_since_wall = self._mono(), self._clock()
                self._down_alarmed = False
                self.stats["down_total"] += 1
        if first:
            self._log({"event": "lounge_db_down", "error_id": "HELM-LOUNGE-DB-DOWN",
                       "error": f"{type(exc).__name__}: {redact(exc)}",
                       "spool_depth": self.stats["spool_depth"]})

    def _mark_up(self, replayed):
        was_down = False
        with self._lock:
            was_down = self.up is False
            self.up = True
            self._down_since = self._down_since_wall = None
        if was_down:
            self._log({"event": "lounge_db_up", "spooled_ops_replayed": replayed})

    def _connect_ready(self) -> bool:
        """Boot (first connection) or replay a pending spool. False = DB not usable this batch."""
        if self.up and self.booted and not self._spool_pending:
            return True
        now = self._mono()
        if self.up is False and self._last_attempt is not None and now - self._last_attempt < DOWN_RETRY_S:
            return False
        self._last_attempt = now
        conn = None
        try:
            conn = self._getconn()
            replayed = 0
            if not self.booted:
                n0 = self.stats["replayed_ops_total"]
                self._boot(conn)
                replayed = self.stats["replayed_ops_total"] - n0
            elif self._spool_pending:
                replayed = self._replay(conn)
            self._putconn(conn)
            self._mark_up(replayed)
            return True
        except Exception as exc:  # noqa: BLE001 — Postgres down: logged once, counted, spool takes over
            self._note_error("connect", exc)
            if conn is not None:
                self._putconn(conn, bad=True)
            if self._is_conn_error(exc):
                self._mark_down(exc)
            else:
                self._log({"event": "lounge_db_boot_error", "error_id": "HELM-LOUNGE-DB-DOWN",
                           "error": f"{type(exc).__name__}: {redact(exc)}"})
                self._mark_down(exc)
            return False

    # ------------------------------------------------------------ the thread ------
    def _agg_minute(self, op):
        key = tuple(op.get("key") or ())
        if len(key) != len(MINUTE_KEY):
            return
        cur = self._minutes.setdefault(key, {c: 0 for c in MINUTE_VALS})
        cur["arrived"] += 1
        cur["served"] += 1 if op.get("served") else 0
        cur["left_count"] += 1 if op.get("left") else 0
        w = int(op.get("wait_ms") or 0)
        cur["wait_ms_sum"] += w
        cur["wait_ms_max"] = max(cur["wait_ms_max"], w)
        self._minutes_dirty.add(key)

    def _minute_ops(self, now_wall):
        ops = [{"op": "minute", "key": [iso_utc(k[0]), *k[1:]], "vals": dict(self._minutes[k])}
               for k in sorted(self._minutes_dirty, key=str)]
        self._minutes_dirty.clear()
        for k in [k for k in self._minutes if float(k[0]) < now_wall - MINUTE_KEEP_S]:
            self._minutes.pop(k, None)
        return ops

    def _maybe_alarm_down(self):
        if self.up is not False or self._down_since is None or self._down_alarmed:
            return
        if self._mono() - self._down_since >= self.down_alarm_s:
            self._down_alarmed = True
            if self._alarm is not None:
                self._alarm(f"HELM lounge DB down for {int(self.down_alarm_s // 60)}+ min; rows spool to "
                            f"{self.spool_path} ({self.stats['spool_depth']} ops). Check /v1/pressure.lounge_db.",
                            "helm-lounge-db-down")

    def retention(self, conn):
        """Hourly (LEAN: no fifth timer): delete in <= 5,000-row batches, at most 20 per table per pass."""
        out = {}
        for name, days in (("live", self._retention_days()), ("bags", self._bag_retention_days()),
                           ("minutes", MINUTES_RETENTION_DAYS)):
            total = 0
            for _ in range(RETENTION_MAX_LOOPS):
                cur = conn.cursor()
                cur.execute(RETENTION_SQL[name], (int(days),))
                n = max(0, int(getattr(cur, "rowcount", 0) or 0))
                conn.commit()
                total += n
                if n < RETENTION_BATCH:
                    break
            out[name] = total
        with self._lock:
            self.stats["retention_deleted_total"] += sum(out.values())
        if any(out.values()):
            self._log({"event": "lounge_retention", **{f"{k}_deleted": v for k, v in out.items()}})
        return out

    def tick(self, ops):
        """One batch: aggregate minute increments, flush minute totals once a minute, then write
        (or spool when the DB is not usable). Also the hourly retention pass."""
        now_m, now_w = self._mono(), self._clock()
        work = []
        for op in ops:
            if isinstance(op, dict) and op.get("op") == "minute_inc":
                self._agg_minute(op)
            else:
                work.append(op)
        if self._minutes_dirty and now_m - self._last_minute_flush >= MINUTE_FLUSH_S:
            self._last_minute_flush = now_m
            work.extend(self._minute_ops(now_w))
        need_db = bool(work) or not self.booted or self._spool_pending
        if need_db and not self._connect_ready():
            if work:
                self.spool_append(work)
            self._maybe_alarm_down()
            return
        if work:
            try:
                self._apply(work, isolate=True)
            except Exception as exc:  # noqa: BLE001 — connection lost mid-batch: down + spool, logged
                self._note_error("batch", exc)
                self._mark_down(exc)
                self.spool_append(work)
                return
        if self.up and (self._last_retention is None or now_m - self._last_retention >= RETENTION_EVERY_S):
            self._last_retention = now_m
            conn = None
            try:
                conn = self._getconn()
                self.retention(conn)
                self._putconn(conn)
            except Exception as exc:  # noqa: BLE001 — retention is housekeeping; logged + counted, retried next hour
                self._note_error("retention", exc)
                if conn is not None:
                    self._putconn(conn, bad=self._is_conn_error(exc))
                self._log({"event": "lounge_retention_error", "error": f"{type(exc).__name__}: {redact(exc)}"})

    def _gather(self, first_timeout=1.0):
        ops = []
        try:
            ops.append(self.q.get(timeout=first_timeout))
        except _queue.Empty:
            return ops
        end = self._mono() + self.batch_s
        while len(ops) < 5000:
            rem = end - self._mono()
            if rem <= 0:
                break
            try:
                ops.append(self.q.get(timeout=rem))
            except _queue.Empty:
                break
        return ops

    def drain(self):
        ops = []
        while True:
            try:
                ops.append(self.q.get_nowait())
            except _queue.Empty:
                return ops

    def run(self):
        """Thread body. HELM_LOUNGE_DB_ENABLED is read per batch (hot): off = write what is queued,
        then exit (reload_config starts it again when the flag returns; no second recovery)."""
        self._log({"event": "lounge_writer_start", "boot_id": self.boot_id})
        while not self._stop.is_set():
            if not self.enabled():
                left = self.drain()
                if left:            # write what was queued before the flag went off; no new connection otherwise
                    self.tick(left)
                self._log({"event": "lounge_writer_stop", "reason": "flag_off"})
                return
            try:
                self.tick(self._gather(self.idle_s))
            except Exception as exc:  # noqa: BLE001 — the writer never dies on one bad batch; logged + counted
                self._note_error("tick", exc)
                self._log({"event": "lounge_writer_error", "error_id": "HELM-LOUNGE-DB-DOWN",
                           "error": f"{type(exc).__name__}: {redact(exc)}"})
                time.sleep(0.5)

    def stop(self):
        self._stop.set()

    def status(self) -> dict:
        with self._lock:
            st = dict(self.stats)
            st.update({"up": self.up, "booted": self.booted, "queue_depth": self.q.qsize(),
                       "queue_max": self.q.maxsize,
                       "down_since": iso_utc(self._down_since_wall) if self._down_since_wall else None,
                       "spool_path": self.spool_path})
        return st


# ============================================================ checked bags (O-6) ====
# Brief §3.7 (C-14, C-15, N-18), I8. BagStore = the in-memory bag index (loaded at boot from
# helm.lounge_passengers, written back through the LoungeWriter as durable ops). The proxy owns the
# HTTP surface, the dispatcher thread and the per-bag threads; everything decidable without the
# proxy lives here: the picker (priority, arrived), the P7 idle rule, outcome classes, the
# idempotency index, callback allow-list checks and the pinned-IP callback sender.

import http.client as _http_client
import ipaddress as _ipaddress
import socket as _socket
import ssl as _ssl
import urllib.parse as _urlparse

BAG_OPEN = frozenset({"queued", "held", "boarded"})
BAG_DONE = frozenset({"served", "collected", "cancelled", "expired", "parked"})
BAG_RETRY_BACKOFF_S = 60.0
CALLBACK_TIMEOUT_S = 10.0
CALLBACK_DELAYS_S = (10.0, 30.0, 90.0)
BAG_RETRY_DEFER_ERRORS = frozenset({"helm_isolation_active", "helm_forwarding_off", "HELM_MEMFIT_DEFER",
                                    "HELM_CONTIG_DEFER", "HELM_MEM_CONTIG_SHORT"})


def parse_allow(raw) -> frozenset:
    """HELM_BAGS_CALLBACK_ALLOW: comma/space separated exact host:port pairs (default empty)."""
    out = set()
    for tok in _re.split(r"[,\s]+", str(raw or "").strip()):
        if tok and ":" in tok:
            host, _, port = tok.rpartition(":")
            if host and port.isdigit():
                out.add(f"{host.lower()}:{int(port)}")
    return frozenset(out)


def callback_check(url, allow, refused_ports):
    """-> (ok, reason, (host, port, scheme) | None). Exact host:port pairs only (C-15): an empty
    allow list refuses every callback; HELM's own port and every Ollama port are refused even when
    listed; userinfo is refused; the port must be explicit."""
    if not allow:
        return False, "callbacks_disabled", None
    try:
        u = _urlparse.urlsplit(str(url))
        port = u.port
    except ValueError:
        return False, "bad_url", None
    if u.scheme not in ("http", "https") or not u.hostname or port is None or u.username or u.password:
        return False, "bad_url", None
    host = u.hostname.lower()
    if port in set(refused_ports or ()):
        return False, "port_refused", None
    if f"{host}:{port}" not in allow:
        return False, "not_allowed", None
    return True, "ok", (host, port, u.scheme)


def resolve_once(host, port, resolver=None):
    """Resolve the callback host ONCE; the connection goes to this IP (no re-resolve). Link-local,
    multicast, unspecified and reserved addresses are refused. -> ip | None."""
    resolver = resolver or _socket.getaddrinfo
    try:
        infos = resolver(host, port, 0, _socket.SOCK_STREAM)
    except OSError:
        return None
    for info in infos:
        ip = info[4][0]
        try:
            a = _ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_link_local or a.is_multicast or a.is_unspecified or a.is_reserved:
            continue
        return ip
    return None


class _PinnedHTTP(_http_client.HTTPConnection):
    def __init__(self, ip, host, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self._pin_ip = ip

    def connect(self):
        self.sock = _socket.create_connection((self._pin_ip, self.port), self.timeout)


class _PinnedHTTPS(_http_client.HTTPSConnection):
    def __init__(self, ip, host, port, timeout):
        self._pin_ctx = _ssl.create_default_context()      # certificate checked against the HOST name
        super().__init__(host, port, timeout=timeout, context=self._pin_ctx)
        self._pin_ip = ip

    def connect(self):
        sock = _socket.create_connection((self._pin_ip, self.port), self.timeout)
        self.sock = self._pin_ctx.wrap_socket(sock, server_hostname=self.host)


def callback_post(url, body, ip, timeout=CALLBACK_TIMEOUT_S, conn_factory=None):
    """One POST to the pre-resolved IP with Host = the URL host. http.client never follows a
    redirect; any 3xx is a failure. -> HTTP status (int) or raises OSError/HTTPException."""
    u = _urlparse.urlsplit(url)
    factory = conn_factory or (lambda ip_, h, p, t, scheme: (_PinnedHTTPS if scheme == "https" else _PinnedHTTP)(ip_, h, p, t))
    conn = factory(ip, u.hostname, u.port, timeout, u.scheme)
    try:
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        data = _json.dumps(body, default=str).encode()
        conn.request("POST", path, body=data, headers={"Content-Type": "application/json"})
        return conn.getresponse().status
    except _http_client.HTTPException as exc:
        raise OSError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def callback_body(bag) -> dict:
    """Never includes `request` (C-15)."""
    out = {"ticket": bag["ticket"], "state": bag["state"], "response_status": bag.get("response_status")}
    if bag.get("response") is not None:
        out["response"] = bag["response"]
    return out


def bag_outcome(status, resp, cancelled=False, has_deadline=False):
    """Brief §3.7 outcome classes -> (kind, reason). kind: served | expired | cancelled | retry.
    Retryable: 503 isolation (TESTING/OFF must never finalise a bag) and memfit/contig defer
    always; 429/5xx only for a bag without a deadline. Terminal: 2xx, other 4xx (stored as error),
    504 HELM_DEADLINE from the bag's own deadline (expired)."""
    r = resp if isinstance(resp, dict) else {}
    err = r.get("error")
    if cancelled or (status == 499 and err == "CLIENT_GONE"):
        return "cancelled", "cancel"
    if status == 504 and err == "HELM_DEADLINE":
        return "expired", "deadline"
    if isinstance(status, int) and 200 <= status < 300:
        return "served", None
    if status == 503 and err in BAG_RETRY_DEFER_ERRORS:
        return "retry", str(err)
    if status == 429 or (isinstance(status, int) and status >= 500):
        return ("served", "error") if has_deadline else ("retry", f"http_{status}")
    return "served", "error"


class BagStore:
    """In-memory bag index. Thread-safe; `cond` is notified on every change (dispatcher wake +
    GET long-poll). `persist(op)` sends a durable op to the writer (the proxy wraps it in the
    flag-checked _lounge_db_put)."""

    def __init__(self, *, persist=None, log=None, clock=time.time, mono=time.monotonic, max_retries=lambda: 30):
        self.lock = _threading.RLock()
        self._max_retries = max_retries   # review R-2: retry outcomes before a bag parks (in-memory count)
        self.cond = _threading.Condition(self.lock)
        self.bags = {}
        self.idem = {}
        self._persist = persist or (lambda op: None)
        self._log = log or (lambda ev: None)
        self._clock, self._mono = clock, mono
        self._seq = 0
        self.stats = {"submitted_total": 0, "served_total": 0, "retry_total": {}, "parked_total": 0,
                      "cancelled_total": 0, "expired_total": 0, "collected_total": 0,
                      "callback_sent_total": 0, "callback_failed_total": 0, "loaded_total": 0}

    # --------------------------------------------------------------- rows ----------
    @staticmethod
    def row(bag, *cols):
        base = {"ticket": bag["ticket"], "kind": BAG, "state": bag["state"], "priority": bag["priority"],
                "path": "/v1/bags"}
        for c in cols:
            v = bag.get(c)
            if c.endswith("_at") and isinstance(v, (int, float)) and not isinstance(v, bool):
                v = iso_utc(v)
            base[c] = v
        return base

    def _emit(self, bag, *cols):
        self._persist({"op": "passenger", "durable": True, "row": self.row(bag, *cols)})

    def new_bag(self, *, ticket, agent_id, priority, request, deadline_at=None, callback_url=None,
                idempotency_key=None, id_source=None, app_id=None):
        with self.lock:
            self._seq += 1
            return {"ticket": ticket, "kind": BAG, "state": "queued", "priority": int(priority),
                    "agent_id": agent_id, "id_source": id_source, "app_id": app_id, "request": request,
                    "arrived_at": self._clock(), "deadline_at": deadline_at, "callback_url": callback_url,
                    "callback_state": None, "idempotency_key": idempotency_key, "attempts": 0,
                    "retries": 0, "not_before": 0.0, "boarded_at": None, "served_at": None, "left_at": None,
                    "left_reason": None, "response_status": None, "response": None, "error": None,
                    "seq": self._seq, "in_flight": False, "cancel": _threading.Event(), "model_key": None}

    def submit_op(self, bag):
        return {"op": "passenger", "durable": True,
                "row": self.row(bag, "agent_id", "id_source", "app_id", "request", "arrived_at", "deadline_at",
                                "callback_url", "idempotency_key", "attempts")}

    def find_idem(self, agent_id, key):
        if not key:
            return None
        with self.lock:
            return self.idem.get((agent_id, key))

    def add(self, bag):
        with self.cond:
            self.bags[bag["ticket"]] = bag
            if bag.get("idempotency_key"):
                self.idem[(bag["agent_id"], bag["idempotency_key"])] = bag["ticket"]
            self.stats["submitted_total"] += 1
            self.cond.notify_all()

    def get(self, ticket):
        with self.lock:
            return self.bags.get(ticket)

    def position(self, bag):
        with self.lock:
            return 1 + sum(1 for b in self.bags.values() if b["state"] == "queued" and b["priority"] ==
                           bag["priority"] and (b["arrived_at"], b["seq"]) < (bag["arrived_at"], bag["seq"]))

    # ------------------------------------------------------------ dispatcher ------
    def pick(self, max_inflight, idle, p7_idle_only=True, p7_concurrency=1, now=None):
        """Bags to start now, best first by (priority, arrived_at, seq), never more in flight than
        max_inflight. I8: a P7 bag starts only on an idle observation (`idle` is that observation),
        at most p7_concurrency P7 bags in flight at a time. Marks the picked bags in_flight."""
        now = self._mono() if now is None else now
        with self.lock:
            inflight = sum(1 for b in self.bags.values() if b["in_flight"])
            p7_in = sum(1 for b in self.bags.values() if b["in_flight"] and b["priority"] >= 7)
            cands = sorted((b for b in self.bags.values()
                            if b["state"] == "queued" and not b["in_flight"] and b["not_before"] <= now
                            and not b["cancel"].is_set()),
                           key=lambda b: (b["priority"], b["arrived_at"], b["seq"]))
            out = []
            for b in cands:
                if inflight >= max_inflight:
                    break
                if b["priority"] >= 7 and p7_idle_only:
                    if not idle or p7_in >= p7_concurrency:
                        continue
                    p7_in += 1
                b["in_flight"] = True
                inflight += 1
                out.append(b)
            return out

    def note(self, ticket, state, **cols):
        """The bag's own passage through the gates (held / boarded / queued after a hold)."""
        with self.cond:
            b = self.bags.get(ticket)
            if b is None or b["state"] in BAG_DONE:
                return False
            if state == "boarded":
                b["boarded_at"] = self._clock()
            if cols.get("model_key"):
                b["model_key"] = cols["model_key"]
            b["state"] = state
            self._emit(b, "boarded_at") if state == "boarded" else self._emit(b)
            self.cond.notify_all()
            return True

    def finish(self, ticket, status, resp, cancelled=False):
        """One boarding attempt ended. -> outcome kind. Retry -> queued, not_before = now + 60 s,
        attempts unchanged (only a restart increments attempts, C-13). review R-2: every retry outcome
        counts `retries` (in memory; a restart resets it, the restart path has its own `attempts`
        cap); at max_retries() the bag parks (left_reason max_retries) instead of retrying forever on
        a permanent 503 (lane_blocked, forced model unavailable, price cap, cloud escape)."""
        with self.cond:
            b = self.bags.get(ticket)
            if b is None:
                return None
            b["in_flight"] = False
            kind, reason = bag_outcome(status, resp, cancelled or b["cancel"].is_set(),
                                       b.get("deadline_at") is not None)
            now = self._clock()
            if kind == "retry":
                b["retries"] = b.get("retries", 0) + 1
            if kind == "retry" and b["retries"] >= self._max_retries():
                kind = "parked"
                b["state"], b["left_at"], b["left_reason"] = "parked", now, "max_retries"
                b["response_status"] = status
                b["error"] = resp
                self.stats["parked_total"] += 1
                self._emit(b, "left_at", "left_reason", "response_status", "error")
                ev = {"event": "bag_parked", "error_id": "HELM-BAG-PARKED", "ticket": ticket,
                      "reason": "max_retries", "retries": b["retries"], "status": status,
                      "error": (resp.get("error") if isinstance(resp, dict) else str(resp)[:200])}
            elif kind == "retry":
                b["state"], b["not_before"] = "queued", self._mono() + BAG_RETRY_BACKOFF_S
                b["response_status"] = status
                r = self.stats["retry_total"]
                r[reason] = r.get(reason, 0) + 1
                self._emit(b, "response_status")
                ev = {"event": "bag_retry", "ticket": ticket, "reason": reason, "status": status}
            elif kind == "served":
                b["state"], b["served_at"], b["response_status"] = "served", now, status
                if reason == "error":
                    b["error"] = resp if isinstance(resp, dict) else {"body": str(resp)[:500]}
                else:
                    b["response"] = resp
                self.stats["served_total"] += 1
                self._emit(b, "served_at", "response_status", "response", "error")
                ev = {"event": "bag_served", "ticket": ticket, "status": status, "error": reason == "error"}
            else:
                b["state"], b["left_at"], b["left_reason"] = kind, now, (
                    "cancelled" if kind == "cancelled" else "expired")
                b["response_status"] = status
                self.stats[f"{kind}_total"] += 1
                self._emit(b, "left_at", "left_reason", "response_status")
                ev = {"event": f"bag_{kind}", "ticket": ticket, "status": status}
            self.cond.notify_all()
        self._log({**ev, "agent_id": b["agent_id"], "lounge": f"P{b['priority']}"})
        return kind

    def cancel(self, ticket):
        """DELETE: queued|held -> cancelled (an in-flight bag's thread sees its flag through
        _client_gone() and finishes as cancelled). -> (http status, state)."""
        with self.cond:
            b = self.bags.get(ticket)
            if b is None:
                return 404, None
            if b["state"] not in ("queued", "held"):
                return 409, b["state"]
            b["cancel"].set()
            if not b["in_flight"]:
                b["state"], b["left_at"], b["left_reason"] = "cancelled", self._clock(), "cancelled"
                self.stats["cancelled_total"] += 1
                self._emit(b, "left_at", "left_reason")
            self.cond.notify_all()
            return 200, "cancelled"

    def collect(self, ticket):
        with self.cond:
            b = self.bags.get(ticket)
            if b is None:
                return 404, None
            if b["state"] == "collected":
                return 200, b
            if b["state"] != "served":
                return 409, b
            b["state"] = "collected"
            self.stats["collected_total"] += 1
            self._emit(b)
            self.cond.notify_all()
        self._log({"event": "bag_collected", "ticket": ticket, "agent_id": b["agent_id"]})
        return 200, b

    def set_callback_state(self, ticket, state):
        with self.cond:
            b = self.bags.get(ticket)
            if b is None:
                return
            b["callback_state"] = state
            self.stats[f"callback_{state}_total"] += 1
            self._emit(b, "callback_state")

    def wait_change(self, ticket, timeout):
        """GET long-poll: wait until the bag leaves its open states or the timeout."""
        end = self._mono() + max(0.0, float(timeout))
        with self.cond:
            while True:
                b = self.bags.get(ticket)
                if b is None or b["state"] in BAG_DONE:
                    return b
                rem = end - self._mono()
                if rem <= 0:
                    return b
                self.cond.wait(timeout=rem)

    def waiting_for(self, model_key):
        """I10: queued|held bags whose last boarding went to model_key (a bag's model is known only
        once it has been routed; in-gate bags are already counted by the live registry)."""
        with self.lock:
            return sum(1 for b in self.bags.values()
                       if b["state"] in ("queued", "held") and not b["in_flight"] and b.get("model_key") == model_key)

    def public(self, bag, with_response=True):
        out = {"ticket": bag["ticket"], "state": bag["state"], "lounge": f"P{bag['priority']}",
               "arrived_at": iso_utc(bag.get("arrived_at")), "boarded_at": iso_utc(bag.get("boarded_at")),
               "served_at": iso_utc(bag.get("served_at")), "attempts": bag.get("attempts", 0),
               "retries": bag.get("retries", 0),
               "response_status": bag.get("response_status"), "callback_state": bag.get("callback_state")}
        if with_response and bag.get("response") is not None:
            out["response"] = bag["response"]
        if bag.get("error") is not None:
            out["error"] = bag["error"]
        return out

    def counts(self):
        with self.lock:
            out = {p: {"queued": 0, "boarded": 0, "parked": 0} for p in PRIORITIES}
            for b in self.bags.values():
                p = f"P{b['priority']}"
                if p not in out:
                    continue
                if b["state"] in ("queued", "held"):
                    out[p]["queued"] += 1
                elif b["state"] == "boarded":
                    out[p]["boarded"] += 1
                elif b["state"] == "parked":
                    out[p]["parked"] += 1
            return out

    # ------------------------------------------------------------- boot load -------
    def load(self, rows, idem_rows=(), boot_id=None, max_attempts=3):
        """post_boot: merge the DB's bags (after recovery) without overwriting newer in-memory
        entries. rows = dicts of columns (ticket, state, priority, agent_id, request, arrived_epoch,
        deadline_epoch, attempts, callback_url, callback_state, idempotency_key, response_status,
        response, error, helm_boot_id). Logs bag_parked for bags parked by THIS boot's recovery."""
        parked = []
        with self.cond:
            for r in rows:
                t = str(r.get("ticket") or "").replace("-", "")
                if not t or t in self.bags:
                    continue
                st = r.get("state")
                if st in ("held", "boarded"):          # recovery re-queues these; never trust an open boarding
                    st = "queued"
                self._seq += 1
                b = self.new_bag(ticket=t, agent_id=r.get("agent_id"), priority=int(r.get("priority") or 6),
                                 request=r.get("request") or {}, deadline_at=r.get("deadline_epoch"),
                                 callback_url=r.get("callback_url"), idempotency_key=r.get("idempotency_key"))
                b.update({"state": st, "attempts": int(r.get("attempts") or 0), "retries": 0,   # R-2: in memory
                          "arrived_at": float(r.get("arrived_epoch") or self._clock()),
                          "callback_state": r.get("callback_state"), "response_status": r.get("response_status"),
                          "response": r.get("response"), "error": r.get("error")})
                self.bags[t] = b
                self.stats["loaded_total"] += 1
                if b["idempotency_key"]:
                    self.idem.setdefault((b["agent_id"], b["idempotency_key"]), t)
                if st == "parked" and (boot_id is None or str(r.get("helm_boot_id")) == str(boot_id)) \
                        and b["attempts"] > max_attempts:
                    parked.append(b)
                    self.stats["parked_total"] += 1
            for agent, key, t in idem_rows:
                if key:
                    self.idem.setdefault((agent, key), str(t).replace("-", ""))
            self.cond.notify_all()
        for b in parked:
            self._log({"event": "bag_parked", "error_id": "HELM-BAG-PARKED", "ticket": b["ticket"],
                       "attempts": b["attempts"], "agent_id": b["agent_id"], "lounge": f"P{b['priority']}"})
        return len(parked)
