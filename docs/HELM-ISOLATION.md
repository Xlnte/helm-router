# HELM-ISOLATION.md — benchmark isolation mode (TRAFFIC · TESTING · OFF)

**Service:** `helm-proxy.service` on 127.0.0.1:18790 (**SYSTEM unit since 2026-08-27, `User=<service-user>`**)
**Since:** HELM v1.4 (HELM-114, 2026-09-05). Resolves MONITOR-32, fixes HELM-99.
**Audience:** the operator and on-call engineer

---

## BLUF

Isolation is a **declared operator state** in HELM, orthogonal to the measured pressure state
(GREEN…RED), enforced at the **two** places every ollama-bound request passes, with a
**server-side deadline** so a crashed benchmark can never strand the platform.

| Mode | Meaning | Ollama-bound HELM traffic | Memory exempt? | Bench start |
|---|---|---|---|---|
| **`TRAFFIC`** | DEFAULT / normal. No gate. | admitted | n/a | permitted |
| **`TESTING`** | The GPU belongs to a benchmark. | **503 `helm_isolation_active`** except the exempt roster | **YES** | in progress |
| **`OFF`** | **HELM forwards NOTHING to ollama.** Bypass diagnostic. | **503 `helm_forwarding_off` for EVERYONE** | **NO** | refused |

Read the enum as *"HELM's forwarding is OFF"*, not *"the feature is off"*.

**Every defensive path resolves to `TRAFFIC`.** A typo'd `HELM_BENCHMARK_MODE`, an inline comment
in `helm.conf`, an exception inside the mode resolver, an expired activation, a malformed state
file — all yield `TRAFFIC`. `OFF` is reachable **only** through an explicit, valid, TTL-bounded
`POST /isolation/activate`, never from `helm.conf`, never from a default.

**Isolation is not total, and the run record says so.** Six direct-to-ollama consumers exist on this
box (below); HELM enforces where it can, the harness quiesces what we own, and everything else is
**measured** and stamped on the run as `isolation_verified: true|false` with the evidence.

---

## 1. Quick reference

```bash
# read (no auth)
curl -s 127.0.0.1:18790/isolation | jq '{mode,base_mode,override_active,run_id,owner,owner_alive,expires_in_s,blocked_total,exempt_total,contamination_count,exempt_roster_size,memory_roster_degraded}'
curl -s 127.0.0.1:18790/v1/pressure | jq '{state,isolation_mode,isolation_run_id,isolation_expires_in_s,exempt_roster_size}'
curl -s 127.0.0.1:18790/healthz   | jq '{forwarding,isolation_mode}'
curl -s '127.0.0.1:18790/callers?window_s=3600&limit=20' | jq '.callers[]|{agent_id,n,registered,exempt_under_isolation}'

# run a benchmark under isolation (the harness does preflight, quiesce, activate, restore)
<ops-tree>/bench/helm-bench.py run full-v4 --dry-run        # plan, zero side effects
<ops-tree>/bench/helm-bench.py run full-v4 --declare gnremy/qwen3.5-abliterated:35b-a3b ...
<ops-tree>/bench/helm-bench.py status | stop | recover

# mutate by hand (LOOPBACK ONLY; bearer = HELM_FORCED_MODEL_TOKEN, same as /forced-model/*)
AUTH="Authorization: Bearer $HELM_FORCED_MODEL_TOKEN"
curl -s -X POST 127.0.0.1:18790/isolation/activate   -H "$AUTH" -d '{"mode":"TESTING","ttl_s":3600,"owner":"operator","run_id":"manual-1"}'
curl -s -X POST 127.0.0.1:18790/isolation/deactivate -H "$AUTH" -d '{"token":"isol-…"}'
curl -s -X POST 127.0.0.1:18790/isolation/deactivate -H "$AUTH" -d '{"stale":true}'   # only if owner_pid is DEAD
```

---

## 2. How the mode is resolved — two sources, one accessor

