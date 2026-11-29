# HELM SWDEV Resource-Orchestration Technical Specification

> Historical design document (2026-10-12), kept for reference and not linked from the docs index. It is a proposal, not a description of shipped behaviour.

**Status:** Proposed architecture for implementation review  
**Date:** 2026-10-12  
**Scope:** HELM software-development mode for sustained use of the large local coder on a single GB10-class workstation while preserving the live memory/search system.  
**Decision authority:** the orchestrating assistant owns software-development decisions and decides when to invoke or escalate to the large coder. HELM owns resource admission, residency, protection, scheduling, and recovery.

## 0. Executive decision

Build **SWDEV as a HELM-owned, lease-based resource orchestration mode**, not as a client-side script and not as a fourth static Ollama topology.

The core rule is:

> **Claude decides what work should be done and when the large coder is justified. HELM decides whether the machine can safely run it and dynamically makes/holds the required resource envelope without sacrificing the memory system.**

SWDEV must preserve the complete interactive memory path, not merely the embedding models. The protected baseline is:

1. `qwen3-embedding` for memory-search.
2. `nomic-embed-text` for memory-index / compatible 768-dim consumers.
3. `mxbai-embed-large` for its 1024-dim consumers.
4. `helm-hf-worker` reranker used by memory-search.
5. memory-search/PostgreSQL/search services and the memory callers already classified as memory-critical.
6. the memory system memory extraction.
7. The smallest summarizer model required by memory extraction, on the tiny pool.

Everything else becomes either **paused**, **deferred**, or **opportunistic** during SWDEV.

The large coder is `qwen3-coder-next:q4_K_M`. It should be loaded once at SWDEV entry, kept resident for the active development lease, and explicitly unloaded only when SWDEV ends or when HELM must enter a full recovery window.

## 1. Goals

1. Make the large coder practically usable for real software-development sessions instead of paying repeated cold-load penalties.
2. Never evict the live embedders or break memory-search/memory-index search to make the coder fit.
3. Preserve memory extraction so new development work can continue to enter the memory system during SWDEV.
4. Give Claude final authority over development decisions, escalation, acceptance, and review.
5. Let productive coder sessions continue beyond 45 minutes without an arbitrary shutdown.
6. Guarantee a minimum useful SWDEV run so the system does not thrash between normal and coder states.
7. Give deferred work controlled opportunities to catch up during long development sessions.
8. Admit a small noncritical summarization workload only when measured headroom says it is safe.
9. Make every SWDEV transition observable, reversible, and auditable.

## 2. Non-goals

1. Do not redesign the measured tiny-pool channel count. Keep 6 channels in normal TRAFFIC mode.
2. Do not add embedder parallel lanes simply to improve average performance. The observed queue wait does not justify it.
3. Do not let the coder directly own resource policy.
4. Do not permit background work to evict protected memory components.
5. Do not make SWDEV-CLOUD part of the first production implementation.
6. Do not kill a healthy active coder inference merely because a timer expired.

## 3. Architectural principles

### 3.1 Decision plane vs execution plane

**Claude / Claude Code = development decision plane.** It may:
- choose whether the task needs the large coder;
- divide work into coder jobs;
- inspect memory/retrieval results;
- review patches and tests;
- reject or request revisions;
- decide when the project is complete.

**HELM = resource-control plane.** It may:
- enter/exit SWDEV;
- pause/defer callers;
- perform memory-fit checks;
- warm/load/unload models;
- enforce thermal and memory safety;
- keep protected services alive;
- open catch-up windows;
- expose status and telemetry.

**Large local coder = execution plane.** It receives bounded coding jobs and returns code/analysis/results. It does not decide what system services may be stopped.

### 3.2 Memory is infrastructure, not optional background work

The memory stack is a protected dependency of the development cycle. Claude and the coder may need historical project context, prior decisions, code knowledge, and retrieval while development is underway. Therefore the memory/search path remains live throughout SWDEV.

### 3.3 Never trade reliability for theoretical utilization

A model being technically loadable is not enough. SWDEV admission requires a safety envelope that includes real free memory, swap headroom, thermal state, protected services, and pending reservations.

## 4. Required topology before SWDEV is enabled

SWDEV must not ship as enabled until the following are complete.

### 4.1 Enable the dedicated embed pool

