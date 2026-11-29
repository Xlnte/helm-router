# HELM-RESIDENCY.md — Model swap procedure and residency

**Service:** `helm-proxy.service` on 127.0.0.1:18790 — **a SYSTEM unit since 2026-08-27 (`User=<service-user>`,
`Restart=always`)**. Check it with `systemctl status helm-proxy.service`; the old
`systemctl --user --machine=<service-user>@` form reports *inactive* for a service that is running fine.
**Config:** `HELM_CONFIG_DIR/helm-routes.yaml` + `HELM_CONFIG_DIR/helm.conf` (the repo's `config/helm.conf` is a
stale byte-copy, not a symlink — editing it does nothing).
**Log:** `/var/log/helm/route.jsonl` (set by the unit; the `LOG_PATH=/tmp/helm.log` in `helm.conf` is dead).
**Audience:** the operator and on-call engineer
**Written:** 2026-04-27 (HELM-10) · **Rewritten:** 2026-09-05 (HELM-114) — superseded text in the appendix.

---

## BLUF

To swap a model in any tier (`LOCAL_CODER`, `LOCAL_HEAVY`, …):

1. **Make sure no benchmark isolation window is open** — `curl -s 127.0.0.1:18790/isolation | jq .mode`
   must be `TRAFFIC`. `TESTING` means a bench owns the GPU; `OFF` means HELM is deliberately
   forwarding nothing. Do not swap underneath either. (`docs/HELM-ISOLATION.md`.)
2. **Make sure the new model is pulled** in ollama.
3. **Edit `HELM_CONFIG_DIR/helm-routes.yaml`** — change the `model:` line under the tier; keep
   `context_window` unless the new model demands different.
4. **Reload HELM** via `curl http://127.0.0.1:18790/reload` (or `sudo systemctl kill -s HUP helm-proxy`).
5. **Verify** via a `/route` probe that the new model is selected.
6. **Residency is HELM's** — `helm-routes.yaml` `residency:` is authoritative; the warm-keeping units
   below keep the memory embedders resident, not chat tiers.

---

## 1. Tiers

**Do not quote a roster from this file.** `helm-routes.yaml` drifts constantly and is edited without a
deploy. Read it live:

```bash
curl -s 127.0.0.1:18790/models | jq '.tiers'
grep -nA3 '^  LOCAL_' HELM_CONFIG_DIR/helm-routes.yaml | sudo -u <service-user> cat   # tier -> model -> context_window
```

## 2. Pre-flight (before any swap)

```bash
ollama list | grep <new-model-tag>; ollama show <new-model-tag>
systemctl is-active helm-proxy.service; curl -s 127.0.0.1:18790/healthz | jq
curl -s 127.0.0.1:18790/isolation | jq '{mode,override_active,owner,expires_in_s}'   # must be TRAFFIC / false
curl -s 127.0.0.1:11434/api/ps | jq -c '.models[]|{name,expires_at}'                # what is warm now
```

If `mode` is `TESTING` or `OFF`, **stop.** Wait for it, or `helm-bench.py stop` if it is a dead bench.

## 3. The swap procedure

1. `ollama stop <old-model-tag>` (if resident) — `ollama ps` to confirm.
2. `ollama pull <new-model-tag>` (skip if pulled).
3. `sudo -u <service-user> vi HELM_CONFIG_DIR/helm-routes.yaml` — edit the tier's `model:` (keep `provider: ollama`;
   change `context_window` only deliberately — HELM injects it as `num_ctx`, so it is real).
4. `curl -s 127.0.0.1:18790/reload | jq` — `/var/log/helm/route.jsonl` shows `config_loaded`.
5. Probe:
   ```bash
   curl -s -i -X POST 127.0.0.1:18790/route -H 'Content-Type: application/json' \
     -d '{"task_type":"<classification-using-tier>","agent_id":"swap-probe","prompt":"hi","lane":"default"}' \
     | grep -iE "X-Helm-(Model|Tier|Provider)"
   ```
6. Smoke test through a real caller (TG `/r`, or `helm_route.helm_draft_reply`).