| Source | Key | Values | Bounded? | Use |
|---|---|---|---|---|
| `helm.conf` **base mode** | `HELM_BENCHMARK_MODE` | `TRAFFIC` (default) · `TESTING` | no (hot-reload via `/reload`) | operator declares the box busy/free by hand. **`OFF` is rejected here and logged** (`helm_isolation_mode_rejected`). |
| API **override** | `POST /isolation/activate` | `TRAFFIC` · `TESTING` · `OFF` | **yes — TTL** | the harness, or an operator diagnostic. Reverts to the base mode on expiry. |

`_isolation_mode()` is the only reader; it evaluates the deadline on **every** call, so an expired
override reverts without any timer. The idle value is `None` (no override) — never `"OFF"`.

**TTL rules:** TESTING defaults to `HELM_ISOLATION_DEFAULT_TTL_S` (6 h) and **clamps** to
`HELM_ISOLATION_MAX_TTL_S` (24 h — must exceed the longest registered bench, `full-v4` = 14 h; the
clamp is logged). OFF **requires** `ttl_s` and **rejects** anything above
`HELM_ISOLATION_OFF_MAX_TTL_S` (900 s) with `400 ttl_exceeds_max` — a caller asking for four hours of
OFF has misunderstood, and clamping would hide that.

**Restart safety:** the active override is persisted to `config/helm-isolation.json` (runtime
state, deliberately **not** `helm.conf`). On start, in-window → restored (`helm_isolation_restored`);
expired → discarded (`helm_isolation_expired_on_start`).

**Feature kill-switch:** `HELM_ISOLATION_ENABLED=false` → mode is always `TRAFFIC`, activate returns 503.

---

## 3. The exempt roster — and how to inspect it before you rely on it

Under `TESTING` these are admitted:

1. the **memory system** — the registry-backed `never_cloud` roster in `helm-priorities.yaml`
   (the built-in memory-roster ids), **minus bare `embed`** (that is
   HELM's fallback label for *untagged* embeds — ~45 % of embed traffic — and a label is not an
   identity). This is the **same roster and the same matcher** the thermal RED policy uses, so "who
   is critical" has one answer on this box;
2. `helm-bench*` — the harness's own probes and its one declared warm pin;
3. `HELM_ISOLATION_EXTRA_EXEMPT` substrings — **adds**, never replaces.

Matching is forward-only (`key in agent_id`): `mem` does not match. No request body can opt itself out.
**`example-grader-embed` (the idea pipeline, ~180 k req/7 d) is NOT exempt — that is the single largest thing
isolation actually stops.**

Inspect: `GET /isolation .exempt_roster`, or per live caller `GET /callers .callers[].exempt_under_isolation`.

### 3.1 An under-strength roster degrades PERMISSIVE (FIX-NOW shipped with v1.4)

`helm-priorities.yaml` warns that a registry sync can drop `never_cloud`. An empty roster used to mean
"nobody is memory-critical": thermal RED would defer the memory system, and TESTING would **refuse**
it — the one thing the platform forbids — while looking like a working benchmark. Now a roster below
`exempt_roster_min` (3) is treated as **broken config** and the proxy falls back to its **built-in
memory roster** (the built-in memory-roster ids — pinned to the registry
roster by a test): memory keeps its exemption under thermal RED and under TESTING, **everyone else
stays governed** (thermal RED keeps protecting the hardware; TESTING keeps isolating). It is logged
(`helm_memory_roster_degraded`, throttled), counted, published as `exempt_roster_size` /
`memory_roster_degraded` on `/isolation` and `/v1/pressure` (`exempt_roster` shows the roster actually
in force), and **the harness preflight aborts on it**. `OFF` still refuses everyone regardless.

---

## 4. What a refused caller sees

```
HTTP 503   Retry-After: <s>   X-HELM-Isolation: TESTING|OFF   X-HELM-Admitted: false
{"error":"helm_isolation_active",          // or "helm_forwarding_off" under OFF — DISTINCT
 "status":"deferred","reason":"helm_isolation_testing","retry_after_ms":120000,
 "isolation_mode":"TESTING","isolation_expires_in_s":3412,"bench_run_id":"bench-0042",
 "message":"… This is a POLICY refusal, not a HELM outage — do not fall back to ollama directly …"}
```

