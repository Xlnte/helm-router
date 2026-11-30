#!/usr/bin/env python3
"""Outbound (OLB) panel snapshot writer for HELM (HELM-365, HELM 3.7).

Runs from helm-outbound-snapshot.timer every 30 s. Does ONE read-only SELECT per
source in config/outbound-sources.yaml and writes status/outbound.json (example_platform_core
response vocabulary: OK / DEGRADED / ERROR) for the static HELM pages. It is a
sidecar like null_events.py: helm-proxy-v2.py is not involved, so a dead Postgres,
a missing view or a stopped OLB can never touch routing.

Contract:
* Flag HELM_OUTBOUND_PANEL_ENABLED (env > helm.conf > false). OFF = write
  {"enabled": false} and return; psycopg2 is NOT imported, no connection is opened.
* Failure is visible by shape: panel_state and error are always present, dests is
  null (never []) when unknown, nothing is green unless the newest row is fresh.
* The DSN comes only from env HELM_OUTBOUND_RO_DSN (systemd EnvironmentFile=) and
  never appears in the JSON, logs or errors.
* Alerts (alertlib) cover HELM's own monitoring failing, not the OLB's state.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from decimal import Decimal

# HELM-495: defaults come from lib/config_paths (install dir, HELM_CONFIG_DIR, HELM_LOG), never a fixed path.
_HELM_HOME = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _HELM_HOME not in sys.path:
    sys.path.insert(0, _HELM_HOME)
from lib import config_paths as _config_paths  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("HELM_OUTBOUND_OUT", os.path.join(HERE, "outbound.json"))
SOURCES_PATH = os.environ.get(
    "HELM_OUTBOUND_SOURCES",
    os.path.join(os.path.dirname(HERE), "config", "outbound-sources.yaml"))
HELM_CONF = os.environ.get("HELM_CONF") or os.path.join(_config_paths.config_dir(), "helm.conf")   # HELM-495
DSN_VAR = "HELM_OUTBOUND_RO_DSN"
FLAG = "HELM_OUTBOUND_PANEL_ENABLED"

STATEMENT_TIMEOUT_MS = 2000
CONNECT_TIMEOUT_S = 3
SOURCE_ERROR_ALERT_AFTER = 5          # consecutive snapshots (2.5 min at 30 s)
WRITER_FAIL_ALERT_AFTER = 5
NODATA_ALERT_AFTER_S = 24 * 3600
ALERT_SOURCE = "helm-outbound-snapshot"

COLUMNS = (
    "client", "job_id", "job_label", "at", "dest", "state",
    "queued_p1", "queued_p2", "queued_p3", "queued_p4", "inflight", "granted", "refused",
    "wait_p50_ms", "wait_p95_ms", "http_2xx", "http_403", "http_429", "http_5xx",
    "transport_err", "challenge", "gap_s", "concurrency", "breaker", "hold_until",
    "reason", "paid_usd",
)
_VIEW_RE = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")
_SEVERITY = {"red": 3, "yellow": 2, "unknown": 1, "green": 0}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _aware(dt):
    if dt is None or isinstance(dt, str):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _num(v):
    if v is None:
        return None
    if isinstance(v, Decimal):
        return float(v)
    return v


def flag_state(environ=None, conf_path: str | None = None) -> tuple[bool | None, str | None]:
    """env > helm.conf > default false. Returns (enabled, error).

    An UNREADABLE helm.conf with no env override is (None, "<why>"), never a silent
    "off" (review F-4): a panel that says "off" because its config file vanished
    or lost its permissions would hide a fault as a choice. A readable conf without the
    key is a real "off"."""
    environ = os.environ if environ is None else environ
    val = environ.get(FLAG)
    if val is None:
        path = conf_path or HELM_CONF
        try:
            with open(path) as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith(FLAG + "="):
                        val = line.split("=", 1)[1].split("#", 1)[0].strip().strip('"\'')
        except OSError as exc:
            return None, f"{FLAG} unset and {path} unreadable: {type(exc).__name__}: {exc.strerror or exc}"
    return str(val).strip().lower() in ("1", "true", "yes", "on"), None


def flag_enabled(environ=None, conf_path: str | None = None) -> bool:
    """True only when the flag is readable and on (unreadable conf counts as not on)."""
    return flag_state(environ, conf_path)[0] is True


def load_sources(path: str | None = None) -> list[dict]:
    path = path or SOURCES_PATH
    if not os.path.exists(path) and os.path.exists(path + ".example"):
        path = path + ".example"   # shipped template until the operator copies it
    import yaml  # lazy: only needed when the flag is on
    with open(path) as fh:
        doc = yaml.safe_load(fh) or {}
    out = []
    for s in doc.get("sources") or []:
        view = str(s.get("view", ""))
        if not _VIEW_RE.match(view):
            raise ValueError(f"source {s.get('client')!r}: view {view!r} is not schema.name")
        out.append({
            "client": str(s["client"]), "view": view,
            "label": str(s.get("label") or s["client"]),
            "stale_after_s": int(s.get("stale_after_s", 180)),
            "idle_after_s": int(s.get("idle_after_s", 1800)),
        })
    return out


# --------------------------------------------------------------------------- reading
class PgReader:
    """Read-only Postgres access. psycopg2 is imported only inside default_connect,
    so constructing nothing here touches it when the flag is off."""

    def __init__(self, connect=None, dsn_env=None):
        self._connect = connect or self.default_connect
        self._dsn_env = dsn_env
        self._conn = None

    @staticmethod
    def default_connect():
        dsn = os.environ.get(DSN_VAR)
        if not dsn:
            raise RuntimeError(f"{DSN_VAR} is not set")
        import psycopg2  # noqa: PLC0415 - lazy by contract (flag off = never imported)
        return psycopg2.connect(dsn, connect_timeout=CONNECT_TIMEOUT_S,
                                application_name="helm-outbound-snapshot")

    def _conn_get(self):
        if self._conn is None:
            conn = self._connect()
            conn.set_session(readonly=True, autocommit=True)
            self._conn = conn
        return self._conn

    def read(self, view: str) -> list[dict]:
        """One SELECT of the contract columns. Raises on any failure; caller classifies."""
        if not _VIEW_RE.match(view):
            raise ValueError("bad view name")
        conn = self._conn_get()
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
            cur.execute("SELECT " + ", ".join(COLUMNS) + " FROM " + view)
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001 - closing a dead connection is not news
                pass
            self._conn = None


def _err_text(exc: BaseException) -> str:
    """Exception class + first line of the message, DSN-free by construction
    (psycopg2 messages name relations/columns, not the connection string)."""
    msg = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    dsn = os.environ.get(DSN_VAR)
    if dsn:
        msg = msg.replace(dsn, "<dsn>")
    return f"{type(exc).__name__}: {msg}"[:300]


# --------------------------------------------------------------------------- building
def _dest(row: dict) -> dict:
    return {
        "dest": row.get("dest"), "state": (row.get("state") or "unknown").lower(),
        "queued": [_num(row.get(f"queued_p{i}")) for i in (1, 2, 3, 4)],
        "inflight": _num(row.get("inflight")), "granted": _num(row.get("granted")),
        "refused": _num(row.get("refused")),
        "wait_p50_ms": _num(row.get("wait_p50_ms")), "wait_p95_ms": _num(row.get("wait_p95_ms")),
        "http": {k: _num(row.get("http_" + k) if k[0].isdigit() else row.get(k))
                 for k in ("2xx", "403", "429", "5xx", "transport_err", "challenge")},
        "gap_s": _num(row.get("gap_s")), "concurrency": _num(row.get("concurrency")),
        "breaker": row.get("breaker"), "hold_until": _iso(row.get("hold_until")),
        "reason": row.get("reason"), "paid_usd": _num(row.get("paid_usd")),
        "at": _iso(row.get("at")),
    }


def _client_entry(src: dict, rows, error, now: datetime, prev: dict) -> dict:
    entry = {
        "client": src["client"], "label": src["label"], "panel_state": None,
        "worst_state": None, "newest_row_at": None, "age_s": None,
        "job_id": None, "job_label": None, "error": None, "dests": None,
        "queued_sum": None, "paid_usd_total": None,
        "consecutive_failures": 0, "failures_total": int(prev.get("failures_total") or 0),
        "nodata_since": None,
    }
    if error is not None:
        entry["panel_state"] = "SOURCE_ERROR"
        entry["error"] = error
        entry["consecutive_failures"] = int(prev.get("consecutive_failures") or 0) + 1
        entry["failures_total"] += 1
        # keep the nodata clock: an error does not prove data appeared
        entry["nodata_since"] = prev.get("nodata_since")
        return entry
    if not rows:
        entry["panel_state"] = "NO_DATA"
        entry["nodata_since"] = prev.get("nodata_since") or _iso(now)
        return entry
    dests = [_dest(r) for r in rows]
    ats = [a for a in (_aware(r.get("at")) for r in rows) if a is not None]
    if not ats:
        entry["panel_state"] = "SOURCE_ERROR"
        entry["error"] = "ContractError: rows carry no usable 'at' timestamp"
        entry["consecutive_failures"] = int(prev.get("consecutive_failures") or 0) + 1
        entry["failures_total"] += 1
        return entry
    newest = max(ats)
    age = max(0, int((now - newest).total_seconds()))
    entry["newest_row_at"] = _iso(newest)
    entry["age_s"] = age
    entry["panel_state"] = ("FRESH" if age <= src["stale_after_s"]
                            else "STALE" if age <= src["idle_after_s"] else "IDLE")
    entry["worst_state"] = max((d["state"] for d in dests),
                               key=lambda s: _SEVERITY.get(s, 1))
    entry["job_id"] = next((str(r["job_id"]) for r in rows if r.get("job_id") is not None), None)
    entry["job_label"] = next((r["job_label"] for r in rows if r.get("job_label")), None)
    entry["dests"] = dests
    sums = [0, 0, 0, 0]
    for d in dests:
        if str(d["dest"]).startswith(("class:", "global")):
            for i, q in enumerate(d["queued"]):
                sums[i] += int(q or 0)
    entry["queued_sum"] = sums
    entry["paid_usd_total"] = round(sum(float(d["paid_usd"] or 0) for d in dests), 4)
    return entry


def build_snapshot(sources: list[dict], reader, now: datetime, prev: dict | None = None) -> dict:
    """Pure aside from reader.read(): one SELECT per source, each isolated so one
    broken source cannot hide or poison another."""
    prev = prev or {}
    prev_clients = {c.get("client"): c for c in (prev.get("clients") or [])}
    clients = []
    for src in sources:
        rows, error = None, None
        try:
            rows = reader.read(src["view"])
        except Exception as exc:  # noqa: BLE001 - classified into SOURCE_ERROR, logged by main
            error = _err_text(exc)
        clients.append(_client_entry(src, rows, error, now, prev_clients.get(src["client"], {})))

    bad = [c for c in clients if c["panel_state"] in ("STALE", "NO_DATA", "SOURCE_ERROR")]
    if not clients:
        status, reason = "DEGRADED", "no sources configured"
    elif clients and all(c["panel_state"] == "SOURCE_ERROR" for c in clients):
        status = "ERROR"
        reason = "source error: " + ", ".join(c["client"] for c in clients)
    elif bad:
        status = "DEGRADED"
        reason = "; ".join(f"{c['client']} {c['panel_state']}" for c in bad)
    else:
        status, reason = "OK", None
    errored = status == "ERROR"
    return {
        "status": status, "reason": reason, "enabled": True,
        "generated_at": _iso(now), "clients": clients,
        "consecutive_failures": (int(prev.get("consecutive_failures") or 0) + 1) if errored else 0,
        "failures_total": int(prev.get("failures_total") or 0) + (1 if errored else 0),
        "alerts_failed_total": int(prev.get("alerts_failed_total") or 0),
        "alerts_open": [],
    }


def disabled_snapshot(now: datetime) -> dict:
    return {"status": "OK", "reason": None, "enabled": False, "generated_at": _iso(now),
            "clients": [], "consecutive_failures": 0, "failures_total": 0,
            "alerts_failed_total": 0, "alerts_open": []}


# --------------------------------------------------------------------------- alerts
class AlertlibAlerts:
    """Thin wrapper so tests inject a fake. A failed send is logged and counted."""

    def fire(self, key, text, cooldown):
        _p = os.environ.get("HELM_ALERTLIB_PATH", "").strip()   # HELM-408: unset = normal import path
        if _p and _p not in sys.path:
            sys.path.insert(0, _p)
        import alertlib  # noqa: PLC0415
        return alertlib.fire(key, text, cooldown, ALERT_SOURCE, severity="MEDIUM")

    def resolve(self, key, text):
        _p = os.environ.get("HELM_ALERTLIB_PATH", "").strip()   # HELM-408: unset = normal import path
        if _p and _p not in sys.path:
            sys.path.insert(0, _p)
        import alertlib  # noqa: PLC0415
        return alertlib.resolve(key, text)


def apply_alerts(snap: dict, prev: dict, now: datetime, alerts, writer_failures: int = 0) -> dict:
    """Fire/resolve the three HELM-own-monitoring keys. alertlib dedups by cooldown,
    so firing every cycle while the condition holds is correct and cheap."""
    prev_open = set(prev.get("alerts_open") or [])
    want: dict[str, tuple[str, int]] = {}
    for c in snap.get("clients") or []:
        if c["panel_state"] == "SOURCE_ERROR" and c["consecutive_failures"] >= SOURCE_ERROR_ALERT_AFTER:
            want[f"helm-outbound-source-error:{c['client']}"] = (
                f"HELM outbound panel: source {c['client']} failing for "
                f"{c['consecutive_failures']} snapshots: {c['error']}", 3600)
        since = _aware(datetime.fromisoformat(c["nodata_since"].replace("Z", "+00:00"))) \
            if c.get("nodata_since") else None
        if c["panel_state"] == "NO_DATA" and since and (now - since).total_seconds() >= NODATA_ALERT_AFTER_S:
            want[f"helm-outbound-nodata:{c['client']}"] = (
                f"HELM outbound panel: source {c['client']} has had no data for 24 h", 86400)
    if writer_failures >= WRITER_FAIL_ALERT_AFTER:
        want["helm-outbound-writer-dead"] = (
            f"HELM outbound snapshot writer failed {writer_failures} runs in a row", 3600)

    failed = 0
    opened = set()
    for key, (text, cooldown) in want.items():
        opened.add(key)
        try:
            alerts.fire(key, text, cooldown)
        except Exception as exc:  # noqa: BLE001 - counted, never swallowed silently
            failed += 1
            print(f"outbound_snapshot: alert fire {key} failed: {_err_text(exc)}", file=sys.stderr)
    for key in sorted(prev_open - opened):
        try:
            alerts.resolve(key, f"HELM outbound panel: {key} recovered")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"outbound_snapshot: alert resolve {key} failed: {_err_text(exc)}", file=sys.stderr)
    snap["alerts_open"] = sorted(opened)
    snap["alerts_failed_total"] = int(prev.get("alerts_failed_total") or 0) + failed
    return snap


# --------------------------------------------------------------------------- io
def load_prev(path: str | None = None) -> dict:
    path = path or OUT
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_atomic(payload: dict, path: str | None = None) -> None:
    path = path or OUT
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh, indent=1, default=str)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv=None, *, reader_factory=PgReader, alerts=None, now: datetime | None = None) -> int:
    now = now or _now()
    prev = load_prev()
    enabled, flag_err = flag_state()
    if flag_err:
        # F-4: config unreadable is a fault with its own shape (enabled: null, status ERROR),
        # not "off". Previous clients are kept so the page still shows the last known state.
        snap = {"status": "ERROR", "reason": "flag unreadable: " + flag_err,
                "enabled": None, "generated_at": _iso(now), "clients": prev.get("clients") or [],
                "consecutive_failures": int(prev.get("consecutive_failures") or 0) + 1,
                "failures_total": int(prev.get("failures_total") or 0) + 1,
                "alerts_failed_total": int(prev.get("alerts_failed_total") or 0),
                "alerts_open": prev.get("alerts_open") or [],
                "writer_failures": int(prev.get("writer_failures") or 0) + 1}
        print("outbound_snapshot: " + snap["reason"], file=sys.stderr)
        write_atomic(snap)
        return 1
    if not enabled:
        snap = disabled_snapshot(now)
        if prev.get("alerts_open"):
            # turning the panel off closes HELM's own monitoring incidents; nothing else is touched
            snap = apply_alerts(snap, prev, now, alerts or AlertlibAlerts())
        write_atomic(snap)
        print(json.dumps({"enabled": False}))
        return 0
    reader = None
    try:
        sources = load_sources()
        reader = reader_factory()
        snap = build_snapshot(sources, reader, now, prev)
        snap["writer_failures"] = 0
        snap = apply_alerts(snap, prev, now, alerts or AlertlibAlerts())
    except Exception as exc:  # noqa: BLE001 - writer-level fault: still leave a visible file
        n = int(prev.get("writer_failures") or 0) + 1
        snap = {"status": "ERROR", "reason": "snapshot writer fault: " + _err_text(exc),
                "enabled": True, "generated_at": _iso(now), "clients": prev.get("clients"),
                "consecutive_failures": int(prev.get("consecutive_failures") or 0) + 1,
                "failures_total": int(prev.get("failures_total") or 0) + 1,
                "alerts_failed_total": int(prev.get("alerts_failed_total") or 0),
                "alerts_open": prev.get("alerts_open") or [], "writer_failures": n}
        print("outbound_snapshot: " + snap["reason"], file=sys.stderr)
        try:
            snap = apply_alerts(snap, prev, now, alerts or AlertlibAlerts(), writer_failures=n)
        except Exception as aexc:  # noqa: BLE001
            print("outbound_snapshot: alerting failed: " + _err_text(aexc), file=sys.stderr)
        write_atomic(snap)
        return 1
    finally:
        if reader is not None:
            reader.close()
    write_atomic(snap)
    for c in snap["clients"]:
        if c["panel_state"] == "SOURCE_ERROR":
            print(f"outbound_snapshot: {c['client']}: {c['error']}", file=sys.stderr)
    print(json.dumps({"status": snap["status"], "clients": {c["client"]: c["panel_state"] for c in snap["clients"]}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
