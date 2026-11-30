#!/usr/bin/env python3
"""
helm_attrib.py -- HELM call-attribution observer (HELM-74)

Log-only v1. Observes Ollama (:11434) connections + model residency and
writes attribution events so we can answer: "what re-warms the 35B?"

Never intervenes. Never touches helm-proxy, Ollama config, or admission
control. Pure observer.

Usage:
    python3 helm_attrib.py            # run the poll-loop daemon (foreground)
    python3 helm_attrib.py --report N # print an attribution report for the
                                       # last N hours (default 1). Read-only,
                                       # safe to run while the daemon is up
                                       # (SQLite WAL mode).

See README.md in this directory for the event schema and design notes.
Ticket: HELM-74 (this build), HELM-73 (admission-control design consumer).
"""

import argparse
import collections
import json
import os
import pwd
import sqlite3
import subprocess
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

# HELM-320: env-driven. HELM-495: default is this file's directory, not a fixed path.
BASE_DIR = os.environ.get("HELM_ATTRIB_DIR") or os.path.dirname(os.path.realpath(__file__))
DB_PATH = os.path.join(BASE_DIR, "attrib.db")
LOG_DIR = os.path.join(BASE_DIR, "logs")
JSONL_PATH = os.path.join(LOG_DIR, "attrib.jsonl")

OLLAMA_PORT = 11434
OLLAMA_PS_URL = "http://127.0.0.1:11434/api/ps"

POLL_INTERVAL_SEC = 5
HEARTBEAT_INTERVAL_SEC = 60
SUSPECT_WINDOW_SEC = 10          # +/- window around a model_load to attach suspects
CONN_OPEN_RETENTION_SEC = 20     # how long we keep recent conn_open events in memory
JSONL_ROTATE_BYTES = 100 * 1024 * 1024  # 100MB

FILE_MODE = 0o644
DIR_MODE = 0o755


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def now_ts():
    return time.time()


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def ensure_dirs():
    for d in (BASE_DIR, LOG_DIR):
        os.makedirs(d, exist_ok=True)
        try:
            os.chmod(d, DIR_MODE)
        except PermissionError:
            pass


def rotate_jsonl_if_needed():
    try:
        if os.path.exists(JSONL_PATH) and os.path.getsize(JSONL_PATH) > JSONL_ROTATE_BYTES:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            os.rename(JSONL_PATH, JSONL_PATH + f".{stamp}")
    except OSError as e:
        sys.stderr.write(f"[helm_attrib] jsonl rotate failed: {e}\n")


def init_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            kind TEXT NOT NULL,
            model TEXT,
            pid INTEGER,
            comm TEXT,
            cmdline TEXT,
            uid INTEGER,
            user TEXT,
            laddr TEXT,
            raddr TEXT,
            extra_json TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind)")
    conn.commit()
    try:
        os.chmod(DB_PATH, FILE_MODE)
        for suffix in ("-wal", "-shm"):
            p = DB_PATH + suffix
            if os.path.exists(p):
                os.chmod(p, FILE_MODE)
    except PermissionError:
        pass
    return conn


def write_event(conn, jsonl_fh, kind, model=None, pid=None, comm=None, cmdline=None,
                 uid=None, user=None, laddr=None, raddr=None, extra=None):
    ts = now_iso()
    extra_json = json.dumps(extra) if extra is not None else None
    conn.execute(
        "INSERT INTO events (ts, kind, model, pid, comm, cmdline, uid, user, laddr, raddr, extra_json) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (ts, kind, model, pid, comm, cmdline, uid, user, laddr, raddr, extra_json),
    )
    conn.commit()
    record = {
        "ts": ts, "kind": kind, "model": model, "pid": pid, "comm": comm,
        "cmdline": cmdline, "uid": uid, "user": user, "laddr": laddr,
        "raddr": raddr, "extra": extra,
    }
    jsonl_fh.write(json.dumps(record) + "\n")
    jsonl_fh.flush()


# ---------------------------------------------------------------------------
# Process / connection introspection
# ---------------------------------------------------------------------------

def read_proc_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read()
        if not raw:
            return None
        parts = raw.split(b"\x00")
        return " ".join(p.decode("utf-8", "replace") for p in parts if p)
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None


