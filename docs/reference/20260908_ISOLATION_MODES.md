# HELM isolation modes — CLI quick reference (operator-facing)

> Historical note (2026-09-08), kept for reference and not linked from the docs index. Current behaviour is in [../HELM-ISOLATION.md](../HELM-ISOLATION.md); where the two differ, that page wins.

**Written:** 2026-09-08. **Audience:** the operator, at a terminal, switching HELM's isolation mode by hand.
**Full technical reference (contamination detection, recovery, tunables, log events):**
[HELM-ISOLATION.md](../HELM-ISOLATION.md) — this file does not duplicate that one, it is the short
CLI-first version for day-to-day use. If the two ever disagree, `HELM-ISOLATION.md` is the
source of truth.

**Where this is shown:** `https://<helm-host>:9456/manage.html` now displays the
live mode, run_id, owner and TTL remaining, polled from the read-only endpoint below. That page
is DISPLAY ONLY — there is no switch on it yet. Follow-up ticket to add one: see bottom of this
file.

---

## The three modes

| the operator's label | Code name | What it means |
|---|---|---|
| **TRAFFIC** | `TRAFFIC` | Normal. No gate. Every request routes exactly as it always has. |
| **BENCHMARKING** | `TESTING` | A benchmark owns the GPU. Every ollama-bound request is refused (`503 helm_isolation_active`) **except** the memory system (memory-system callers) and the benchmark harness itself. |
| **OFF** | `OFF` | HELM forwards NOTHING to ollama — not even the memory system. A deliberate bypass diagnostic, bounded to a short TTL (≤900s) and alerted loudly on entry and exit. |

The dashboard shows the code name in parentheses next to BENCHMARKING because that is what
appears in HELM's logs and JSON (`isolation_mode`, `mode`), so the two never look unrelated when
you're reading `route.jsonl` next to the dashboard.

**Fail-safe:** any unknown/malformed/expired state resolves to `TRAFFIC`. `OFF` is reachable only
through an explicit, valid, TTL-bounded activation — never a default.

---

## How to switch it (CLI)

**Token source:** `<operator-home>/.openclaw-token` (raw `HELM_FORCED_MODEL_TOKEN`). Never print its
value — read it straight into the `Authorization` header.

**Existing helper (reuse this, don't re-derive the curl calls by hand):**
`<operator-home>/benchmarks/20260906-memsys-tier1/helm_isolation.sh`

```bash
# activate BENCHMARKING (TESTING) with a run_id and a TTL in seconds (default 2400s if omitted)
helm_isolation.sh on <run_id> [ttl_s]

# deactivate, with a reason for the log
helm_isolation.sh off <run_id> [reason]

# read current status (no auth required — this is what manage.html polls)
helm_isolation.sh status
```

**Equivalent raw curl**, if you're not using the helper:

```bash
T=$(tr -d '\n\r' < <operator-home>/.openclaw-token)

# status (read-only, no auth)
curl -s http://127.0.0.1:18790/isolation | python3 -m json.tool

# activate BENCHMARKING (TESTING)
curl -sS -X POST http://127.0.0.1:18790/isolation/activate \
  -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
  -d '{"mode":"TESTING","ttl_s":3600,"owner":"operator","run_id":"my-run-1"}'

# deactivate (needs the token minted by activate — GET /isolation .token also carries it while active)
curl -sS -X POST http://127.0.0.1:18790/isolation/deactivate \
  -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
  -d '{"token":"<isolation-token-from-activate-or-GET->","reason":"done"}'

# OFF (bypass diagnostic — mandatory short ttl_s, max 900)
curl -sS -X POST http://127.0.0.1:18790/isolation/activate \
  -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
  -d '{"mode":"OFF","ttl_s":120,"owner":"operator-diag"}'
```

`/isolation/activate` and `/isolation/deactivate` are **loopback-only** (127.0.0.1) and
**Bearer-token-gated** — they are deliberately NOT exposed through Caddy `:9456`, so they can only
be called from a shell on <helm-host> itself, not from the dashboard or any tailnet browser. `GET
/isolation` is the one read-only, unauthenticated endpoint, and that is the one the dashboard
polls (proxied at `:9456/api/isolation`).

---

## What happens to running consumers when you switch

- **TRAFFIC → BENCHMARKING:** everything that isn't the memory system or the harness starts
  getting `503 helm_isolation_active` on its very next ollama-bound call. Callers that retry on
  503 (most do — see `retry_after_ms` in the response body) just back off and retry once the mode
  reverts; callers that don't retry will see failed requests until you deactivate or the TTL
  expires.
- **TRAFFIC/BENCHMARKING → OFF:** everything, including the memory system, starts getting `503
  helm_forwarding_off`. This is a deliberate violation of the "memory is never suspended" rule
  (the platform rule that memory traffic is never refused) — that's why it's capped at 900 seconds and alerts loudly on entry/exit. Use
  it only to prove nothing is reaching the GPU outside HELM, never as a routine control.
- **Any mode → TRAFFIC:** normal service resumes immediately, no manual recovery needed.
- A crashed/killed harness can never strand the platform in BENCHMARKING or OFF — the TTL is
  server-side and evaluated on every read, so it reverts on its own even if nobody calls
  deactivate.

---

## Follow-up: a UI switch, not just a display

A future radio-button control on `manage.html` so this can be switched
without the CLI is planned, not built (HELM-140).
