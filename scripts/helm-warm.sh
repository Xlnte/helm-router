#!/usr/bin/env bash
# <ops-tree>/helm/helm-warm.sh — keep HELM tier models resident.
#
# Two jobs:
#   (1) Refresh keep_alive=120s PINS on Tier-1 + Tier-2 models from helm-routes.yaml
#       residency:tier1_pinned and residency:tier2_evictable. Direct ollama API
#       (bypasses HELM proxy) — pure pin refresh, no inference unless needed.
#   (2) Drive recent-access for the ollama LRU via tiny inference probes through
#       HELM /route — keeps small models in active rotation so the LRU evicts
#       the right one (Tier-2 35b) when a 4th model is requested.
#
# Authoritative tier choices: $HELM_CONFIG_DIR/helm-routes.yaml (residency: section).
# Do NOT hard-code tier choices here.
#
# Run via helm-warm.timer (every 5 min). Skips silently if BENCH_MODE=1.

set -u
set -o pipefail

HELM_URL="${HELM_URL:-http://127.0.0.1:18790/route}"
# INFRA-464 (20261019): config lives in HELM_CONFIG_DIR. HELM_LEGACY_CONFIG_DIR (unset = off) names a
# one-release fallback directory for installs that still keep helm.conf in an old location.
HELM_LEGACY_CONFIG_DIR="${HELM_LEGACY_CONFIG_DIR:-}"
# HELM-495: default config dir is <install dir>/config (this script lives in <install dir>/scripts).
_HELM_HOME="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
HELM_CONFIG_DIR="${HELM_CONFIG_DIR:-$_HELM_HOME/config}"
HELM_CONF="${HELM_CONF:-$HELM_CONFIG_DIR/helm.conf}"
HELM_ROUTES="${HELM_ROUTES:-$HELM_CONFIG_DIR/helm-routes.yaml}"
[ -r "$HELM_CONF" ] || { [ -n "$HELM_LEGACY_CONFIG_DIR" ] && [ -r "$HELM_LEGACY_CONFIG_DIR/helm.conf" ] && HELM_CONF="$HELM_LEGACY_CONFIG_DIR/helm.conf"; }
[ -r "$HELM_ROUTES" ] || { [ -n "$HELM_LEGACY_CONFIG_DIR" ] && [ -r "$HELM_LEGACY_CONFIG_DIR/helm-routes.yaml" ] && HELM_ROUTES="$HELM_LEGACY_CONFIG_DIR/helm-routes.yaml"; }
OLLAMA_HOST="${OLLAMA_HOST:-http://127.0.0.1:11434}"

# Honor BENCH_MODE — don't poke ollama during a bench
if grep -q '^BENCH_MODE=1' "$HELM_CONF" 2>/dev/null; then
  echo "[$(date -Is)] BENCH_MODE=1 — skipping warm probe"
  exit 0
fi

# ---- (1) Refresh keep_alive=120s on tier-1 (always-warm) + tier-2 (warm-sticky)
# from helm-routes.yaml ($HELM_ROUTES). Both tiers get the SAME API call;
# eviction order is determined by Ollama's LRU when MAX_LOADED is breached.
mapfile -t PINNED < <("${PYTHON:-python3}" - <<'PYEOF'
import yaml, sys
try:
    with open(os.environ["HELM_ROUTES"]) as f:
        d = yaml.safe_load(f)
    res = (d or {}).get("residency", {})
    for entry in (res.get("tier1_always_warm") or []) + (res.get("tier2_warm_sticky") or []):
        if isinstance(entry, dict) and entry.get("name"):
            print(entry["name"] + "|" + str(entry.get("num_ctx","")))
except Exception as e:
    print(f"# error reading residency: {e}", file=sys.stderr)
PYEOF
)

refresh_pin() {
  local model="$1"
  local ctx="${2:-}"
  # POST keep_alive=120s. num_ctx pinned per residency entry (2026-06-06) so vision
  # models (qwen3-vl 262K default) don't balloon — load at routed ctx instead.
  if [[ "$model" == *embed* ]]; then
    curl -fsS --max-time 30 -X POST "$OLLAMA_HOST/api/embed" \
      -H 'Content-Type: application/json' \
      -d "{\"model\":\"$model\",\"input\":\"warm\",\"keep_alive\":\"120s\"}" \
      -o /dev/null
  else
    local opts="\"num_predict\":1"
    [ -n "$ctx" ] && opts="$opts,\"num_ctx\":$ctx"
    curl -fsS --max-time 60 -X POST "$OLLAMA_HOST/api/generate" \
      -H 'Content-Type: application/json' \
      -d "{\"model\":\"$model\",\"prompt\":\"\",\"keep_alive\":\"120s\",\"options\":{$opts}}" \
      -o /dev/null
  fi
  local rc=$?
  echo "[$(date -Is)] refresh_pin $model rc=$rc"
  return $rc
}

for entry in "${PINNED[@]}"; do
  [ -z "$entry" ] && continue
  model="${entry%%|*}"; ctx="${entry##*|}"
  refresh_pin "$model" "$ctx" || true
done

# ---- (2) Drive recent-access via HELM probes ----
probe() {
  local task_type="$1"
  local lane="${2:-default}"
  local prompt="${3:-warm}"
  curl -fsS --max-time 30 -X POST "$HELM_URL" \
    -H 'Content-Type: application/json' \
    -d "{\"task_type\":\"$task_type\",\"agent_id\":\"helm-warm\",\"lane\":\"$lane\",\"prompt\":\"$prompt\"}" \
    -o /dev/null
  local rc=$?
  echo "[$(date -Is)] probe task_type=$task_type rc=$rc"
  return $rc
}

# Tier-1 small-model probes — every run, keeps e4b LRU position fresh
probe summarization
probe triage

# Tier-2 + extras — periodic only. Synthesis on min %20 == 10 keeps 35b warm
# WITHOUT making it the most-recent; the pin in (1) handles residency, this
# just keeps it from being completely cold.
MIN=$(date +%M)
case "$MIN" in
  0[02468]|1[02468]|2[02468]|3[02468]|4[02468]|5[02468])
    if [ $((10#$MIN % 20)) -eq 0 ]; then
      probe coding
    elif [ $((10#$MIN % 20)) -eq 10 ]; then
      probe synthesis
    fi
    ;;
esac

exit 0