Run the three embedders in `ollama-pool@embed` on `127.0.0.1:11536` and route all corresponding HELM embedding requests there.

Purpose: a coder or 35B load on main Ollama must be unable to trigger Ollama's OOM eviction cascade against the embedders.

Normal configuration remains:
- `OLLAMA_MAX_LOADED_MODELS=4`
- `OLLAMA_KEEP_ALIVE=-1`
- one resident slot for each of the three embedders plus one spare
- effective embedder concurrency remains whatever Ollama actually supports; do not assume `OLLAMA_NUM_PARALLEL=4` means four lanes per embedder.

### 4.2 Ship HELM-235

Move all `huihui-e2b-16k` small-model tiers to the tiny pool so main Ollama does not carry a duplicate 10–15 GB runtime copy.

This includes at minimum:
- LOCAL_MID
- LOCAL_LIGHT
- LOCAL_TINY
- LOCAL_UNFILTERED_FAST
- LOCAL_OCR_PRIMARY where supported by the already-built tiny runner

Retire or re-point `LOCAL_CODER_SMALL` if it would otherwise cause a second unnecessary small-model runtime to load on main.

### 4.3 Fix memfit inputs

The existing fit check must no longer rely primarily on Linux `MemAvailable`.

SWDEV admission must evaluate at least:
- MemAvailable
- MemFree
- SwapFree
- current resident-model footprint by Ollama process
- pending cold-load reservations
- protected-process footprint
- coder projected load including runtime/KV/cache overhead
- thermal control state

## 5. SWDEV state machine

Implement SWDEV as a sub-state machine under HELM's operator-control layer. It must be mutually exclusive with TESTING and OFF.

### 5.1 States

`TRAFFIC -> SWDEV_PREP -> SWDEV_ACTIVE -> SWDEV_CATCHUP -> SWDEV_ACTIVE -> SWDEV_DRAIN -> TRAFFIC`

Error path:

`SWDEV_* -> SWDEV_FAULT -> TRAFFIC`

A fault must fail back to TRAFFIC, while protected memory services remain untouched.

### 5.2 SWDEV_PREP

On `coder on` or an approved Claude escalation:

1. Refuse entry if TESTING or OFF already owns the machine.
2. Mark noncritical work as deferred so new jobs do not create additional load.
3. Drain currently running noncritical jobs; do not kill already-running requests merely to accelerate transition.
4. Refuse/defer the 35B model for the full SWDEV lease.
5. Verify embed pool health and all protected memory components.
6. Reduce tiny-pool admission for non-memory work to zero.
7. Keep memory extraction admitted on the tiny pool.
8. Optionally reduce the tiny pool's **effective HELM admission cap** to 1–2 channels for the SWDEV session. Prefer admission control over restarting Ollama merely to change `OLLAMA_NUM_PARALLEL`.
9. Run SWDEV memfit.
10. Warm the large coder with a small request.
11. Confirm successful residency and health.
12. Enter SWDEV_ACTIVE.

If fit or warm-up fails, revert admission changes and return to TRAFFIC with a structured reason.

## 6. Workload classes during SWDEV

### 6.1 PROTECTED: always admitted

- qwen3-embedding / memory-search embedding
- nomic embedding
- mxbai embedding
- memory-search live search
- memory-index live retrieval/search
- `helm-hf-worker` reranking
- the memory system memory extraction
- memory-critical memory-system callers already on HELM's memory roster
- HELM control/health traffic

Protected traffic keeps its existing highest safety exemptions where appropriate.

### 6.2 CODER: admitted and preferred

- `LOCAL_CODER` / `qwen3-coder-next:q4_K_M`
- Claude-approved coder jobs
- coder harness health/heartbeat calls

The coder gets one real execution lane. HELM must not admit multiple requests merely because the box-wide waiting-room limit is larger.

### 6.3 DEFERRED: paused until catch-up or exit

Default list:
- crawler bulk Stage B work
- memory-search bulk imports/re-embedding
- Reddit extraction / 35B synthesis jobs
- other 35B-class jobs
- grader bulk extraction/scoring that is not part of live memory service
- intake background capture/exec
- other P5–P7 bulk jobs mapped to the small model or 35B

