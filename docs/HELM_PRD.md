# HELM Product Requirements Document (PRD)

Version of HELM described: 4.0 (`VERSION`). The text was written at 3.1 (commit `44cfa2d`); 4.0 is 3.8 plus packaging and public-release work (see [CHANGELOG](../CHANGELOG.md)). Statements about behaviour were not all re-checked at 4.0; where a section cites 3.1, read it as "as of 3.1, not re-verified at 4.0" unless the CHANGELOG says it changed. Companion documents: [Developer Guide (DG)](HELM_DEVELOPER_GUIDE.md), [Operations Runbook (OPS)](HELM_OPERATIONS.md).

How to read the citations. This PRD follows the structure used for the other product documents of the project: identity, users, functionality, scope, dependencies. Those documents cite workbook rows; HELM has no workbook, so every statement here cites the **source file or function** that establishes it (paths relative to the repository root). Where nothing in the repository establishes a fact, the text says **Not established** instead of guessing.

## 1. Product identity

| Item | Value | Source |
|---|---|---|
| Name | HELM | `README.md`, `module.yaml` |
| Version | 4.0 | `VERSION`, `module.yaml` |
| Entry point | `helm-proxy-v2.py` | `module.yaml` (`entrypoints`) |
| Type | single-process HTTP service, Python standard library plus optional PyYAML | `helm-proxy-v2.py` module docstring ("Stdlib only (http.server + urllib + json)") |
| Default address | `127.0.0.1:18790` | `helm-proxy-v2.py:main`, `config/helm.conf.example` |
| First commit | 2026-10-12 in this repository's history; the proxy is older (its docstring describes "v2" replacing a v1 proxy) | `git log`, `helm-proxy-v2.py` docstring |
| Licence | Apache-2.0 | `LICENSE`, `NOTICE` (added in 4.0; 3.1 had no licence file) |
| Lifecycle | Active; in production use by its authors since before 3.0 | `CHANGELOG.md` |

**One-line purpose.** HELM is the single place where applications ask for language-model work, and where it is decided which model does it, when it may run, and whether it may leave the machine.

**Problem.** A machine that runs local models for several applications at once has three recurring failures.

1. *Contention without order.* Ollama queues first-come-first-served inside the server. A batch job that sends 200 requests delays an interactive user, and nothing can reorder the queue (`WaitingRoom` docstring, `helm-proxy-v2.py:2130`).
2. *Hardware overload.* Running models until the machine overheats or runs out of memory loses work or loses the machine. The code comments record power-offs at sustained high temperature and out-of-memory incidents as the reasons the thermal and memory gates exist (`helm.conf.example` thermal section, `_memfit_*` comments).
3. *Hard-coded model names and accidental cloud calls.* When every application names its own model and provider, changing a model is a code change in every application, and a cloud call can happen without anyone deciding it should (`helm-routes.yaml` header: "VPs do not name providers. They classify tasks; HELM decides.").

HELM puts one proxy in front of the backends so that all three are handled in one place, in configuration, with a log line for every decision.

## 2. Users and personas

| Persona | Needs from HELM | Interacts through |
|---|---|---|
| **Application developer** | call a model without choosing or hard-coding one; know what to do when it says "not now" | `POST /v1/chat/completions`, `/api/chat`, `/route`, `/v1/embeddings`; the `X-HELM-*` request and response headers ([API](API.md)) |
| **Operator** (runs the machine) | keep the machine healthy under mixed load; change models without a deploy; see what is happening; stop a runaway | `helm-routes.yaml`, `helm.conf`, `GET /reload`, `/v1/pressure`, `/waiting-room`, the JSONL log ([Operations](HELM_OPERATIONS.md)) |
| **Benchmark runner** | reserve the GPU for a measurement and prove it was reserved | `POST /isolation/activate`, `/isolation` ([Isolation](HELM-ISOLATION.md)) |
| **Memory or retrieval service owner** | embeddings and retrieval must never be starved or sent to a cloud | the memory roster in `helm-priorities.yaml`, the embeddings endpoints, `never_cloud` (`_thermal_memory_roster`, `_MINIMAX_MEMORY_FLOOR`) |
| **Policy owner** | decide which callers may ever reach a cloud provider, and prove it | `helm-priorities.yaml`, `helm-apps.yaml`, `spark_only`, `cloud_gate_refused` log events |

User success criteria (derived from what the code measures and logs; no separate target is written down, see 4.3):

- A caller gets either a model answer or a refusal that says why and when to retry (`Retry-After`, `X-HELM-Retry-After-Ms`, error bodies with `reason`).
- A high-priority request is never made to wait behind lower-priority work that arrived earlier (`WaitingRoom` ordering `(priority, arrival)`).
- No request reaches a cloud provider unless every condition of the cloud gate holds, and every refusal is logged with its reason (`_cloud_gate`).