def read_proc_uid(pid):
    try:
        with open(f"/proc/{pid}/status", "r") as f:
            for line in f:
                if line.startswith("Uid:"):
                    return int(line.split()[1])
    except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError, IndexError):
        return None
    return None


def uid_to_user(uid):
    if uid is None:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


# HELM-165: an `ss` failure must be distinguishable from "no clients". get_ollama_connections()
# returns None (never []) on failure and records it here; run_daemon skips the connection diff for
# that poll (an `ss` timeout used to read as "every client disconnected").
SS_FAULT = {"failures_total": 0, "last_error": None, "last_at": None}


def _ss_failed(err):
    SS_FAULT["failures_total"] += 1
    SS_FAULT["last_error"] = str(err)[:300]
    SS_FAULT["last_at"] = now_iso()
    sys.stderr.write(f"[helm_attrib] ss failed: {err}\n")


def get_ollama_connections():
    """
    Return list of dicts describing established connections touching
    OLLAMA_PORT, restricted to the *client* side (i.e. the process that
    dialed out to :11434) -- that's the side we can attribute.

    Server-side entries (comm == the ollama process itself, laddr port ==
    OLLAMA_PORT) are skipped: they never tell us who called.

    Returns None (NOT an empty list) when `ss` itself failed (timeout, missing binary, non-zero
    exit): "could not observe" and "no clients" are different facts (HELM-165).
    """
    cmd = [
        "ss", "-tnpH", "state", "established",
        f"( dport = :{OLLAMA_PORT} or sport = :{OLLAMA_PORT} )",
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        _ss_failed(e)
        return None
    if out.returncode != 0:
        _ss_failed(f"ss exit {out.returncode}: {(out.stderr or '').strip()[:200]}")
        return None

    conns = []
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) < 4:
            continue
        # With a single `state established` filter, most `ss` builds omit the
        # State column entirely: Recv-Q Send-Q Local-Address:Port
        # Peer-Address:Port [Process]. Some builds keep it (State first,
        # non-numeric). Detect and normalize either layout.
        if not fields[0].lstrip("-").isdigit():
            fields = fields[1:]
        if len(fields) < 4:
            continue
        laddr = fields[2]
        raddr = fields[3]
        proc_field = " ".join(fields[4:]) if len(fields) > 4 else ""

        raddr_port = raddr.rsplit(":", 1)[-1]
        laddr_port = laddr.rsplit(":", 1)[-1]

        # Only keep the client side: connections dialing OUT to :11434.
        # Skip the server's own view of the same socket pair (laddr port
        # == 11434), which is always the "ollama" process and useless for
        # attribution.
        if raddr_port != str(OLLAMA_PORT):
            continue
        if laddr_port == str(OLLAMA_PORT):
            continue

        pid = None
        comm = None
        if "pid=" in proc_field:
            try:
                pid_str = proc_field.split("pid=", 1)[1].split(",")[0].split(")")[0]
                pid = int(pid_str)
            except (ValueError, IndexError):
                pid = None
        if '(("' in proc_field:
            try:
                comm = proc_field.split('(("', 1)[1].split('"', 1)[0]
            except IndexError:
                comm = None

        conns.append({"pid": pid, "comm": comm, "laddr": laddr, "raddr": raddr})

    return conns


def get_ollama_ps():
    """GET /api/ps -> {model_name: {size_vram, expires_at, context_length, ...}}"""
    req = urllib.request.Request(OLLAMA_PS_URL, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
        sys.stderr.write(f"[helm_attrib] /api/ps failed: {e}\n")
        return None

    models = {}
    for m in data.get("models", []):
        name = m.get("name") or m.get("model")
        if not name:
            continue
        models[name] = {
            "size_vram": m.get("size_vram"),
            "expires_at": m.get("expires_at"),
            "context_length": m.get("context_length"),
            "parameter_size": (m.get("details") or {}).get("parameter_size"),
            "quantization_level": (m.get("details") or {}).get("quantization_level"),
        }
    return models


def get_gpu_util():
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=5,
        )
        line = out.stdout.strip().splitlines()[0] if out.stdout.strip() else ""
        # e.g. "89 %"
        return line.replace("%", "").strip()
    except (subprocess.TimeoutExpired, FileNotFoundError, IndexError):
        return None


