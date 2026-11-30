#!/usr/bin/env python3
"""NULL-priority request monitor for HELM — writes null_events.json for manage.html.

WHY THIS EXISTS
---------------
2026-07-25: the owner noticed HELM's 7-level priority model wasn't being used.
Investigation found worse — 10,537 of 10,768 real requests in 24h (97.9%) carried
NO priority at all. Root cause: `_handle_embeddings` in <old-home>/helm-proxy-v2.py
never calls `_resolve_priority`, unlike the other three request handlers. Every
embedding bypassed HELM's own WaitingRoom and admission control and hit ollama raw.

Measured consequence: 68.1% embedding failure over 24h (1,449 fail / 2,127
attempts), including a two-hour window at 100% failure under load. Failed
embeddings are not retried and not surfaced — content lands in the DB with no
vector and is silently unsearchable. A direct cause of "context feels broken".

The defect survived months purely because NOTHING DISPLAYED IT. This monitor
exists so that cannot be true again. It is deliberately INDEPENDENT of the HELM
proxy — a sidecar over helm.route_events — so it keeps reporting when HELM is
degraded, mid-deploy or wedged, which is exactly when you need it.

DESIGN NOTES
------------
* num_ctx_inject / startup / config_loaded / bridge_reject are HELM's own internal
  bookkeeping, NOT requests. Counting them inflates the denominator and understates
  the null RATE. (That mistake was made on first analysis; excluded explicitly here,
  and the exclusion list is published in the JSON so a reader can audit it.)
* Two independent signals, because they fail differently:
    null-priority rate -> the gate is missing (structural)
    embed failure rate -> the consequence (operational)
  Fixing the first should collapse the second. If nulls hit 0 but embed failures
  persist, the cause is elsewhere — so keep both.
* Strictly read-only.

Output: /srv/helm/status/null_events.json, served by the existing Caddy
file_server on :9456 next to manage.html. No new port, no new service.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras

# HELM-320: env-driven. HELM-495: default beside this file, not a fixed path.
OUT = os.environ.get("HELM_NULL_EVENTS_OUT") or os.path.join(os.path.dirname(os.path.realpath(__file__)), "null_events.json")
# HELM's own centralized secret file (FORGE_SECRET_ENV_STANDARD §2). Migrated 20260829
# off the old shared <ops-tree>/metrics/.env POSTGRES_URL read — same credential,
# registered in <secrets-dir>/manifest.yaml under the variable named by HELM_TELEMETRY_DSN_VAR. helm-null-events.service runs as root, which can read
# the <operator>-owned 0600 file. Point directly at it, never via a symlink (standard §3).
ENV = os.environ.get("HELM_TELEMETRY_ENV_FILE", "/etc/helm/telemetry.env")   # file holding the DSN variable (operator-provided; mode 600)
# HELM-408: the variable NAME is configurable; the default is generic (the reference box sets HELM_TELEMETRY_DSN_VAR).
DSN_VAR = os.environ.get("HELM_TELEMETRY_DSN_VAR", "HELM_TELEMETRY_DSN")
WINDOW_MIN = int(os.environ.get("NULL_EVENTS_WINDOW_MIN", "60"))

# Must mirror manage.html's WINDOWS array. The lane has a per-card window selector;
# if we only emitted one window the selector silently did nothing and the count
# appeared frozen until a hard browser refresh. Emit every window the UI can ask for.
# 5m/15m answer 'is it happening NOW'. The longer ones are trend only.
WINDOWS_SEC = (300, 900, 3600, 14400, 21600, 43200, 86400)
NOW_SEC = 300        # what the pill/lane shows by default
TREND_SEC = 86400    # shown alongside so history can never read as live

# A row is a REQUEST iff it carries both an agent_id and a status.
#
# This replaces a hardcoded denylist of bookkeeping event names, which was wrong
# by construction: on 2026-07-25 a new HELM log event (response_format_translate)
# was deployed and the monitor immediately counted 10 of its own telemetry rows
# as "ungated requests". A denylist has to be updated every time HELM gains an
# event type, and nothing forces that to happen.
#
# Verified over 48h across all 11 event types HELM emits:
#   requests     route, legacy_route, legacy_generate, embed, embed_fail, tier_failed
#                -> agent_id NOT NULL and status NOT NULL, always
#   bookkeeping  num_ctx_inject, response_format_translate, startup, config_loaded,
#                bridge_reject -> both NULL, always
# A new bookkeeping event therefore cannot pollute the count, and a new request
# event is picked up automatically.
IS_REQUEST = "agent_id IS NOT NULL AND status IS NOT NULL"

# Retained ONLY to report drift: if an event name shows up that the structural
# predicate classifies differently than this list expects, say so out loud
# rather than silently trusting either.
KNOWN_REQUEST_EVENTS = ("route", "legacy_route", "legacy_generate",
                        "embed", "embed_fail", "tier_failed")

WARN_PCT = float(os.environ.get("NULL_EVENTS_WARN_PCT", "1.0"))
CRIT_PCT = float(os.environ.get("NULL_EVENTS_CRIT_PCT", "10.0"))


def dsn() -> str:
    # Environment wins (systemd EnvironmentFile= / operator override), then the file.
    val = os.environ.get(DSN_VAR)
    if val:
        return val
    with open(ENV) as fh:
        for line in fh:
            if line.startswith(DSN_VAR + "="):
                return line.split("=", 1)[1].strip().strip('"')
    raise RuntimeError(f"{DSN_VAR} not found in {ENV}")


SQL_PRIORITY = f"""
SELECT count(*) AS total,
       count(*) FILTER (WHERE priority IS NULL) AS nulls,
       count(DISTINCT agent_id) FILTER (WHERE priority IS NULL) AS null_callers