## 3. Core functionality

### 3.1 Features

| # | Capability | What it does | Source |
|---|---|---|---|
| F1 | Task-based routing | Maps a task type (or a size name) to a tier (a model at a context size) through configuration; supports per-caller overrides, fallback chains and hot reload | `classify`, `pick_tier_chain`, `reload_config` |
| F2 | Semantic model names | `helm/small`, `helm/large`, `helm/coder`, `helm/embed` and any you define; embeddings names are kept in a separate space from chat names | `_apply_semantic_model_chat`, `_resolve_semantic_model_embed` |
| F3 | Priority admission | Priorities 1 to 7 order a per-model waiting room; waiting has no timeout; abandoned requests are dropped | `WaitingRoom`, `_client_gone` |
| F4 | Heat and pressure control | Reads temperature, maps it to zones, limits box-wide in-flight jobs per zone; reports a pressure state with advice (`Retry-After`) | `ThermalGate`, `_thermal_update`, `_pressure_state` |
| F5 | Memory protection | Checks that a cold model load fits before it happens; can evict idle models; relieves pressure automatically; reconciles residency | `_memfit_admit`, memory relief, residency reconciler, contiguous-memory gate |
| F6 | Cloud policy | Keeps cloud off by default; permits it only through a stack of independent gates; free-model rotation; an optional named cloud lane with provenance | `_cloud_gate`, `_cloud_eligibility`, `order_tiers_by_access`, `_prepend_cloud_lane` |
| F7 | Isolation modes | Reserve the GPU for a benchmark (`TESTING`) or stop all forwarding (`OFF`), time-bounded, restart-safe | `_isolation_*` |
| F8 | Lounges, deadlines, holds, checked bags | Hold a request that memory says "not now" instead of failing it; deadlines; durable "hand it over and collect later" requests | `_lounge_*`, `_bags_*` |
| F9 | Parallel channels and pools | Run one model on N parallel channels, or send a tier to its own Ollama process | `channels:`, `base_url`/`backend` on tiers |
| F10 | Protocol compatibility | Accepts OpenAI and Ollama request shapes and answers in the shape the caller used | `_handle_legacy`, `_handle_legacy_generate`, `_translate_response` |
| F11 | Observability | One JSON log line per decision; live views by priority; Prometheus text | `log_line`, `/v1/pressure`, `/metrics`, `/requests-by-priority` |
| F12 | Forced model | Force flagged callers through one model for reproducible runs | `lib/forced_model.py` |

### 3.2 Entry points

HTTP only, on loopback (optionally a second authenticated listener). The full list is in [API](API.md): `/route`, `/api/chat`, `/v1/chat/completions`, `/api/generate`, `/v1/embeddings`, `/api/embed`, status endpoints, control endpoints, `/v1/bags`. There is no CLI and no library interface; clients speak HTTP.

### 3.3 Key workflows

| Workflow | Trigger | Success |
|---|---|---|
| **Route a chat request** | a client posts to a chat endpoint | a reply in the caller's shape, with `X-HELM-*` headers, and one `route` log line |
| **Wait in line under load** | more concurrent requests than slots | the highest-priority waiter runs next; a disconnect or deadline removes a waiter |
| **Defer a cold load that will not fit** | a request needs a model that is not loaded and memory is short | `503 HELM_MEMFIT_DEFER` with `Retry-After`, or a hold, never an out-of-memory crash |
| **Change a model with no deploy** | operator edits `helm-routes.yaml` and calls `/reload` | `/rationale` shows the new chain; new requests use it |
| **Reserve the machine for a benchmark** | `POST /isolation/activate` with a TTL | non-exempt callers get `503 helm_isolation_active` until the window ends or is deactivated |
| **Refuse a cloud call** | a request reaches a cloud tier without every grant | `cloud_gate_refused` is logged with a reason and the chain continues to a local tier |
| **Hand over a long job** | `POST /v1/bags` (needs Postgres) | a ticket; the answer is collected later and survives a HELM restart |

## 4. Scope and boundaries

### 4.1 In scope

- Routing, ordering and admitting model calls to Ollama-compatible backends on the same machine, plus optional cloud providers behind policy.
- Embeddings calls (OpenAI and Ollama shapes).
- Protecting the host from overload through temperature, memory and concurrency limits.
- Recording every decision.

### 4.2 Out of scope (by design, from the code and docs)