Back up first: `sudo -u <service-user> cp HELM_CONFIG_DIR/helm-routes.yaml HELM_CONFIG_DIR/helm-routes.yaml.bak.$(date +%Y%m%d-%H%M%S)`.

## 4. Warm-keeping — what actually exists (verified 2026-09-05)

| Unit | Scope | Cadence | What it does |
|---|---|---|---|
| `helm-warm-pin.timer` → `/usr/local/bin/helm-warm-pin.sh` | **system** | 60 s | 1× `POST :18790/api/embed keep_alive:-1` (`qwen3-embedding:0.6b-q8_0`) **through HELM** as agent `helm-warm-pin` (HELM-218 v2.13); nomic/mxbai dropped from the pin 20261029 (HELM-237) |
| `example-embed-probe.timer` → `<operator-home>/bin/embed_health_watchdog.py` | **<operator> `--user`** | 5 min | probes HELM `/v1/embeddings` for `qwen3-embedding:0.6b-q8_0` as `example-embed-probe` (HELM-237; was nomic + mxbai + qwen3); re-pin disabled since MEMSYS2-264 |
| ~~`ollama.service` `ExecStartPost=helm-warm-pins.sh`~~ | — | — | **disabled 20261016** (`/etc/systemd/system/ollama.service.d/warm-pins.conf.disabled-20261016`); the orphaned `/usr/local/bin/helm-warm-pins.sh` still pins nomic + mxbai straight at `:11434` and must not be re-enabled (wave 5 removes it) |
| ~~`helm-warm.timer`~~ | — | — | **disabled + inactive since 2026-06-14**; `helm-warm.service`/`helm.timer` are gone from disk |

Two consequences the old text never stated:

* **Bench scripts and these warm-keepers bypass HELM.** The 60-second pin has run *during every
  benchmark this box has produced*, and `BENCH_MODE` never touched it. Benchmark isolation now stops
  its cadence for the run (tier-1 quiesce) and issues one declared pin through HELM instead.
* Residency is **fluid**. `OLLAMA_MAX_LOADED_MODELS` lives in
  `/etc/systemd/system/ollama.service.d/override.conf` (5 on 2026-09-05; HELM-73 reads it live — never
  hardcode it). Two slots are held by the pinned embedders; a benchmark that expects more than three
  resident models trips HELM-73's `over_cap` (restart suppressed during TESTING, recorded as
  contamination).

## 5. Benchmarks and the GPU — the two retired mechanisms

`BENCH_MODE` (helm.conf, 2026-04) expressed "isolate" as `_gpu_blocked() → True`, so the routing chain
did the correct thing for a *measurement* — go to cloud — which was the wrong thing for the *intent*:
with `CLOUD_MASTER=true` it leaked other consumers' traffic to paid providers (HELM-99). The newest
bench orchestrator (`run_target3_regimen_20260821.py`) refused to use it for that reason.
`HELM_BENCH_MAINTENANCE_ALLOW` (2026-08-21) gated `dispatch()` only and missed embeddings — 83 % of
traffic. **Both are removed in HELM v1.4**; a leftover key is ignored and logged. The replacement is
`docs/HELM-ISOLATION.md` and `<ops-tree>/bench/helm-bench.py`.

## 6. Known model-specific gotchas

| Model | Notes |
|---|---|
| `huihui_ai/qwen3-coder-next-abliterated:q4_K` | Cold load ~30 s; ~37 tok/s; 0 % hallu in a 50-case test — trust but verify *code* output. |
| `gnremy/qwen3.5-abliterated:35b-a3b` | A3B MoE — 3B active. ~54 tok/s. |
| `qwen2.5vl:32b` / `qwen3-vl:4b` | Vision. Don't route non-image tasks here. |
| `huihui_ai/gemma-4-abliterated:26b` | **DENYLISTED for long-context** (2026-04-27) — looped on a long FastAPI-router coding prompt and a long finance-persona prompt. |
| `lapo/qwen3.6:35b-a3b-coding-int4` | **NON-FUNCTIONAL** on this hardware — needs MLX. Drop on sight. |

Benchmark evidence and rejections: `<ops-tree>/bench/` (`bench-index.jsonl`, `runs/<id>/run.json`
with `isolation_verified` from 2026-09-05) and Postgres `helm.bench_runs` / `helm.bench_run_models`.

