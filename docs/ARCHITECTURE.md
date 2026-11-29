# HELM architecture

HELM is a single-process Python HTTP proxy that sits between your applications and your LLM backends. Applications send it a request that says *what kind of work this is* and *who is asking*; HELM decides which model serves it, when it may run, and whether it may leave the machine.

This page explains how a request moves through HELM and where each decision is made. Every statement names the function that does it. Line numbers are for `helm-proxy-v2.py` at release 3.1 (commit `44cfa2d`), were not re-checked at 4.0 (the file has grown since: 3.2 to 3.8 changes are in the CHANGELOG), and will drift; the function names will not.

Related pages: [INSTALL](INSTALL.md), [CONFIGURATION](CONFIGURATION.md), [API](API.md), [Operations](HELM_OPERATIONS.md), [Developer guide](HELM_DEVELOPER_GUIDE.md).

## 1. The idea in one paragraph

Local inference servers such as Ollama have no notion of priority, no notion of "this box is too hot", and no notion of "this load will not fit in RAM". Under contention they queue first-come-first-served inside the server, where nothing can reorder the queue. HELM moves that queue into the proxy, where it can be **priority-ordered**, and adds three kinds of admission control in front of the backend: a heat/pressure gate, a per-model slot limit, and a memory-fit check for cold model loads. It also owns the *routing* decision, so applications name a kind of work (`triage`, `coding`, `synthesis`) or a size (`helm/small`, `helm/large`) and never hard-code a model.

## 2. Request path

```mermaid
flowchart TD
    C[Client application] -->|HTTP JSON| H[Handler: do_POST<br/>helm-proxy-v2.py:15751]
    H --> ID[Identity and priority<br/>X-HELM-Agent, X-HELM-Priority headers,<br/>agent_id, priority resolution]
    ID --> V[Validation and semantic model name<br/>helm/small, helm/large, ...]
    V --> CL[Classification<br/>task_type to classification<br/>classify:9111]
    CL --> CH[Tier chain<br/>pick_tier_chain:9822<br/>overrides, lock, lanes, cloud order]
    CH --> D[_dispatch_with_fallback:16472<br/>walk the chain, first 2xx wins]
    D --> ISO{Isolation gate<br/>TRAFFIC / TESTING / OFF}
    ISO -->|refused| R503[503 helm_isolation_active]
    ISO --> TG[ThermalGate<br/>box-wide slots by heat zone]
    TG --> WR[WaitingRoom<br/>per model and backend, priority-ordered]
    WR --> MF[Memory-fit gate<br/>cold loads only]
    MF --> CG[Contiguous-memory gate<br/>cold loads only]
    CG --> B{Provider}
    B -->|ollama| O[(Ollama instance or pool)]
    B -->|openrouter, minimax, claude_code| CGATE[Cloud gate<br/>_cloud_gate:1963]
    CGATE -->|granted| CLOUD[(Cloud provider)]
    CGATE -->|refused: 503, chain walks on| D
    O --> RESP[Translate reply to the caller's shape<br/>log route event, add X-HELM headers]
    CLOUD --> RESP
    RESP --> C
```

The diagram is the order in which things happen for a chat request. Embeddings take a shorter path (section 5).

### 2.1 Stages in order

