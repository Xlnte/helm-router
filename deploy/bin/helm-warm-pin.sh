#!/usr/bin/env bash
# HELM-218 (v2.13): source of truth for /usr/local/bin/helm-warm-pin.sh.
# Run every 60 s by helm-warm-pin.timer (User=<service-user>). Pins the memory embedder resident with
# keep_alive:-1 THROUGH HELM (agent "helm-warm-pin"), not straight at Ollama.
# HELM-237 wave 4 (20261029): qwen3-embedding:0.6b-q8_0 only. nomic-embed-text and
# mxbai-embed-large left the pin (their stores moved to qwen3 in waves 1-3; the two literal
# callers left, example-memory-index-embed and example-jobs-embed, reload on demand until wave 5 removes the models).
# the jobs app's harrier is pinned by its own channel pool units, not here.
#   - HELM honours keep_alive for this agent only (_embed_apply_keep_alive, with helm-bench*)
#   - helm-warm-pin is exempt in TESTING isolation and memory-critical in the thermal gate,
#     so the pin is admitted in TESTING and at RED
# A non-200 answer is reported on stderr (journal) and fails the unit; it does not retry or
# throttle. HELM decides admission; the next timer tick tries again.
# Deployment (operator/agent, sudo): install -m 0755 -o root -g root deploy/helm-warm-pin.sh /usr/local/bin/helm-warm-pin.sh
HELM_URL=${HELM_URL:-http://127.0.0.1:18790}
AGENT=helm-warm-pin
rc=0
for model in qwen3-embedding:0.6b-q8_0; do
  body=$(printf '{"model":"%s","input":"pin","keep_alive":-1,"agent_id":"%s","priority":2}' "$model" "$AGENT")
  code=$(curl -s -m 60 -o /dev/null -w '%{http_code}' "$HELM_URL/api/embed" \
    -H 'Content-Type: application/json' -H "X-HELM-Agent: $AGENT" -d "$body")
  if [ "$code" != "200" ]; then
    echo "helm-warm-pin: $model -> HTTP $code via $HELM_URL" >&2
    rc=1
  fi
done
exit $rc