The body is a superset of the thermal deferred shape, so existing 429/503 handling keeps
working. `isolation_expires_in_s` is exposed on purpose: ~2.2 req/s across a dozen services with a
fixed retry interval is a thundering herd the moment the window closes — jitter around the window.
`Retry-After` is capped at the window's remaining time.

**A refusal does no I/O** — no WaitingRoom, no thermal read, no ollama socket, no `nvidia-smi` — and
is terminal in the fallback chain (it never walks on to a cloud tier; that would be HELM-99 by another
route). The fleet `hang_watchdog` classifies a 503 as alive, not hung, so refusals cannot accumulate
toward a helm-proxy restart. If `helm-proxy` is ever given a `watchdog:` block in `fleet.yaml`, the
bench preflight must first run the purpose-built hold: `hang_watchdog.py hold helm-proxy 2h`.

**Client contract (The messenger app's lesson):** a client that "tries HELM, falls back to raw
ollama on error" turns the gate into the very contention it exists to prevent. Treat
`helm_isolation_active` / `helm_forwarding_off` as *back off*, never as *HELM is down*. The messenger app's
fallback was removed on 2026-09-05 by design; its service is additionally on the tier-2 quiesce roster.

---

## 5. The bypass gap — stated honestly

HELM cannot make the GPU exclusive. Direct-to-`:11434` consumers found 2026-09-05:

| # | Caller | Cadence | Handling |
|---|---|---|---|
| 1 | `helm-warm-pin.timer` → `/usr/local/bin/helm-warm-pin.sh`, 2× `/api/embed keep_alive:-1` | **every 60 s** (system timer) | **quiesced, tier 1** (enabled). It has re-pinned two embedders throughout every benchmark ever run on this box. |
| 2 | `example-embed-probe.timer` → `<operator-home>/bin/embed_health_watchdog.py` | every 5 min (**<operator> `--user`** timer) | quiesced, tier 1 (enabled) |
| 3 | `example-memory-augment.service` → `example_memory_augment.py:288` `/api/embeddings` | continuous | tier 2 (disabled). Memory-critical, exempt anyway. **Prefer the repoint** to HELM `/api/embed` + explicit `agent_id` (cross-lane; needs a memory-augment ticket). |
| 4 | `example-crm-tg.service` `/sw build` prewarm (`sw_build_loop.py:390`) | user-triggered | observe-only → `foreign_gpu_pid` |
| 5 | `example-messenger.service` (fallback removed 2026-09-05) | on message | tier 2 (disabled) — the operator: stop during a benchmark |
| 6 | the benchmark scripts themselves | — | intentional (FROZEN direct-access convention; do not route the bench through HELM) |

Plus: `ollama.service` `ExecStartPost=helm-warm-pins.sh` re-pins on **any** ollama restart (which is
why HELM-73's restart is suppressed during TESTING); the memory-system container is an intentionally
exempt direct consumer (MONITOR-32); and **`example-stt-svc` holds ~1.7 GB of VRAM permanently** (pid seen
2026-09-05) — expected in every `foreign_gpu_pid` list until it is moved or documented otherwise.
Control-plane readers (`/api/ps`, `/api/tags`, `/api/version`) bypass HELM but consume no GPU.

**Network posture (out of lane, escalated):** ollama binds `0.0.0.0` behind a `ufw` that defaults to
allow-inbound with no rule on 11434 — the GPU is reachable unauthenticated from the LAN. Isolation can
never be complete while that stands.

### 5.1 Historical benchmarks

Every benchmark before 2026-09-05 ran with the 60-second warm-pin re-pinning two embedders and with
`BENCH_MODE` (which never touched it). **Historical runs are not retro-stamped** — there is no
evidence to stamp them with. New runs carry `isolation_verified`.

---

## 6. Quiesce (L2) — `<ops-tree>/bench/isolation-quiesce.yaml`

Config, not code. Every entry carries an explicit `scope:` (`system` / `user` / `user:<name>`) — the
system-vs-`--user` scope defect has cost this platform real hours twice. The harness asserts the stop
**and** the restore with `is-active` in the entry's scope and never trusts `systemctl`'s exit code.

* **Tier 1** (warm-keepers) — enabled. After stopping the cadence the harness issues **one** declared
  `keep_alive:-1` pin for `nomic-embed-text` and `mxbai-embed-large` **through HELM**
  (`agent_id helm-bench-warmpin`) so the exempt memory system takes no cold-load latency; tier-1 chat
  is not pinned (nothing will call it). HELM honours `keep_alive` on the embed path **only for
  `helm-bench*` callers** — any other caller's `keep_alive` is stripped and logged
  (`embed_keep_alive_dropped`), so nobody else can pin a model into HELM-73's `over_cap`. Two of `OLLAMA_MAX_LOADED_MODELS` slots are therefore held
  for the run — `model_slots_reserved` on the run record.
* **Tier 2** (real services) — **disabled** by default: `HELM_ISOLATION_QUIESCE_TIER2=true` enables it
  for a run. Stopping a service is a large-blast-radius action: confirm before doing it.
* **Restore** is unconditional (`finally`) and verified; a failed restore pages via alertlib
  (`helm-bench-restore-failed`).

**THE ONE RECOVERY YOU MUST KNOW.** HELM's TTL expires the *gate* by itself. **Nothing server-side can
restart a client-stopped timer.** If the harness is SIGKILLed mid-run the two tier-1 timers stay
stopped. Recover with:

```
-----> <ops-tree>/bench/helm-bench.py recover
# or by hand, in the RIGHT scopes:
-----> sudo systemctl start helm-warm-pin.timer
-----> systemctl --user start example-embed-probe.timer          # as <operator>
```

---

## 7. Reading `isolation_verified`

`run.json` / `bench-index.jsonl` are `schema_version: 2` with an `isolation` block. The verdict is
**never null**:

```
isolation_verified = activated AND NOT expired_before_end
                     AND contamination(kinds foreign_gpu_pid|unrouted_model|h73_incident|model_mismatch) == []
                     AND quiesce.restore_failures == []  AND deactivation confirmed
```

| Contamination kind | Meaning |
|---|---|
| `foreign_gpu_pid` | a compute-app PID that is neither an ollama runner nor in the harness's process tree (`example-stt-svc` today) |
| `unrouted_model` | a model became resident / its `expires_at` advanced without HELM forwarding it and without the harness declaring it — **only when `--declare` was given** |
| `undeclared_model` | the same observation with nothing declared: **informational, not contamination** — HELM cannot attribute an ollama load to a caller; `attribution_complete: false` says the verdict has limited coverage. Pass `--declare` to enable real detection |
| `h73_incident` | HELM-73 saw `over_cap` / `failure_rate` during the window (restart suppressed, bundle written) |
| `model_mismatch` | a declared model was never observed resident — the bench did not run what it thought it ran |

Sampling is every `HELM_ISOLATION_SAMPLE_INTERVAL_S` (10 s) from the HELM-73 loop; **a model resident
for less than one interval can be missed** (`samples`, `sample_interval_s` on the record). The list is
bounded (`HELM_ISOLATION_CONTAMINATION_MAX`, 200) and the first occurrence of each kind is never evicted.

Postgres: `helm.bench_runs` (one row per window) + `helm.bench_run_models` (one row per model —
*"when did we last benchmark X?"*), fed by `telemetry/ingest.py` from the `helm_isolation_run`
event; row-count fuse `HELM_BENCH_RUNS_KEEP` (5000 = decades; a runaway guard, not a retention policy).

---

## 8. OFF — the bypass diagnostic procedure

`OFF` deliberately violates the platform rule that memory traffic is never refused, so it is bounded (TTL ≤ 900 s), loud
(alertlib `helm-isolation-off` on entry and exit; falls back to the proxy's own operator-bot sender when the
proxy cannot reach alertlib's credentials) and API-only.

```bash
# 0. baseline
nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv
curl -s 127.0.0.1:11434/api/ps | jq -c '.models[]|{name,expires_at}'
# 1. OFF for 120 s (advertised default: GET /isolation .limits.off_default_ttl_s)
T=$(curl -s -X POST 127.0.0.1:18790/isolation/activate -H "$AUTH" -d '{"mode":"OFF","ttl_s":120,"owner":"operator-diag"}' | jq -r .token)
# 2. sample every 10 s; after HELM's own in-flight requests drain, ANYTHING still active is a bypass
for i in $(seq 1 10); do sleep 10; nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv,noheader; curl -s 127.0.0.1:11434/api/ps | jq -c '.models[]|{name,expires_at}'; done
curl -s 127.0.0.1:18790/isolation | jq '{models_seen,contamination}'
# 3. resolve a PID to a unit
cat /proc/<pid>/cgroup
# 4. end early (or let it expire)
curl -s -X POST 127.0.0.1:18790/isolation/deactivate -H "$AUTH" -d "{\"token\":\"$T\"}"
```

**Known-expected baseline (do not re-report as discoveries):** the benchmark harness if one is
running, **the memory system** (MONITOR-32), **`example-stt-svc`** (VRAM, no ollama traffic), and — until
repointed — **memory-augment**. Everything else is a finding.

**Deploy prerequisite for the alert:** the proxy runs as `<service-user>`, who cannot read
`<secrets-dir>/alertlib.env`; alertlib then spools the incident but cannot send, and the
proxy falls back to `PRESI_BOT_TOKEN` in `helm.conf`. The `helm_isolation_alert` event records
`sent_via: alertlib|presi|none` — check it after the first OFF.

---

## 9. Recovery

| Symptom | Do |
|---|---|
| `GET /isolation` shows `override_active: true`, `owner_alive: false` | `helm-bench.py recover` (clears it, logged `helm_isolation_stale_cleared`) or `POST /isolation/deactivate {"stale":true}` |
| `owner_alive: true` but you want it gone | `helm-bench.py stop` (SIGTERM → its `finally` deactivates + restores) |
| timers stopped after a SIGKILL | `helm-bench.py recover` (§6) |
| memory system refused during TESTING | check `exempt_roster_size` on `/isolation`; `helm_memory_roster_degraded` in the log; restore `never_cloud` + `/reload` |
| everything 503 and nobody expects it | `curl 127.0.0.1:18790/healthz` → `forwarding: "off"` means a deliberate OFF; `GET /isolation .owner` names who; it expires by itself (≤ 900 s) |
| feature suspected in a fault | `HELM_ISOLATION_ENABLED=false` in `helm.conf` + `/reload` — instant TRAFFIC, no restart |

---

## 10. Tunables (`helm.conf`, comment-free lines, hot-reload)

See `config/helm.conf.example` — `HELM_BENCHMARK_MODE`, `HELM_ISOLATION_ENABLED`,
`HELM_ISOLATION_EXTRA_EXEMPT`, `HELM_ISOLATION_SAMPLE_INTERVAL_S`, `HELM_ISOLATION_DEFAULT_TTL_S`,
`HELM_ISOLATION_MAX_TTL_S`, `HELM_ISOLATION_OFF_DEFAULT_TTL_S`, `HELM_ISOLATION_OFF_MAX_TTL_S`,
`HELM_ISOLATION_SUPPRESS_H73_RESTART`, `HELM_ISOLATION_DEFAULT_RETRY_AFTER_MS`,
`HELM_ISOLATION_CONTAMINATION_MAX`, `HELM_ISOLATION_ALERT_ENABLED`; ingest: `HELM_BENCH_RUNS_KEEP`.

**Retired:** `BENCH_MODE` (made `_gpu_blocked()` lie → chain preferred cloud → paid leak, HELM-99) and
`HELM_BENCH_MAINTENANCE_ALLOW` (gated `dispatch()` only → missed embeddings, 83 % of traffic). A
leftover key is ignored and logged (`helm_retired_key_ignored`).

## 11. Log events

`helm_isolation_activated` · `_rearmed` · `_deactivated` · `_expired` · `_expired_on_start` ·
`_restored` · `_stale_cleared` · `_refused` (per refusal) · `_run` (the record; ingested) ·
`_mode_rejected` · `_mode_error` · `_admit_error` · `_sample_error` · `_persist_error` ·
`_ttl_clamped` · `_alert` · `_unauth_attempt` · `helm_memory_roster_degraded` · `helm_retired_key_ignored`.