| # | Stage | What it decides | Code |
|---|---|---|---|
| 1 | Listener and auth gate | HELM always binds `127.0.0.1`. An optional second listener on a configured bridge address requires a bearer token, a source CIDR and a rate limit. Loopback needs no token. | `main`, `_phase2_gate`, `_bridge_cfg`, `_assert_safe_bind` |
| 2 | Body parse | Invalid JSON is read as an empty body `{}`, not rejected. Grant keys in a request body (`_cloud_escape_approved` and similar reserved keys) are stripped. | `Handler._read_json`, `_strip_reserved_grant_keys:1907` call in `do_POST` |
| 3 | Identity | `agent_id` (or `user`) names the caller. If the body has none, header `X-HELM-Agent` is used. Priority comes from the body, else `X-HELM-Priority`, else the caller's registered priority, else `6`. | `_apply_identity_headers:9305`, `_resolve_priority:1504`, `identify:8727` |
| 4 | Validation | `/route` bodies are checked against size and type caps. Default is log-only; `route_validation.hard_reject: true` turns violations into HTTP 400. | `_route_validate`, `_validate_route_body:9692` |
| 5 | Semantic name | `model: helm/<name>` is replaced by the classification configured under `semantic_models:`. The semantic name wins over any `task_type` in the same request. Literal model names are **ignored on chat paths** (the classification decides), except where an `agent_overrides` entry pins a tier. | `_apply_semantic_model_chat:9156` |
| 6 | Classification | `task_type` is looked up in `classifications:`; anything unknown (or missing) becomes `drafting`. | `classify:9111` |
| 7 | Tier chain | Builds the ordered list of tiers to try: forced-model override, `prefer: claude_code`, the classification's `local_tier` and `cloud_tier` (per-agent overrides merged field by field), the abliterated lock, then reorder by the app's cloud preference. | `pick_tier_chain:9822`, `order_tiers_by_access:997` |
| 8 | Chain shaping | Price cap (`max_price_per_mtok`), the optional cloud lane, request `lane` (`cost_sensitive`, `priority`, `private_local`). | `filter_tiers_by_price`, `_prepend_cloud_lane:9554`, `_apply_lane:1406` |
| 9 | Fallback walk | Tries each tier. The first 2xx wins. A non-2xx moves to the next tier, except for terminal refusals (isolation, deadline, client gone). | `_dispatch_with_fallback:16472` |
| 10 | Provider switches | `spark_only` (local-only) and the outbound kill switch refuse every non-Ollama tier before any network call. | `dispatch:10165` |
| 11 | Admission gates | Isolation, deadline, ThermalGate, WaitingRoom, memory fit, contiguous memory (section 3). | `ThermalGate:3902`, `WaitingRoom:2130`, `_memfit_admit:11992`, `_contig_gate_admit:13591` |
| 12 | Backend call | `_call_ollama`, `_call_openrouter`, `_call_minimax`, claude_code job enqueue, HF worker. | `_call_ollama:13998` and neighbours |
| 13 | Reply | The backend reply is translated to the shape the caller used; `X-HELM-*` headers are added; one JSON line is logged. | `_translate_response:16767`, `_reply_with_meta` |

## 3. Admission control

Admission is what makes HELM more than a router. A request that has a tier still has to be *let in*.

### 3.1 Priority and the WaitingRoom

Priorities are integers `1` (most urgent) to `7` (least). The number orders the queue. It also feeds the cloud gate (section 4). HELM does not give the numbers a meaning; your convention does. The reference deployment used: P1 and P2 operator overrides, P3 memory and revenue-critical, P4 infrastructure, P5 business and ingestion, P6 batch (the default for unregistered callers), P7 archive and idle-only.

`WaitingRoom` (`helm-proxy-v2.py:2130`) is the per-model admission queue. Each model (or `model@backend` for a pool tier) has a slot cap. Under the cap a request passes through with no delay. Over it, requests wait in `(priority, arrival)` order and each completed generation wakes the best waiter. It is non-preemptive: a running generation is never interrupted. A request whose client hangs up while queued is dropped (`499 CLIENT_GONE`) so HELM never runs orphaned work.

Optional **lane aging** lets a waiting request of a *memory-roster* caller gain one priority level per `HELM_LANE_AGING_STEP_S` (default 45 s, floor P2). Nobody else ages.

### 3.2 ThermalGate: box-wide slots by heat zone

The gate (`ThermalGate`, `:3902`; `_thermal_update:4558`; sampler thread `_thermal_sampler_loop:4478`) reads `/sys/class/thermal/thermal_zone*/temp`, takes the hottest, and maps it to a zone. A box-wide limit on in-flight Ollama jobs applies per zone. Shipped defaults:

| Zone | Enter at (C) | Leave below (C) | Box-wide in-flight limit |
|---|---|---|---|
| GREEN | below 87 | n/a | 4 |
| YELLOW | 87 | 85 | 3 |
| ORANGE | 90 | 88 | 1 |
| RED | 92.5 | 90 | 0 (running jobs finish, memory-roster callers use a reserve of 1) |
| UNKNOWN (no readable zone) | n/a | n/a | 1 |