FROM helm.route_events
WHERE ts > now() - (%s || ' minutes')::interval AND {IS_REQUEST}
"""
SQL_BY_CALLER = f"""
SELECT coalesce(agent_id,'(untagged)') AS caller, count(*) AS total,
       count(*) FILTER (WHERE priority IS NULL) AS nulls
FROM helm.route_events
WHERE ts > now() - (%s || ' minutes')::interval AND {IS_REQUEST}
GROUP BY 1 HAVING count(*) FILTER (WHERE priority IS NULL) > 0
ORDER BY 3 DESC LIMIT 12
"""
SQL_EMBED = """
SELECT coalesce(agent_id,'(untagged)') AS caller,
       count(*) FILTER (WHERE event='embed') AS ok,
       count(*) FILTER (WHERE event='embed_fail') AS failed
FROM helm.route_events
WHERE ts > now() - (%s || ' minutes')::interval AND event IN ('embed','embed_fail')
GROUP BY 1 ORDER BY 3 DESC LIMIT 12
"""


def build(window_min: int = WINDOW_MIN) -> dict:
    with psycopg2.connect(dsn()) as conn:
        conn.set_session(readonly=True)
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(SQL_PRIORITY, (window_min,))
            p = cur.fetchone()
            cur.execute(SQL_BY_CALLER, (window_min,))
            by_caller = [dict(r) for r in cur.fetchall()]
            cur.execute(SQL_EMBED, (window_min,))
            embed = [dict(r) for r in cur.fetchall()]

    total = int(p["total"] or 0); nulls = int(p["nulls"] or 0)
    pct = round(100.0 * nulls / total, 2) if total else 0.0
    e_ok = sum(int(r["ok"] or 0) for r in embed)
    e_bad = sum(int(r["failed"] or 0) for r in embed)
    e_pct = round(100.0 * e_bad / (e_ok + e_bad), 2) if (e_ok + e_bad) else 0.0

    status = ("idle" if total == 0 else
              "crit" if pct >= CRIT_PCT else
              "warn" if pct >= WARN_PCT else "ok")

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "window_minutes": window_min, "status": status,
        "requests_total": total, "null_priority": nulls, "null_pct": pct,
        "null_distinct_callers": int(p["null_callers"] or 0),
        "warn_pct": WARN_PCT, "crit_pct": CRIT_PCT,
        "by_caller": [
            {"caller": r["caller"], "total": int(r["total"]), "nulls": int(r["nulls"]),
             "pct": round(100.0*int(r["nulls"])/int(r["total"]),1) if r["total"] else 0.0}
            for r in by_caller],
        "embed": {"ok": e_ok, "failed": e_bad, "fail_pct": e_pct,
                  "by_caller": [
                      {"caller": r["caller"], "ok": int(r["ok"] or 0),
                       "failed": int(r["failed"] or 0),
                       "fail_pct": round(100.0*int(r["failed"] or 0)
                                         / max(1, int(r["ok"] or 0)+int(r["failed"] or 0)),1)}
                      for r in embed]},
        "request_predicate": IS_REQUEST,
        "known_request_events": list(KNOWN_REQUEST_EVENTS),
    }


def main() -> int:
    try:
        payload = build(NOW_SEC // 60)       # top-level = NOW, not a daily average.
        # The pill previously defaulted to a 24h window, so a fixed problem kept
        # showing red for a full day. "Is it happening now" and "did it happen
        # today" are different questions and must never share one number.
        payload["now_seconds"] = NOW_SEC
        # Per-window views, keyed by SECONDS to match the UI's select values exactly.
        payload["windows"] = {}
        for sec in WINDOWS_SEC:
            try:
                payload["windows"][str(sec)] = build(sec // 60)
            except Exception as werr:        # one bad window must not void the whole file
                payload["windows"][str(sec)] = {"status": "error",
                                                "error": f"{type(werr).__name__}: {werr}"}
        t = payload["windows"].get(str(TREND_SEC)) or {}
        payload["trend"] = {"window_seconds": TREND_SEC,
                            "null_priority": t.get("null_priority"),
                            "requests_total": t.get("requests_total"),
                            "null_pct": t.get("null_pct")}
    except Exception as exc:
        payload = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "status": "error", "error": f"{type(exc).__name__}: {exc}"}
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(OUT), suffix=".tmp")
    with os.fdopen(fd, "w") as fh:
        json.dump(payload, fh, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)
    print(json.dumps({k: payload.get(k) for k in
                      ("status","null_pct","null_priority","requests_total")}))
    return 0 if payload.get("status") != "error" else 1


if __name__ == "__main__":
    sys.exit(main())