Default behavior: **503 with structured `Retry-After`**, not long HELM holds. Existing long holds have a known risk of client timeouts/zombie queues. Background keepers/importers must be updated to honor Retry-After with jitter.

### 6.4 OPPORTUNISTIC: nice-to-have only

Non-memory email/document summarization may run on the smallest summarizer LLM only if the headroom governor says it is safe.

Rules:
- maximum 1 opportunistic summarizer request at a time during SWDEV;
- lower priority than coder and all memory traffic;
- never causes a model load that is not already resident;
- preempt admission immediately on memory or thermal pressure;
- no queue accumulation inside Ollama;
- disabled during SWDEV_PREP and during a coder cold/warm-up load;
- enabled only after the coder has been resident and stable for a minimum observation period.

This is the correct place to keep email summaries flowing without making them a requirement for SWDEV success.

## 7. SWDEV timing and lease policy

### 7.1 Minimum useful session

Default `SWDEV_MIN_LEASE = 20 minutes`.

Once SWDEV_ACTIVE begins, HELM should not auto-exit because of ordinary inactivity before the 20-minute minimum lease expires. Manual `coder off`, safety faults, TESTING handoff, or operator override may end it earlier.

Reason: repeated unload/reload cycles are more expensive and riskier than keeping a successfully loaded coder resident for a meaningful work block.

### 7.2 Productive extension after 45 minutes

`SWDEV_LONG_RUN_THRESHOLD = 45 minutes`.

After 45 minutes, **there is no automatic shutdown**. If Claude/coder activity is healthy, the SWDEV lease auto-renews. Productive work may continue for hours.

A session is considered productive/healthy when at least one of the following has occurred inside the heartbeat window:
- active coder request is streaming or executing;
- coder harness heartbeat reports an active project/job;
- Claude has an open SWDEV job with recent tool/test/git progress;
- a coder result was returned and another accepted job is queued.

### 7.3 Catch-up after 60 minutes

`SWDEV_CATCHUP_AFTER = 60 minutes`.
`SWDEV_CATCHUP_TARGET = 20 minutes`.

After 60 continuous minutes in SWDEV, HELM should open a **20-minute catch-up opportunity** at the next safe inference/job boundary.

Catch-up is cooperative, not destructive:
- do not abort a healthy active coder inference;
- keep the coder resident unless full memory recovery is required;
- admit protected memory work normally;
- temporarily admit selected deferred small-model/bulk-embed work at low concurrency if it fits alongside the resident coder;
- continue refusing the 35B while the coder is resident;
- give live search priority over bulk import embedding;
- allow at most one low-priority bulk/summarization lane at a time unless measurements prove more is safe.

If the coder immediately needs the resources, SWDEV_ACTIVE wins and catch-up closes early.

If meaningful deferred work cannot coexist because the coder leaves insufficient memory, record `catchup_constrained=true` and defer full recovery until coder unload/exit. Do not unload a productive coder solely to satisfy the 60-minute clock.

### 7.4 Full recovery window

A full recovery window that unloads the coder is allowed when:
- Claude marks a project checkpoint and no coder job is active;
- operator requests it;
- headroom falls below hard limits;
- a long session has a safe project boundary and deferred work exceeds configured backlog/SLA thresholds.

Default full recovery duration: 20 minutes. At completion, re-enter SWDEV only if Claude still has an active development lease and memfit passes again.

## 8. Keep-alive and residency

During SWDEV_ACTIVE:

1. Override the coder request's `keep_alive` to session-resident behavior (`-1` or an equivalent HELM-managed lease) rather than the normal 120-second Ollama default.
2. Do not depend on Ollama idle expiry to manage the SWDEV lifecycle.
3. On SWDEV_DRAIN, explicitly send `keep_alive: 0` to unload the coder after active requests finish.
4. Verify unload before re-admitting the 35B.
5. Embedders stay pinned in the dedicated embed pool for the life of that process.
6. Tiny summarizer stays resident because memory extraction requires it, but HELM throttles its non-memory admission.

## 9. Memory-fit policy

Do not hard-code a single 74 GB number as the whole policy. Use a dynamic projected-fit calculation, with 74 GB retained as the initial coder-specific minimum gate until enough production measurements exist.

### 9.1 Proposed admission equation

`projected_required = coder_runtime_estimate + coder_KV_cache + coder_prompt_cache + safety_overhead + pending_reservations`