# ---------------------------------------------------------------------------
# Daemon loop
# ---------------------------------------------------------------------------

def run_daemon():
    ensure_dirs()
    rotate_jsonl_if_needed()
    conn = init_db()
    jsonl_fh = open(JSONL_PATH, "a")
    try:
        os.chmod(JSONL_PATH, FILE_MODE)
    except PermissionError:
        pass

    sys.stderr.write(f"[helm_attrib] starting daemon, poll={POLL_INTERVAL_SEC}s, "
                      f"db={DB_PATH}, jsonl={JSONL_PATH}\n")

    # state
    open_conns = {}        # key (pid, laddr, raddr) -> open_ts (monotonic)
    prev_models = {}        # model name -> info dict
    recent_conn_opens = collections.deque()  # (mono_ts, event_dict) for suspect attribution
    last_heartbeat = 0.0
    last_unavail = -HEARTBEAT_INTERVAL_SEC  # HELM-165

    # seed model residency without emitting spurious load events for
    # whatever's already resident at daemon start
    seeded = get_ollama_ps()
    if seeded is not None:
        prev_models = seeded
        write_event(conn, jsonl_fh, "daemon_start", extra={"seeded_models": list(seeded.keys())})

    while True:
        loop_start = time.monotonic()

        # 1. connections
        try:
            current = get_ollama_connections()
        except Exception as e:  # noqa: BLE001 - observer must keep polling; the fault is recorded below
            _ss_failed(f"connection poll error: {e}")
            current = None

        if current is None:
            # HELM-165: skip the diff (no spurious conn_close for every known client) and say so,
            # at most once a minute while the fault persists.
            if loop_start - last_unavail >= HEARTBEAT_INTERVAL_SEC:
                last_unavail = loop_start
                write_event(conn, jsonl_fh, "attrib_unavailable",
                            extra={"error": SS_FAULT["last_error"],
                                   "failures_total": SS_FAULT["failures_total"]})
        else:
            current_keys = set()
            for c in current:
                key = (c["pid"], c["laddr"], c["raddr"])
                current_keys.add(key)
                if key not in open_conns:
                    open_conns[key] = loop_start
                    pid = c["pid"]
                    cmdline = read_proc_cmdline(pid) if pid else None
                    uid = read_proc_uid(pid) if pid else None
                    user = uid_to_user(uid)
                    comm = c["comm"]
                    ev = dict(pid=pid, comm=comm, cmdline=cmdline, uid=uid, user=user,
                              laddr=c["laddr"], raddr=c["raddr"])
                    write_event(conn, jsonl_fh, "conn_open", **ev)
                    recent_conn_opens.append((loop_start, ev))

            closed_keys = [k for k in open_conns if k not in current_keys]
            for key in closed_keys:
                open_ts = open_conns.pop(key)
                pid, laddr, raddr = key
                duration = round(loop_start - open_ts, 1)
                write_event(conn, jsonl_fh, "conn_close", pid=pid, laddr=laddr, raddr=raddr,
                            extra={"duration_sec": duration})

            # prune old suspects
            cutoff = loop_start - CONN_OPEN_RETENTION_SEC
            while recent_conn_opens and recent_conn_opens[0][0] < cutoff:
                recent_conn_opens.popleft()

        # 2. model residency
        models = get_ollama_ps()
        if models is not None:
            loaded = set(models) - set(prev_models)
            unloaded = set(prev_models) - set(models)

            for name in loaded:
                info = models[name]
                window_lo = loop_start - SUSPECT_WINDOW_SEC
                window_hi = loop_start + SUSPECT_WINDOW_SEC
                suspects = [ev for (t, ev) in recent_conn_opens if window_lo <= t <= window_hi]
                extra = dict(info)
                extra["suspects"] = suspects
                write_event(conn, jsonl_fh, "model_load", model=name, extra=extra)

            for name in unloaded:
                info = prev_models.get(name, {})
                write_event(conn, jsonl_fh, "model_unload", model=name, extra=info)

            prev_models = models

        # 3. heartbeat (1/min)
        if loop_start - last_heartbeat >= HEARTBEAT_INTERVAL_SEC:
            last_heartbeat = loop_start
            gpu_util = get_gpu_util()
            write_event(conn, jsonl_fh, "heartbeat", extra={
                "gpu_util_pct": gpu_util,
                "resident_models": list(prev_models.keys()),
                "open_conn_count": len(open_conns),
            })

        rotate_jsonl_if_needed()

        elapsed = time.monotonic() - loop_start
        time.sleep(max(0.0, POLL_INTERVAL_SEC - elapsed))