## 7. Rolling back a swap

```bash
sudo -u <service-user> vi HELM_CONFIG_DIR/helm-routes.yaml      # restore the prior tag (or cp the .bak)
curl -s 127.0.0.1:18790/reload
ollama stop <bad-model>
curl -s -i -X POST 127.0.0.1:18790/route -d '…' | grep X-Helm-Model
```

## 8. Checklist

```
[ ] GET /isolation .mode == TRAFFIC (no bench window)
[ ] new model pulled (ollama list)
[ ] backup of helm-routes.yaml taken
[ ] old model stopped (ollama stop)
[ ] helm-routes.yaml edited
[ ] curl /reload returned ok (config_loaded in route.jsonl)
[ ] /route probe returns the new X-Helm-Model
[ ] live smoke test
```

## 9. Cross-references

- `/srv/helm/helm-proxy-v2.py` — the service binary (unit: `/etc/systemd/system/helm-proxy.service`)
- `HELM_CONFIG_DIR/helm.conf` · `HELM_CONFIG_DIR/helm-routes.yaml` — live config (repo copies are examples/snapshots)
- `docs/HELM-ISOLATION.md` — benchmark isolation (HELM-114)
- `<ops-tree>/bench/helm-bench.py` + `isolation-quiesce.yaml` — bench harness + quiesce roster
- `/etc/systemd/system/ollama.service.d/override.conf` — `OLLAMA_MAX_LOADED_MODELS` (read live)
- Tickets: HELM-114 (isolation), HELM-99 (cloud leak), MONITOR-32, HELM-73 (ollama monitor)

---

## Superseded — 2026-09-05 (H1: corrections edit the original; the old text lives here)

<!-- Kept verbatim for the record. Every item below was true when written (2026-04-27) and is no
longer true; do not act on it. -->

* Header `helm-proxy.service … (<service-user>, systemd-user)` — it has been a **system** unit since 2026-08-27.
* "The actual `helm-warm.timer` referenced by HELM-9 doesn't exist … Section 4 walks the timer spec" —
  the warm-keeping that exists is `helm-warm-pin.timer` (system, 60 s, direct to ollama) and
  `example-embed-probe.timer` (<operator> user, 5 min); `helm-warm.timer` was built, then disabled 2026-06-14.
* The 2026-04-27 tier table (`LOCAL_CODER huihui_ai/qwen3-coder-next-abliterated:q4_K`, `LOCAL_HEAVY
  gnremy/qwen3.5-abliterated:35b-a3b`, `LOCAL_MID/LIGHT/TINY g4u-mem`, `LOCAL_VISION qwen2.5vl:32b`,
  `LOCAL_UNFILTERED_FAST g4u-mem`, `CLOUD_PREMIUM openrouter/anthropic/claude-sonnet-4-6`,
  `CLOUD_FREE openrouter/auto`) — a frozen roster; read `helm-routes.yaml` live (H2).
* "`grep BENCH_MODE HELM_CONFIG_DIR/helm.conf` — should be 0 … If `BENCH_MODE=1`, stop … explicitly cancel
  via `helm-bench.py` then unset BENCH_MODE" — `BENCH_MODE` is retired (HELM-99); the check is now
  `GET /isolation`.
* "`/tmp/helm.log` should show a `config_loaded` event" — the log is `/var/log/helm/route.jsonl`.
* §3.1/§3.7 cron-line warm probes via `/route` `agent_id=warm-probe`, and the `sudo systemctl --user
  --machine=<service-user>@ {stop,start} helm-warm.timer` commands — no such cron line or user unit exists.
* §5 "Two-model residency (HELM-8) … `OLLAMA_MAX_LOADED_MODELS=2` — CURRENTLY 1" — the live value is
  read from `override.conf` (5 on 2026-09-05) and has been revised at least three times since.
* §9 "`<old-home>/helm-proxy-v2.py` — the service binary" — that path is a stale 2026-08-21 copy; the
  unit execs `/srv/helm/helm-proxy-v2.py`.
* §9 "`helm-bench.py` — uses BENCH_MODE" — it uses `POST /isolation/activate` (HELM-114).