Admit only when all are true:

1. `MemAvailable >= projected_required + protected_reserve`
2. `MemFree >= MEMFREE_FLOOR`
3. `SwapFree >= SWAPFREE_FLOOR`
4. protected embed/tiny/memory processes are healthy
5. no incompatible 35B load is active
6. thermal control state permits a new large-model admission
7. there is no other pending large cold-load reservation

Initial conservative values for benchmarking:
- coder gate: **>= 74 GiB MemAvailable** after drain, matching the current 65.9 GiB estimate plus ~8 GiB operating floor;
- `MemFree` floor: **8 GiB**;
- `SwapFree` floor: **4 GiB hard minimum, 8 GiB preferred**.

These last two are initial safety settings, not measured final values. Record them as tunables and validate under TESTING before production lock.

### 9.2 Pressure response while active

- Warning threshold: stop opportunistic summarization and bulk catch-up immediately.
- Higher threshold: stop admitting new coder jobs but allow current inference to finish if safe.
- Critical/OOM-risk threshold: drain current work if possible, explicitly unload coder, alert, and fall back to TRAFFIC.
- Never unload the embed pool as the first response.

## 10. Hung detection

Elapsed wall time is not proof of a hung project. A 45-, 60-, or 90-minute development project may be healthy.

Detect hangs from missing progress signals.

### 10.1 Required heartbeats

The coder/Claude harness should emit:
- session id
- project id
- job id
- state: `thinking | generating | tool | test | waiting_review | idle`
- monotonic progress timestamp
- optional token/output counter
- optional child-process/test command status

Recommended heartbeat: every 30–60 seconds while a project is active.

### 10.2 Suspected hang

A request is `SUSPECTED_HUNG` only when there is no model output/progress heartbeat for a configured interval **and** supporting telemetry shows no legitimate active tool/test operation.

Initial threshold: 10 minutes without progress after warm load, with one grace/recheck cycle.

Action:
1. alert/log;
2. inspect active inference/tool state;
3. cancel/retry the individual job once if safe;
4. do not tear down the whole SWDEV session merely because one job hung;
5. after repeated failures, drain coder and return to TRAFFIC.

## 11. Claude integration

### 11.1 Escalation policy

Claude remains the final software-development authority.

Recommended flow:
1. Claude analyzes the task and retrieves memory/context.
2. Claude performs lightweight planning/review itself.
3. Claude requests `SWDEV acquire` when the large coder adds value.
4. HELM prepares and returns either `READY` or a structured refusal with missing headroom/owner conflict.
5. Claude submits one or more coder jobs.
6. Claude reviews output, tests, diffs, and architecture impact.
7. Claude decides whether to continue, revise, or end the session.
8. Claude sends `SWDEV release` at the project boundary; HELM may also auto-release after the lease becomes idle beyond policy.

### 11.2 Existing file-poll interface

The current Claude Code `file_poll` job interface can remain the first integration surface, but its fixed `timeout_sec: 1800` is too short for the desired long project behavior if it represents whole-project lifetime.

Change semantics so:
- per-call timeout remains bounded;
- SWDEV session lifetime is independent and renewable;
- project heartbeat prevents session expiry;
- a single 30-minute transport timeout cannot terminate a healthy >45-minute development session.

## 12. API / operator interface

Recommended endpoints:

### `POST /swdev/acquire`
Request:
- owner
- project_id
- requested_by (`manual|claude_code|harness`)
- minimum_lease_min (default 20)

Response:
- session_id
- state
- memfit snapshot
- protected services health
- coder warm status
- deferred caller classes
- lease timestamps

### `POST /swdev/release`
Gracefully drains active coder job, unloads coder, reopens normal lanes.

### `POST /swdev/heartbeat`
Updates project/job progress and renews the active lease.

### `GET /swdev`
Returns full SWDEV status.

### `GET /mode`
Extend existing operator status to show:
- primary mode: TRAFFIC / TESTING / OFF
- SWDEV state
- session owner/project
- elapsed and lease time
- next catch-up eligibility
- coder resident/active
- protected services status
- deferred counts
- opportunistic summarizer enabled/disabled + reason
- MemAvailable/MemFree/SwapFree
- thermal state

