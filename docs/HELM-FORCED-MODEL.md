# HELM Forced Model Control — Operator Runbook

Purpose: temporarily force every request from flagged agents through one LLM,
typically for reproducible software-development builds where an orchestrating
assistant runs and tests but does not generate the code.

Feature notes: FEATURE_NOTES.md

## Quick reference

| Action | Command |
|---|---|
| Status | `curl -sS http://127.0.0.1:18790/forced-model/status \| jq` |
| List models | `curl -sS http://127.0.0.1:18790/models \| jq` |
| Enable (slash) | `/force-model <model_id> [reason]` |
| Disable (slash) | `/unforce-model [reason]` |
| Enable (curl) | see §Smoke test |
| Audit tail | `tail -f /var/log/helm/route.jsonl \| jq 'select(.event\|startswith("forced_model"))'` |

## Components

- State: `<old-home>/helm-state.json` (atomic JSON, world-readable, no secrets)
- Registry: `<old-home>/agent-flags.yaml` (which agents are VPs)
- Module:   `<old-home>/lib/forced_model.py` (state, scope, validation, token)
- Token:    `HELM_FORCED_MODEL_TOKEN` in `<old-home>/.openclaw/.env`
              (loaded by helm-proxy.service via `EnvironmentFile=`)
- Mirror:   `<operator-home>/.openclaw-token` (mode 0600, used by slash cmds)
- Audit:    `/var/log/helm/route.jsonl` (route + state-transition events mixed)

## Sandbox port for tests

Tests use `127.0.0.1:18793` (plain :18791 is owned by openclaw gateway,
:18792 by another python service). The pytest fixture in
the `conftest.py` of the forced-model test suite spawns a subprocess proxy
on that port with isolated state file and log; teardown SIGTERMs it.

Run tests:
    cd <test-suite-dir>
    python3 -m pytest tests/test_helm_forced_model.py -v -m integration
    python3 -m pytest tests/test_forced_model_unit.py -v

Both suites must be green. As of 2026-05-08: 19 integration + 16 unit = 35 tests.

## Token rotation

```bash
NEW=$(openssl rand -hex 32)
sudo -u <service-user> cp <old-home>/.openclaw/.env <old-home>/.openclaw/.env.bak-$(date +%Y%m%d-%H%M%S)
sudo -u <service-user> sed -i "s|^HELM_FORCED_MODEL_TOKEN=.*|HELM_FORCED_MODEL_TOKEN=$NEW|" <old-home>/.openclaw/.env
echo -n "$NEW" > <operator-home>/.openclaw-token
chmod 600 <operator-home>/.openclaw-token
sudo -u <service-user> XDG_RUNTIME_DIR=/run/user/$(id -u <service-user>) systemctl --user restart helm-proxy.service
unset NEW
```

## Failure modes

| Symptom | Cause | Recovery |
|---|---|---|
| 401 on enable | Token mismatch or env var unset | Run rotation procedure above. |
| 400 model_not_found | Ollama doesn't have that model | `ollama list` to verify; `ollama pull <model>` if missing. |
| Flagged-agent requests still hit default tier | Forced not enabled, or agent not flagged is_vp | `curl /forced-model/status`; check `agent-flags.yaml`. |
| 503 forced_model_unavailable_fail_closed | fail_closed policy + forced model 5xx | `/unforce-model` to revert, or pick a working model. |
| Audit events missing from JSONL | helm-proxy crashed | `journalctl --user -M <service-user>@ -u helm-proxy.service`; restart proxy. |

## Rollback to pre-feature state

```bash
sudo -u <service-user> XDG_RUNTIME_DIR=/run/user/$(id -u <service-user>) systemctl --user stop helm-proxy.service
sudo -u <service-user> cp <old-home>/helm-proxy-v2.py.bak-20260508-pre-forced-model <old-home>/helm-proxy-v2.py
sudo -u <service-user> cp <old-home>/.config/systemd/user/helm-proxy.service.bak-20260508-pre-envfile <old-home>/.config/systemd/user/helm-proxy.service
sudo -u <service-user> XDG_RUNTIME_DIR=/run/user/$(id -u <service-user>) systemctl --user daemon-reload
sudo -u <service-user> rm -f <old-home>/helm-state.json
sudo -u <service-user> XDG_RUNTIME_DIR=/run/user/$(id -u <service-user>) systemctl --user start helm-proxy.service
```

The `agent-flags.yaml`, `lib/forced_model.py`, and the env var token are
inert once the proxy is reverted — they can stay in place.

## Smoke test

```bash
TOKEN=$(cat <operator-home>/.openclaw-token)
echo "=== status before ==="
curl -sS http://127.0.0.1:18790/forced-model/status | jq
echo "=== enable a known-installed model ==="
curl -sS -X POST http://127.0.0.1:18790/forced-model/enable \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"model_id":"ollama/huihui_ai/gemma-4-abliterated:e4b","scope":"vp_agents","set_by":"smoke","reason":"runbook smoke","fallback_policy":"fail_closed"}' | jq
echo "=== route a flagged-agent request and check tier header ==="
curl -sS -X POST http://127.0.0.1:18790/route \
  -H "Content-Type: application/json" \
  -d '{"task_id":"smoke","agent_id":"vp-technology","task_type":"drafting","messages":[{"role":"user","content":"hi"}],"stream":false}' \
  -i | grep -i "x-helm-tier"
echo "=== status while enabled ==="
curl -sS http://127.0.0.1:18790/forced-model/status | jq
echo "=== disable ==="
curl -sS -X POST http://127.0.0.1:18790/forced-model/disable \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"set_by":"smoke","reason":"runbook smoke done"}' | jq
unset TOKEN
```

Expected: enable returns `{"ok":true,...}`, route shows `X-Helm-Tier: FORCED`,
disable returns `{"ok":true,"was_enabled":true,...}`.

## Security notes

- Token is shared-secret. Rotation procedure above must be used; never paste
  the token into chat/logs.
- HELM proxy binds 127.0.0.1 only; combined with network-membership auth, the surface
  is reachable only from on-box processes and Tailscale-authenticated operators.
  The bearer token is defense in depth, not the primary perimeter.
- `agent-flags.yaml` is world-readable (no secrets). Treat the file as a
  routing-policy artifact; edits should be reviewed.
- State file is world-readable. Audit log is in `/var/log/helm/` (root-owned
  dir, service-user-readable).