# ---------------------------------------------------------------------------
# Report mode (read-only)
# ---------------------------------------------------------------------------

def run_report(hours):
    if not os.path.exists(DB_PATH):
        print(f"No database at {DB_PATH} yet -- has the daemon run?")
        return 1

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row

    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()

    print(f"=== helm_attrib report -- last {hours}h (since {since}) ===\n")

    # -- model load events + suspects --
    rows = conn.execute(
        "SELECT * FROM events WHERE kind IN ('model_load','model_unload') AND ts >= ? ORDER BY ts",
        (since,),
    ).fetchall()

    print(f"-- model load/unload events ({len(rows)}) --")
    if not rows:
        print("  (none in window)")
    for r in rows:
        extra = json.loads(r["extra_json"]) if r["extra_json"] else {}
        if r["kind"] == "model_load":
            suspects = extra.pop("suspects", [])
            print(f"  [{r['ts']}] LOAD   {r['model']}  size_vram={extra.get('size_vram')} "
                  f"expires_at={extra.get('expires_at')}")
            if suspects:
                for s in suspects:
                    print(f"      suspect: pid={s.get('pid')} comm={s.get('comm')} "
                          f"user={s.get('user')} cmdline={s.get('cmdline')}")
            else:
                print("      suspect: (none -- no conn_open within +/-10s window; "
                      "check heartbeat/pre-existing conns)")
        else:
            print(f"  [{r['ts']}] UNLOAD {r['model']}")
    print()

    # -- observation faults (HELM-165) --
    n_unavail = conn.execute(
        "SELECT COUNT(*) FROM events WHERE kind='attrib_unavailable' AND ts >= ?", (since,)
    ).fetchone()[0]
    print(f"-- attrib_unavailable events (ss failed; connection data missing for those polls): {n_unavail} --")
    print()

    # -- top talkers --
    rows = conn.execute(
        "SELECT comm, COUNT(*) as n FROM events WHERE kind='conn_open' AND ts >= ? "
        "GROUP BY comm ORDER BY n DESC",
        (since,),
    ).fetchall()
    print(f"-- top talkers (conn_open count by comm) --")
    if not rows:
        print("  (none in window)")
    for r in rows:
        print(f"  {r['comm'] or '(unknown)':20s} {r['n']}")
    print()

    # -- current residency (live query, not from DB) --
    print("-- current residency (live /api/ps) --")
    models = get_ollama_ps()
    if models is None:
        print("  (could not reach /api/ps)")
    elif not models:
        print("  (nothing resident)")
    else:
        for name, info in models.items():
            print(f"  {name:30s} size_vram={info.get('size_vram')} "
                  f"expires_at={info.get('expires_at')}")
    print()

    # -- last heartbeat --
    row = conn.execute(
        "SELECT * FROM events WHERE kind='heartbeat' ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    if row:
        extra = json.loads(row["extra_json"]) if row["extra_json"] else {}
        print(f"-- last heartbeat [{row['ts']}] --")
        print(f"  gpu_util_pct={extra.get('gpu_util_pct')} "
              f"resident={extra.get('resident_models')} "
              f"open_conns={extra.get('open_conn_count')}")

    return 0


def main():
    parser = argparse.ArgumentParser(description="HELM call-attribution observer (HELM-74)")
    parser.add_argument("--report", nargs="?", const=1.0, type=float, metavar="HOURS",
                         help="print attribution report for the last HOURS (default 1) and exit")
    args = parser.parse_args()

    if args.report is not None:
        sys.exit(run_report(args.report))

    ensure_dirs()
    run_daemon()


if __name__ == "__main__":
    main()