CLI/Telegram aliases may map to:
- `coder on`
- `coder off`
- `coder status`
- `coder catchup`

## 13. Scheduler and priority rules

Within SWDEV:

1. memory-critical live calls
2. active coder inference / Claude-approved coder jobs
3. memory extraction summarizer
4. interactive non-bulk retrieval needed by the development session
5. opportunistic email/document summarization, one lane max
6. catch-up bulk embedding / crawler work
7. all other deferred work

Bulk import must use bounded batches and low HELM priority. Live search must never sit behind a long bulk batch when HELM can break it into smaller admission units.

## 14. Embedder policy

Keep one effective lane per embedder unless a future controlled benchmark demonstrates real benefit from higher concurrency.

Observed behavior says the present problem is not average lane capacity. The main improvements are:
- prevent eviction/cold reloads with the dedicated embed pool;
- priority-separate live search from bulk imports;
- use larger efficient re-embed batches where appropriate without blocking interactive search.

Do not change embedding models or vector-space mappings as part of SWDEV.

## 15. Tiny-pool policy in SWDEV

Normal TRAFFIC remains six channels because that is the measured throughput/efficiency winner.

During SWDEV:
- do **not** stop the tiny pool because memory extraction needs it;
- cap non-memory admission to zero by default;
- set memory extraction to a 1–2 concurrent-channel budget;
- reserve one optional channel for opportunistic summaries only when headroom governor allows it;
- prefer HELM's per-backend/per-class admission limits over restarting the pool to reconfigure `OLLAMA_NUM_PARALLEL`;
- investigate/cap llama.cpp prompt cache separately, with a measured before/after TESTING run.

## 16. Catch-up backlog policy

Track deferred work by class and age.

Catch-up should be triggered by both time and backlog:
- first opportunity after 60 minutes continuous SWDEV;
- subsequent opportunities every 60 minutes while session remains long-running;
- earlier catch-up allowed if backlog age exceeds its SLA and coder is between jobs;
- skip catch-up if thermal/memory state is unsafe.

Do not create a hidden enormous HELM queue. Deferred callers should own durable job queues outside HELM and retry when admitted.

## 17. Failure behavior

### Embed pool unhealthy
Refuse SWDEV entry. Memory protection is a prerequisite.

### Tiny pool unhealthy
Refuse SWDEV if memory extraction requires it and there is no safe alternate path.

### Coder warm-up fails
Unload/clean partial coder state, restore normal admission, log failure, return TRAFFIC.

### Memory floor breached
Stop opportunistic and catch-up work first, then stop admitting new coder jobs. Unload coder only at critical risk or explicit recovery boundary.

### Thermal RED
No new coder admissions. Existing inference follows current predictive thermal-control policy; do not kill work solely because the state changed unless hardware safety requires it.

### HELM restart during SWDEV
Persist session metadata. On restart, do **not** blindly assume coder ownership. Reconcile actual Ollama/process state, protected services, lease freshness, and owner heartbeat; otherwise fall back to TRAFFIC.

## 18. Telemetry and logging

Every session should record:
- session/project/owner
- start/end/reason
- PREP duration
- coder warm-load duration
- coder residency duration
- coder calls/tokens/latencies/errors
- active vs idle minutes
- minimum-lease and auto-renew events
- catch-up windows and work completed
- deferred counts by caller/class
- opportunistic summary jobs completed/skipped
- MemAvailable/MemFree/SwapFree min/p50 at key transitions
- embedder cold-load count (target: zero during SWDEV)
- model evictions (protected target: zero)
- thermal time by zone
- OOM/load-timeout events
- number of times a job was classified suspected-hung

Success metrics:
- zero protected-memory evictions;
- zero search outages caused by SWDEV;
- coder loads once per productive session in the common case;
- materially lower coder p50/p95 after first call;
- no increase in live memory-search search tail caused by bulk catch-up;
- deferred work remains bounded and drains after/catch-up.

## 19. Configuration sketch

