#!/usr/bin/env bash
# /srv/helm/scripts/helm-digest.sh — nightly HELM status digest at 22:00 ET.
#
# Reuses the live HELM Monitor subsystem (/srv/helm/helm_monitor) to:
#   1. Build the same /helm status report users get on demand
#   2. Append a route-volume summary for the past 24h from /var/log/helm/route.jsonl
#      (helm_monitor.route_volume; reads the .1 rotation too)
#   3. Post the combined block to the President TG group via the existing
#      telegram_notifier (TELEGRAM_BOT_TOKEN from <secrets-dir>/helm.env,
#      loaded by the unit's EnvironmentFile drop-in — HELM-127)
#
# Run via helm-digest.timer (22:00 America/New_York daily) as <service-user>.
# Skips silently if BENCH_MODE=1.
#
# Exit codes:
#   0  delivered, every section built
#   3  delivered, but a section is DEGRADED (monitor DB unreadable/unwritable, route
#      log missing). Nonzero on purpose: five-point fail-open rule, point 5 — the
#      unit shows "failed" so persistent degradation becomes an incident instead of
#      a nightly message nobody reads (HELM-258).
#   1  nothing delivered (send failed) — INFRA-269 / HELM-127
#
# HELM_DIGEST_DRY_RUN=1 prints the message to stdout instead of sending (operator
# preview and the fixture-only test in tests/test_helm258_digest.py).

set -u
set -o pipefail

# INFRA-464 (20261019): config lives in HELM_CONFIG_DIR. HELM_LEGACY_CONFIG_DIR (unset = off) names a
# one-release fallback directory for installs that still keep helm.conf in an old location.
HELM_LEGACY_CONFIG_DIR="${HELM_LEGACY_CONFIG_DIR:-}"
# HELM-495: default config dir is <install dir>/config (this script lives in <install dir>/scripts).
_HELM_HOME="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
HELM_CONFIG_DIR="${HELM_CONFIG_DIR:-$_HELM_HOME/config}"
HELM_CONF="${HELM_CONF:-$HELM_CONFIG_DIR/helm.conf}"
[ -r "$HELM_CONF" ] || { [ -n "$HELM_LEGACY_CONFIG_DIR" ] && [ -r "$HELM_LEGACY_CONFIG_DIR/helm.conf" ] && HELM_CONF="$HELM_LEGACY_CONFIG_DIR/helm.conf" && echo "helm-digest: DEPRECATED config path $HELM_CONF in use (INFRA-464)" >&2; }
# HELM-258: must be EXPORTED — the inline python below reads it from the environment.
# The unexported form fell back to /tmp/helm.log (gone since HELM-106) and the digest
# printed "helm.log missing" every night.
export HELM_LOG="${HELM_LOG:-/var/log/helm/route.jsonl}"   # = lib/config_paths.DEFAULT_LOG_DIR/route.jsonl (HELM-495)
# Repo root this script belongs to (so the test can run the branch copy, not /srv/helm).
export HELM_ROOT="${HELM_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"

# HELM-127 (20260901) / HELM-320 (20261101): the digest target chat id is operator config, never a
# literal in the repo. Set HELM_PRESIDENT_TG_CHAT_ID in the unit environment or the secrets env
# file; exporting here wins over a legacy .env file because helm_monitor's config loader only
# os.environ.setdefault()s .env values. Empty = the send fails loudly (unit exits 1), never silently.
export HELM_PRESIDENT_TG_CHAT_ID="${HELM_PRESIDENT_TG_CHAT_ID:-}"

# BENCH guard
if grep -q '^BENCH_MODE=1' "$HELM_CONF" 2>/dev/null; then
  echo "[$(date -Is)] BENCH_MODE=1 — skipping digest"
  exit 0
fi

DEGRADED=0

