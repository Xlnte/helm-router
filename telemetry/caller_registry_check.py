#!/usr/bin/env python3
"""caller_registry_check.py — HELM-110: daily caller-registry enforcement check.

Verifies that every agent_id seen in HELM's route log over the reporting window
maps to a registered app in the census-synced registry (/srv/helm/config/
helm-apps.yaml, itself AUTO-SYNCED from the census table by
sync_census_to_helm_apps.py — the MCP/API census matrix, runbook
20260819-mcp-api-matrix). Unregistered callers are flagged so they can be
census-registered (or hunted down) before they accumulate more traffic.

Report-only: this script never blocks traffic and never touches the proxy.
It appends one JSON line per run to REPORT_PATH and prints a human summary to
stdout (journal). Exit codes (SILENT_FAILURE_STANDARD, 2026-09-01):
  0 = check ran, all callers registered (no findings)
  1 = check FAILED (unreadable route log, unwritable report, crash) — systemd
      shows the unit failed; an uncaught traceback also lands here, on purpose
  2 = check ran, unregistered callers found — a FINDING, not a failure; the
      unit declares SuccessExitStatus=2 so a true alarm no longer wears a
      crash's clothes (it was exit 1 before 2026-09-01, indistinguishable
      from a traceback)

Run via helm-caller-registry-check.timer (daily). HELM-110.
"""
import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import config_paths as _config_paths  # noqa: E402  HELM-495
from lib.config_paths import resolve as _resolve_cfg  # noqa: E402  INFRA-464
ROUTE_LOG = os.environ.get("HELM_LOG_PATH") or _config_paths.route_log()   # HELM-495: then HELM_LOG
APPS_YAML = os.environ.get("HELM_APPS_YAML") or os.path.join(_config_paths.config_dir(), "helm-apps.yaml")   # HELM-495
PRIORITIES_YAML = _resolve_cfg("HELM_PRIORITIES", "helm-priorities.yaml")
REPORT_PATH = os.environ.get(
    "CALLER_CHECK_REPORT") or os.path.join(_config_paths.log_dir(), "caller_registry_check.jsonl")   # HELM-495
WINDOW_HOURS = int(os.environ.get("CALLER_CHECK_WINDOW_HOURS", "24"))
# Deliberately-accepted caller tokens (comma-separated). Reported, never counted
# as findings. Empty by default: acceptance is an explicit operator decision
# (e.g. embed/legacy = HELM's buckets for unattributed traffic).
ACCEPT = {t.strip().lower() for t in
          os.environ.get("CALLER_CHECK_ACCEPT", "").split(",") if t.strip()}

# Events that represent a caller-attributed unit of work. Excludes proxy-internal
# events (num_ctx_inject, semantic_resolution, dispatch_*, waiting_room, ...).
CALLER_EVENTS = {"route", "legacy_route", "legacy_generate", "embed", "lane_blocked"}


def load_registered() -> tuple[set[str], set[str]]:
    """Returns (registered app names, registered app_ids) from helm-apps.yaml."""
    with open(APPS_YAML) as f:
        data = yaml.safe_load(f) or {}
    apps = data.get("apps") or {}
    names = {str(a.get("name")).strip().lower() for a in apps.values() if a.get("name")}
    ids = {str(k).strip() for k in apps}
    return names, ids


def load_known_tokens() -> set[str]:
    """Priority-map/alias tokens: not census apps, but deliberately configured
    caller vocabulary — reported separately from wholly unknown callers."""
    try:
        with open(PRIORITIES_YAML) as f:
            data = yaml.safe_load(f) or {}
    except OSError:
        return set()
    toks = set()
    for section in ("map", "aliases"):
        toks |= {str(k).strip().lower() for k in (data.get(section) or {})}
    return toks


def main() -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=WINDOW_HOURS)
    since_s = since.isoformat()
    counts: Counter = Counter()
    seen_app_ids: dict[str, set] = {}
    try:
        with open(ROUTE_LOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("event") not in CALLER_EVENTS:
                    continue
                if (ev.get("ts") or "") < since_s:
                    continue
                aid = str(ev.get("agent_id") or "MISSING").strip().lower()
                counts[aid] += 1
                app = ev.get("app_id")
                if app:
                    seen_app_ids.setdefault(aid, set()).add(str(app).strip())
    except OSError as e:
        print(f"ERROR: cannot read {ROUTE_LOG}: {e}", file=sys.stderr)
        return 1  # could not do the work -> genuine failure

    registered, registered_ids = load_registered()
    known = load_known_tokens()

    def is_registered(aid: str) -> bool:
        # Substring grace mirrors HELM's own longest-substring resolution
        # (e.g. example-crawler-crawl -> app example-crawler).
        return aid in registered or any(
            aid.startswith(r) or r in aid for r in registered if len(r) >= 4)

    # A caller whose events carry a census-registered app_id IS attributed —
    # app_id is HELM's permission key (helm-apps.yaml is keyed by it); the
    # agent_id is then sub-app vocabulary (e.g. example-app's brand_risk), not an
    # unregistered caller. Recorded separately for transparency. (HELM-110)
    attributed = {a: sorted(ids & registered_ids)[0]
                  for a, ids in seen_app_ids.items() if ids & registered_ids}

    unregistered = {a: c for a, c in counts.items()
                    if not is_registered(a) and a not in attributed
                    and a not in ACCEPT}
    accepted = {a: c for a, c in counts.items()
                if a in ACCEPT and not is_registered(a)}
    known_only = {a: c for a, c in unregistered.items() if a in known}
    unknown = {a: c for a, c in unregistered.items() if a not in known}

    report = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "window_hours": WINDOW_HOURS,
        "callers_total": sum(counts.values()),
        "callers_distinct": len(counts),
        "registered_apps": len(registered),
        "unregistered": dict(sorted(unregistered.items(), key=lambda kv: -kv[1])),
        "unregistered_known_tokens": sorted(known_only),
        "unregistered_unknown": sorted(unknown),
        "attributed_by_app_id": {a: attributed[a] for a in sorted(attributed)
                                 if not is_registered(a)},
        "accepted_tokens": dict(sorted(accepted.items())),
    }
    try:
        os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
        with open(REPORT_PATH, "a") as f:
            f.write(json.dumps(report, ensure_ascii=False) + "\n")
    except OSError as e:
        # The report file IS the deliverable — a failed write is a failed run
        # (SILENT_FAILURE_STANDARD corollary 2), not a WARN-and-continue.
        print(f"ERROR: cannot append report {REPORT_PATH}: {e}", file=sys.stderr)
        return 1

    if unregistered:
        print(f"HELM-110 FLAG: {len(unregistered)} unregistered caller(s) in last "
              f"{WINDOW_HOURS}h of {ROUTE_LOG}:")
        for a, c in sorted(unregistered.items(), key=lambda kv: -kv[1]):
            tag = "priority-map token, no census app" if a in known else "UNKNOWN"
            print(f"  {a}: {c} calls ({tag})")
        print("Fix: register the app in the census table (then sync_census_to_helm_apps.py),"
              " or tag the caller with a registered agent_id.")
        return 2  # findings exist — success WITH findings (SuccessExitStatus=2)
    print(f"OK: all {len(counts)} distinct callers registered "
          f"({sum(counts.values())} calls in {WINDOW_HOURS}h).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