```yaml
swdev:
  enabled: true
  coder_tier: LOCAL_CODER
  min_lease_min: 20
  long_run_threshold_min: 45
  catchup_after_min: 60
  catchup_target_min: 20
  catchup_repeat_min: 60
  heartbeat_s: 60
  suspected_hung_s: 600

  protected:
    memory_roster: true
    embed_pool: true
    hf_reranker: true
    memory_extraction: true

  tiny_pool:
    memory_concurrency: 2
    opportunistic_summary_concurrency: 1

  fit:
    min_memavailable_gib: 74
    min_memfree_gib: 8
    min_swapfree_gib: 4
    preferred_swapfree_gib: 8

  opportunistic_summary:
    enabled: true
    require_model_already_resident: true
    disable_on_pressure: true

  deferred:
    response: retry_after
    jitter: true
```

Values are tunables. The memory/swap floors must be validated in TESTING before being declared final.

## 20. Implementation sequence

### Phase 0 — prerequisites
1. Enable dedicated embed pool and verify all three embedding spaces route correctly.
2. Ship HELM-235 and remove duplicate small-model residency from main.
3. Add MemFree + SwapFree to memfit and `/mode`/pressure telemetry.
4. Make actual per-model Ollama lane count authoritative for coder/35B admission.

### Phase 1 — SWDEV core
5. Add SWDEV state machine, persistence, mutual exclusion with TESTING/OFF.
6. Add protected/deferred/opportunistic workload classifications.
7. Add coder warm-up and session-scoped keep-alive.
8. Add 20-minute minimum lease and Claude/harness heartbeat renewal.
9. Add graceful release and explicit coder unload.

### Phase 2 — long-session behavior
10. Add 45-minute productive extension semantics.
11. Add 60-minute/20-minute cooperative catch-up windows.
12. Add backlog accounting and Retry-After+jitter behavior.
13. Add opportunistic summarizer governor.
14. Add suspected-hang detection from progress signals, not elapsed project time.

### Phase 3 — tuning
15. Benchmark qwen3-embedding at an 8k context window before changing production.
16. Benchmark llama.cpp prompt-cache caps for coder and tiny pool.
17. Measure real coder runtime memory after warm-up and replace conservative fit estimates with observed high-water marks + reserve.
18. Re-measure catch-up coexistence under real memory-search live traffic.

### Phase 4 — later only
19. Add SWDEV-CLOUD stub/implementation under existing cloud privacy policy.
20. Benchmark a smaller fallback coder only if large-coder SWDEV fit still fails in realistic conditions.

## 21. Acceptance tests

1. **Protected-memory test:** enter SWDEV, load coder, run memory searches continuously; no embedder/reranker/memory-extraction eviction or outage.
2. **Long-project test:** keep a project active for 90+ minutes; coder remains resident and is not stopped at 45/60 minutes.
3. **Minimum-lease test:** coder finishes a short job at minute 5; SWDEV remains resident until minute 20 unless explicitly released.
4. **Catch-up test:** after 60 minutes, a safe boundary admits one low-priority catch-up stream without degrading live search beyond agreed p95 budget.
5. **Pressure test:** induce low headroom; opportunistic summarizer stops first, then catch-up, then new coder admissions.
6. **Swap-risk test:** low SwapFree must block coder admission even if MemAvailable looks high.
7. **TESTING conflict:** TESTING and SWDEV cannot overlap; first owner wins with clear structured refusal.
8. **Restart reconciliation:** restart HELM during SWDEV and verify safe recovery/reconciliation.
9. **Retry behavior:** deferred bulk workers honor Retry-After and do not create zombie HELM queues.
10. **Coder hang test:** simulate no-progress job; HELM flags/retries the job without immediately destroying a healthy SWDEV session.
11. **Optional summarizer test:** verify email summaries run only when measured headroom is available and stop instantly on pressure.
12. **Exit test:** `coder off` drains, unloads coder, reopens 35B/background lanes, and returns normal tiny-pool admission.

## 22. Final architecture decision

The correct design is **not** “stop everything, load the coder, restart later.” It is a protected-service scheduler:

- **memory/search remains continuously available;**
- **Claude retains final development authority;**
- **the large coder is treated as a leased high-memory execution resource;**
- **bulk/background work yields first;**
- **small summarization survives only opportunistically beyond the memory-extraction requirement;**
- **productive long jobs are allowed to run;**
- **catch-up happens cooperatively at safe boundaries;**
- **resource decisions are driven by actual memory/swap/thermal telemetry, not elapsed time or a single MemAvailable number.**

That gives HELM a sustainable software-development cycle rather than a one-off coder-loading trick.