# 1. Status block via the existing /helm command handler.
#    stdout -> message; stderr -> journal (the old `2>&1` put the traceback INTO the TG
#    post, which is how HELM-258 was noticed). A failure here yields a named UNAVAILABLE
#    section and rc 3; the digest still posts its other sections.
STATUS=$(/usr/bin/python3 -c '
import os, sys, traceback
sys.path.insert(0, os.environ["HELM_ROOT"])
from helm_monitor.command_handlers.helm_status import handle_helm_command
try:
    print(handle_helm_command(""))
except Exception as e:
    traceback.print_exc()
    from helm_monitor.config import cfg
    print(f"HELM STATUS: UNAVAILABLE\n- error: {type(e).__name__}: {e}\n- db: {cfg.db_path}\n- as uid: {os.geteuid()}")
    sys.exit(3)
')
rc=$?
if [ $rc -ne 0 ]; then DEGRADED=1; fi
# The write-check warning is part of a successful report; still count it as degraded.
case "$STATUS" in *"MONITOR DB NOT WRITABLE"*) DEGRADED=1 ;; esac

# 2. Route volume (24h) from route.jsonl (+ .1). Missing log => UNAVAILABLE + rc 3.
TALLY=$(/usr/bin/python3 -c '
import os, sys
sys.path.insert(0, os.environ["HELM_ROOT"])
from helm_monitor import route_volume
rv = route_volume.tally_default()
print(route_volume.format_tally(rv))
for p in rv.problems:
    print("[helm-digest] route volume degraded: " + p, file=sys.stderr)
sys.exit(3 if rv.degraded else 0)
')
rc=$?
if [ $rc -ne 0 ]; then DEGRADED=1; fi

# 3. Post the combined message. HELM-127 / INFRA-269: the send result is the ENTIRE point of
# this unit — a run that could not deliver must exit nonzero so systemd (and the fleet
# dead-man) sees a failed unit, instead of the old behaviour of logging "digest sent"
# unconditionally while telegram_notifier quietly returned None ("no bot token configured",
# every night since the 20260827 user->system conversion). A no-op reporting success is the
# silent-failure class this box got burned by eleven times on 2026-08-31.
# Sections travel as environment variables (HELM-258): the former '''$STATUS''' splice into
# python source broke on quotes/backslashes in the report text.
export HELM_DIGEST_HEADER="Nightly HELM digest $(date '+%Y-%m-%d %H:%M %Z')"
export HELM_DIGEST_STATUS="$STATUS"
export HELM_DIGEST_TALLY="$TALLY"
export HELM_DIGEST_DEGRADED="$DEGRADED"
/usr/bin/python3 -c '
import os, sys
sys.path.insert(0, os.environ["HELM_ROOT"])
header = os.environ["HELM_DIGEST_HEADER"]
if os.environ["HELM_DIGEST_DEGRADED"] == "1":
    header += " — DEGRADED (see sections marked UNAVAILABLE / NOT WRITABLE)"
body = header + "\n\n" + os.environ["HELM_DIGEST_STATUS"] + "\n\n" + os.environ["HELM_DIGEST_TALLY"]
if os.environ.get("HELM_DIGEST_DRY_RUN") == "1":
    print(body)
    sys.exit(0)
from helm_monitor import telegram_notifier
mid = telegram_notifier.send_president_group(body)
if not mid:
    print("[helm-digest] DIGEST SEND FAILED — no message_id returned", file=sys.stderr)
    sys.exit(1)
print("[helm-digest] delivered, message_id=" + mid)
'
rc=$?
if [ $rc -ne 0 ]; then
  echo "[$(date -Is)] DIGEST SEND FAILED (rc=$rc) — exiting nonzero so the unit shows failed" >&2
  exit "$rc"
fi

if [ "$DEGRADED" = "1" ]; then
  echo "[$(date -Is)] digest sent DEGRADED — a section was unavailable; exit 3 so the unit shows failed (HELM-258)" >&2
  exit 3
fi
echo "[$(date -Is)] digest sent"