Source of the numbers: `_PRESSURE_DEFAULTS` (`:2533`), `HELM_THERMAL_LIMIT_<ZONE>`. These were tuned on one machine (a 128 GB unified-memory NVIDIA GB10 box that had thermal power-offs). **On other hardware, set your own thresholds, or turn the signal off** with `HELM_PRESSURE_THERMAL_ENABLED=false`. With the signal off the gate reports GREEN and enforces no box-wide limit (`_thermal_update` early return, `:4590`); the per-model WaitingRoom cap still applies. The shipped limits are in [CONFIGURATION](CONFIGURATION.md).

Pool backends (a tier with `base_url` and `backend: <label>`) get their own slot scope (`_BACKEND_LIMIT_DEFAULTS:4204`) so a slow model on the main instance cannot starve a fast pool.

### 3.3 Memory-fit gate (cold loads only)

A request for a model that is not resident triggers a cold load. `_memfit_admit` (`:11992`) decides whether the load fits: file size plus overhead plus an estimated KV cache, against `MemAvailable`, swap, and `/proc/pressure/memory`. It can evict idle, unprotected models first. When the load does not fit it answers **503 `HELM_MEMFIT_DEFER`** with `Retry-After`, or *holds* the request in its lounge (section 3.5) if holds are enabled. Warm models (already in `/api/ps`) are admitted at once.

I observed this gate fire live while writing these docs: on a machine with no free swap, a first request returned `HELM_MEMFIT_DEFER` with `reason: swap_low`, `need_gb: 16.5`, and `Retry-After: 60`.

### 3.4 Contiguous-memory gate (cold loads, GB10-specific)

On unified-memory GB10 hardware a cold load needs physically contiguous RAM. `_contig_gate_admit` (`:13591`) serialises cold loads box-wide, reads `/proc/buddyinfo`, and can ask the kernel to compact memory or flush the page cache through two root-owned helper scripts invoked via `sudo -n`. **On ordinary hardware you do not need this gate.** Turn it off with `HELM_CONTIG_ENABLED=false` (`_CONTIG_DEFAULTS:13221`).

### 3.5 Lounges, deadlines and checked bags (Release 2)