| Not provided | Evidence |
|---|---|
| Streaming responses | `helm-proxy-v2.py:14075` forces `stream: false` |
| End-user authentication, TLS, multi-tenant accounts | bound to loopback; "Network membership (for example a private Tailscale network) is the authorization boundary; do not add auth layers here" (`README.md`). The optional bridge listener has a bearer token, a CIDR allow-list and a rate limit only. |
| Running or installing models | HELM calls Ollama; you `ollama pull` |
| A cluster or multiple HELM instances | one process, in-memory state, counters reset on restart (`/metrics`) |
| Non-Linux hosts | reads `/proc` and `/sys` |
| Fine-tuning, model evaluation | benchmark runs only use the isolation mode; the harness is a separate tool |
| Paid cloud spend | paid models are default-deny and need an approval flow the shipped code does not include (`helm-routes.yaml` comments) |
| Cloud-first routing | a fresh install is local-only (`CLOUD_MASTER` off, `llm_access` defaults to `FORGE`) |

### 4.3 Scale and performance constraints

| Constraint | Value | Source |
|---|---|---|
| Concurrency model | one thread per connection (`ThreadingHTTPServer`); in-flight work limited by slot caps | `main`, `WaitingRoom` |
| Default slots per model | 6 in code; set to your Ollama parallelism | `WAITING_ROOM_CAP` |
| Box-wide limit by heat zone | 4 / 3 / 1 / 0 / 1 (GREEN / YELLOW / ORANGE / RED / UNKNOWN) | `_PRESSURE_DEFAULTS` |
| Request body size | `route_validation.max_content_bytes` 4,000,000; `max_messages` 512 (soft by default) | routes example |
| Default queue deadline | 900 s (none for memory callers) | `_LOUNGE_DEFAULTS` |
| Throughput, latency overhead of HELM itself | **Not established.** No HELM benchmark of its own overhead is published in the repository. Embed requests were once observed taking about 300 ms more at the client than HELM's own logged latency because of a per-response `nvidia-smi` call; that was fixed by caching (`_gpu_blocked` docstring, HELM-209). |
| Hardware assumptions | tuned on one 128 GB unified-memory GB10 machine; thermal and contiguous-memory numbers are specific to it | `config/helm.conf.example` comments |

## 5. Cross-product dependencies and integrations

HELM is deliberately a leaf: it needs few things and many things need it.

| Depends on | For | Failure impact | Source |
|---|---|---|---|
| Ollama (HTTP) | every local model call | chat returns `502 ollama_unreachable`; `/healthz` stays `ok` | `_call_ollama` |
| PyYAML | reading YAML config | without it HELM needs `.json` twins of the YAML files, or fails to load config | `_load_yaml_or_json` |
| Linux `/proc`, `/sys/class/thermal` | memory and temperature gates | no thermal zone: state `UNKNOWN` and a box-wide limit of 1 unless the signal is switched off | `_read_thermal_zones` |
| `nvidia-smi` | GPU process and utilisation reads; optional | missing binary is tolerated | `_gpu_blocked_read` |
| PostgreSQL 16 plus `psycopg2` | lounge database and bags; optional | with it down, rows spool to disk; bags answer `503` | `_lounge_db_*`, `sql/003_lounge.sql` |
| OpenRouter or another OpenAI-compatible cloud | optional cloud tiers | refused tiers fall through to local | `_call_openrouter`, `_call_minimax` |
| `sudo` helper scripts | contiguous-memory compaction (GB10 only) | the gate admits as before and logs the error | `HELM_CONTIG_*_CMD` |
| A chat bot (Telegram) | optional notifications; its original use, approving one free-cloud spill, is inactive in 3.1 | none: HELM works without it | `_tg_send_presi`, `_ask_presi_cloud_approval` |
| External HF worker | optional `/rerank`, `/classify` | those two endpoints error | `_hf_*` |

What depends on HELM (in the reference deployment): every application that calls a local model, including its memory system, whose requests HELM never defers, throttles or sends to a cloud (the "memory roster" and the embedding rule). For you, "what depends on HELM" is every client you point at it. If HELM is down, those clients fail; run it under a supervisor (`Restart=always` in the shipped unit) and see [Operations](HELM_OPERATIONS.md).

### 5.1 Open questions

| Question | Status |
|---|---|
| Licence and public repository identity | decided by the owner; not in the repository |
| Minimum supported Ollama version | Not established. The channel design notes cite behaviour of Ollama 0.32.15 (`helm-proxy-v2.py`, channels comment block). |
| Minimum Python version | 3.12 is what runs in production; 3.10 syntax is the floor by inspection, untested |
| Documented behaviour of HELM under non-GB10 hardware | Not established. The test suite uses fakes; the live behaviour is known only on the reference machine, plus a stub-backend run done for these docs |