A *lounge* is the set of waiting requests of one priority, box-wide. Requests carry a *deadline* (header `X-HELM-Deadline-S`, body `deadline_s`, or a 900 s default; memory callers have none). A request that memfit or the contiguous gate defers is **held** in its lounge instead of getting an immediate 503, and an ordered hold pass wakes held requests in `(priority, arrival)` order. A *checked bag* (`POST /v1/bags`) is a request you hand to HELM and collect later by ticket; it survives a HELM restart. Bags and the database half of lounges need Postgres and ship **off**. Details: [CONFIGURATION](CONFIGURATION.md#lounges-deadlines-and-bags) and [API](API.md#5-checked-bags).

### 3.6 Isolation modes

Isolation is a declared operator state, separate from measured pressure. `TRAFFIC` is normal. `TESTING` reserves the GPU for a benchmark: only the memory-roster callers are admitted, everyone else gets 503. `OFF` forwards nothing to Ollama for anyone, and only exists as a short, TTL-bounded API call. The mode is resolved by `_isolation_mode:5254` on every request; an expired override reverts by itself. See [HELM-ISOLATION.md](HELM-ISOLATION.md).

## 4. Cloud policy

HELM treats cloud access as an exception that several independent conditions must all permit. The function that decides is `_cloud_gate` (`:1963`), run by `dispatch()` for every non-Ollama tier. A cloud tier that is refused returns a non-terminal 503 and the fallback walk continues to the next tier, usually local.

All of these must hold for a cloud tier to be used:

1. `spark_only` is off (a routes-file flag or env `USE_SPARK_LLMS_ONLY`) and the outbound kill switch is not closed.
2. The caller is not on a hard-block list (`abliterated_only.agent_substrings`, the memory roster, the sovereignty tokens, `never_cloud` in the priorities file) and did not send `never_cloud: true`.
3. The caller's **registered** priority is P1 or P2. A priority sent in the request body orders the local queue but never counts toward cloud.
4. A grant exists: the caller's app has a cloud entry in `llm_access` (the apps file) **and** `CLOUD_MASTER` is on. (The code also contains an operator-approval "escape" for `:free` tiers, triggered when a request times out in the WaitingRoom. In 3.1 that trigger is switched off, because waiting no longer times out, so the escape never fires.)
5. Embedding models never go to cloud.

A separate, explicitly named lane (`model: helm/cloud`, or `live_route: "auto"` with a live-information detector) reaches one configured cloud provider (`cloud_providers:`), subject to per-caller policy and with a provenance disclaimer appended. With no provider key set, it answers 403 `cloud_refused`.

A fresh install is local-only by default: with no apps file, every caller resolves to `["FORGE"]` (the local path), and `CLOUD_MASTER` defaults to off.

## 5. Embeddings

`/v1/embeddings` and `/api/embed` do not use the classification machinery. The model name is a concrete Ollama embedding model, or `helm/embed`, which resolves to the `embed_model:` named in `semantic_models`. Embeds go through the ThermalGate and WaitingRoom with their own scope, can use a dedicated embedding pool (`HELM_EMBED_BASE_URL`) and can spread one model over several pool processes (`channels:`). Chat names on the embeddings endpoints, and `helm/embed` on chat endpoints, are refused with HTTP 400 so a chat model can never mint vectors. See `Handler._handle_embeddings` (`:15994`) and `_resolve_semantic_model_embed`.

Since 4.0 (HELM-329) the embeddings handler reads `OLLAMA_HOST` and `OLLAMA_PORT` from `helm.conf` like every other path; `HELM_EMBED_BASE_URL` overrides it. Before 4.0 it read the process environment.

## 6. Configuration and state

| Thing | Where | Hot reload |
|---|---|---|
| Daemon settings | `helm.conf` (`KEY=VALUE`, bare values, no inline comments) | `GET /reload` or `SIGHUP` |
| Routing | `helm-routes.yaml` | yes |
| Per-caller priority, never-cloud, memory roster | `helm-priorities.yaml` | yes |
| Per-app cloud preference | `helm-apps.yaml` | yes |
| Price map | `helm-model-prices.yaml` | yes |
| Forced-model state | `helm-state.json` (written by the proxy) | read per request |
| Agent flags | `agent-flags.yaml` | yes |
| Secrets | process environment (systemd `EnvironmentFile`) | restart |
| Isolation override state | `helm-isolation.json` (written by the proxy) | restored on start |

Resolution order for each config file (`lib/config_paths.py`): the file's own env var, then `$HELM_CONFIG_DIR/<name>`. Precedence for tunable keys is process env, then `helm.conf`, then the code default.

## 7. Logging and observability

Every decision is one JSON line appended to `HELM_LOG` (`route`, `legacy_route`, `legacy_generate`, `embed`, `embed_fail`, plus gate and lifecycle events) and also written to stdout. Live views come from `/v1/pressure`, `/waiting-room`, `/v1/lounges`, `/requests-by-priority`, `/callers`, `/metrics` (JSON, or Prometheus text with `?format=prometheus`), and `/rationale`. An optional telemetry loader (`telemetry/ingest.py`) tails the JSONL log into Postgres.

## 8. Background threads

| Thread | Purpose | Switch |
|---|---|---|
| `helm-thermal-sampler` | reads temperature, CPU and RAM, updates the zone | `HELM_PRESSURE_THERMAL_ENABLED` |
| `helm73-ollama-monitor` | detects an Ollama hang and (optionally) restarts it | `HELM73_ENABLED`, `HELM73_RESTART_ENABLED` |
| memory relief | unloads idle models when swap or PSI cross a danger line | `HELM_MEMRELIEF_ENABLED` |
| `helm-residency` | reports (dry run) or unloads models idle past their budget | `HELM_RESIDENCY_ENABLED`, `HELM_RESIDENCY_ENFORCE` |
| `helm-lounge-hold` | ordered hold pass for held requests | `HELM_LOUNGE_ENABLED` |
| bridge bring-up | binds the optional bridge listener with retry | `HELM_BRIDGE_BIND` |
| lounge writer, bag dispatcher | Postgres half of lounges and bags | `HELM_LOUNGE_DB_ENABLED`, `HELM_BAGS_ENABLED` |

## 9. Non-goals

HELM does not authenticate end users, does not terminate TLS, and does not speak to more than one Ollama "main" instance per tier (pools are separate processes you start yourself). It is a single process, not a cluster. It binds loopback by design; put your own network controls in front if you expose it.
