# HELM HTTP API

Every endpoint HELM serves, with request and response examples.

Related pages: [INSTALL](INSTALL.md), [CONFIGURATION](CONFIGURATION.md), [Architecture](ARCHITECTURE.md), [Error catalog](ERROR_CATALOG.md).

**How the examples were produced.** Examples were produced at release 3.1 and not re-run at 4.0. I started release 3.1 from this repository against a stub Ollama server and the minimal routes file in [INSTALL](INSTALL.md#32-a-minimal-helm-routesyaml), called each endpoint, and pasted the responses (timestamps and ids shortened). Endpoints that need Postgres, a cloud provider or a hardware setup I could not provide are marked *not exercised*; for those the shapes come from the source and the existing docs, and the source reference is given. Examples use port `18790`, the default.

**Changes to the API since 3.1.** Endpoints and paths are unchanged in 4.0 except the items below, which come from the CHANGELOG and the source and were not exercised against a running 4.0: the search endpoint `POST /v1/search` and its 403 `HELM-SEARCH-REFUSED` bodies (3.3; the other 3.2 to 3.8 additions are in the CHANGELOG); the cloud quota refusal, a 503 with body `cloud_not_served` and `error_id` `HELM-CLOUD-QUOTA` (3.8, off by default); `/v1/pressure` gains `cloud_quota` and per-scope wait estimates (3.6, 3.8); `/isolation` gains `pinned_local_tokens_n` (4.0); the escape-approval strings are renamed (4.0): refusal reason `no_operator_approval` in `cloud_gate_refused`, grant `operator_escape_approval` in `cloud_gate_allowed`. The response examples below are 3.1 output and will not show these fields.

## 1. Conventions

| Topic | Rule |
|---|---|
| Base URL | `http://127.0.0.1:18790` (loopback). Other hosts only through the optional bridge listener, which needs `Authorization: Bearer <HELM_BRIDGE_TOKEN>`. |
| Content type | JSON in and out (`Content-Type: application/json`). An unreadable or invalid JSON body is read as `{}` and **does not** produce a 400 (`Handler._read_json`, `helm-proxy-v2.py:15330`). |
| Streaming | Not supported. `"stream": true` is accepted and ignored; the reply is one JSON body. |
| Authentication | None on loopback. `/forced-model/*` and `/isolation/*` mutations need `Authorization: Bearer $HELM_FORCED_MODEL_TOKEN` (and `/isolation/*` only from loopback). |
| Method restrictions | `GET`, `POST`; `DELETE` only on `/v1/bags/<ticket>`. Any other `DELETE` answers 501. An unknown path answers `404 {"error": "unknown path '...'"}`. |

### 1.1 Who is calling: identity and priority

Send these on every call. They are the cheapest way to get sensible scheduling and an auditable log.

| Field or header | Meaning |
|---|---|
| body `agent_id` (or `user`) | the caller's name |
| header `X-HELM-Agent` | the caller's name, **used only if the body has neither** `agent_id` nor `user`. Must match `^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,63}$`. |
| body `priority` (1 to 7) | priority for scheduling this request |
| header `X-HELM-Priority` (1 to 7) | used only when the body has no `priority` |
| body `app_id` | which app's cloud preference applies (`helm-apps.yaml`) |
| header `X-HELM-Deadline-S` or body `deadline_s` (1 to 86400) | give up waiting after this long (`504 HELM_DEADLINE`) |
| body `never_cloud: true` | forbid any cloud tier for this request |
| body `lane` | `default`, `private_local`, `cost_sensitive`, `priority` |
| header `X-HELM-Live-Route: auto` | opt in to the live-information detector (named cloud lane) |

Body values always win over headers. A fixed list of reserved internal keys is stripped from every request body and logged as `reserved_grant_key_stripped` (`_RESERVED_GRANT_KEYS`, `helm-proxy-v2.py:1899`: `_cloud_escape_approved`, `_effective_llm_access`, `_paid_approved`, `_cloud_lane`, `_cloud_provider_key`, `_id_source`, `_never_cloud_raw`, `_helm_deadline`, `_helm_passenger`, `_helm_hold_ok`). A request cannot grant itself cloud access.

An unnamed request is logged as unattributed (fallback identity), counted on `/callers` and `/v1/pressure`, and gets priority 6 unless the identity resolves from your priorities file.

### 1.2 Response headers on routed calls

| Header | Present on | Value |
|---|---|---|
| `X-HELM-Pressure-State` | most responses | `GREEN`, `YELLOW`, `ORANGE`, `RED`, `DRAINING` |
| `X-HELM-Queue-Depth`, `X-HELM-Estimated-Wait-Ms`, `X-HELM-Retry-After-Ms` | same | queue and wait advice |
| `X-HELM-Admitted` | same | `true`, or `false` on a refusal |
| `X-HELM-Ollama-5xx-Rate`, `X-HELM-Thermal-State`, `X-HELM-Thermal-Control-State`, `X-HELM-Thermal-Max-C` | same | health signals |
| `X-HELM-Isolation` | same | `TRAFFIC`, `TESTING`, `OFF` |
| `X-Helm-Tier`, `X-Helm-Model`, `X-Helm-Provider`, `X-Helm-Task-Id`, `X-Helm-Attempts` | `/route` only | what served it and how many tiers were tried |
| `Retry-After` | refusals | seconds to wait |

(Header names are case-insensitive. HELM emits `X-HELM-` and `X-Helm-` spellings as shown in the source.) A refused cloud tier that the chain walks past still counts as an attempt: a `coding` request that tries a cloud tier and then a local tier reports `X-Helm-Attempts: 2`.

## 2. Inference endpoints

Which to use:

| Your client | Endpoint |
|---|---|
| OpenAI SDK, chat | `POST /v1/chat/completions` |
| OpenAI SDK, embeddings | `POST /v1/embeddings` |
| Ollama SDK or tool, chat | `POST /api/chat` |
| Ollama SDK or tool, completion | `POST /api/generate` |
| Ollama SDK or tool, embeddings | `POST /api/embed` |
| New code that wants HELM's own features | `POST /route` |

On every chat endpoint, `model` should be a semantic name (`helm/small`, `helm/large`, `helm/coder`, `helm/summary`, `helm/extract`, `helm/cloud`, whichever you defined). A **literal model name on a chat endpoint is ignored**: the classification (from `task_type`, or `drafting`) decides the tier. The exception is a caller pinned by `agent_overrides`.

### 2.1 `POST /route`

The native interface. The body is a chat request plus routing fields.

Request:

```json
{
  "task_type": "triage",
  "agent_id": "smoke",
  "priority": 4,
  "messages": [{"role": "user", "content": "hi"}]
}
```

| Field | Required | Meaning |
|---|---|---|
| `messages` | yes | chat messages |
| `task_type` | no | classification key; unknown or missing becomes `drafting` |
| `model` | no | `helm/<name>` semantic name (overrides `task_type`); a literal name is ignored |
| `agent_id` | recommended | caller name (default `unknown`) |
| `priority`, `lane`, `app_id`, `never_cloud`, `deadline_s` | no | see 1.1 |
| `task_id` | no | your id; HELM generates `t-<ms>` if absent |
| `max_price_per_mtok` | no | drop tiers priced above this output price per million tokens |
| `max_cost_usd`, `run_id` | no | soft ceiling on paid spend for a run |
| `temperature`, `max_tokens`, `options`, `think`, `top_p`, ... | no | sampling knobs, mapped onto Ollama's native fields |

Response (`200`): the **backend's reply, unchanged**. With an Ollama tier that is Ollama's chat shape:

```json
{"model": "llama3.2:3b", "created_at": "...", "message": {"role": "assistant", "content": "Hello from the mock backend."},
 "done": true, "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 7}
```

Headers include `X-Helm-Tier: LOCAL_SMALL`, `X-Helm-Model: llama3.2:3b`, `X-Helm-Provider: ollama`, `X-Helm-Attempts: 1`.

Failures from the backend are passed through with their status, for example `502 {"error": "ollama_unreachable: ...", "provider": "ollama"}`.

### 2.2 `POST /v1/chat/completions`

OpenAI-compatible.

```bash
curl -s http://127.0.0.1:18790/v1/chat/completions \
  -H 'Content-Type: application/json' -H 'X-HELM-Agent: smoke' \
  -d '{"model":"helm/small","messages":[{"role":"user","content":"hi"}]}'
```

```json
{"id": "helm-1793518584691", "object": "chat.completion", "model": "llama3.2:3b",
 "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello from the mock backend."}, "finish_reason": "stop"}],
 "usage": {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12},
 "_helm": {"translated_from": "ollama"}}
```

`model` in the reply is the model that actually answered. Streaming is unsupported (see section 1). Whether tool calls pass through depends on the tier and was not tested here; read `_translate_response` (`helm-proxy-v2.py:16767`) before relying on them.

### 2.3 `POST /api/chat`

Ollama chat shape. Request `{"model": "helm/small", "agent_id": "smoke", "stream": false, "messages": [...]}`. The reply is Ollama's chat shape (same as `/route` above).

### 2.4 `POST /api/generate`

Ollama generate shape.

```bash
curl -s http://127.0.0.1:18790/api/generate -d '{"model":"helm/small","agent_id":"smoke","prompt":"hi","stream":false}'
```

```json
{"model": "llama3.2:3b", "created_at": "2026-11-01T07:36:33.505839+00:00", "response": "Hello from the mock backend.",
 "done": true, "done_reason": "stop", "_helm": {"tier": "LOCAL_SMALL", "provider": "ollama", "attempts": 1},
 "prompt_eval_count": 5, "eval_count": 7}
```

The `options` object is carried through to Ollama; `think` and `format` are forwarded.

### 2.5 `POST /v1/embeddings` and `POST /api/embed`

```bash
curl -s http://127.0.0.1:18790/v1/embeddings -H 'Content-Type: application/json' \
  -d '{"model":"helm/embed","agent_id":"smoke","input":["a","b"]}'
```

```json
{"object": "list",
 "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]},
          {"object": "embedding", "index": 1, "embedding": [0.1, 0.2, 0.3, 0.4]}],
 "model": "nomic-embed-text",
 "usage": {"prompt_tokens": 2, "total_tokens": 2},
 "_helm": {"backend": "ollama", "latency_ms": 15}}
```

(the vectors above come from the stub backend and are not real.) `/api/embed` returns Ollama's shape plus a trailer: `{"model": "...", "embeddings": [[...]], "_helm": {"latency_ms": 1}}`.

Rules:

- `input` is a string or a list of strings; `prompt` is accepted in place of `input`. Neither gives `400 {"error": "missing 'input' (or 'prompt') field"}`; another type gives `400 'input' must be str or list[str]`.
- `model` defaults to `nomic-embed-text` when absent. Set it explicitly.
- `helm/embed` (or any `helm/*` embedding name) resolves to the configured model. A chat name here gives `400 semantic_model_not_embedding`.
- `usage` token counts are estimated by word count (the code comment says Ollama does not report them accurately).
- The embeddings path reads `OLLAMA_HOST`/`OLLAMA_PORT` from `helm.conf` since 4.0 (the process environment before 4.0); see [CONFIGURATION](CONFIGURATION.md#core-keys).

### 2.6 `POST /v1/rerank` (alias `/rerank`) and `POST /v1/classify` (alias `/classify`)

*Not exercised.* These serve models hosted by an **optional external HF worker** (`HELM_HF_WORKER_URL`, default `http://127.0.0.1:18815`; the worker is not part of this repository). With no worker they answer an error and nothing else is affected. Shapes from the source (`helm-proxy-v2.py:14968` and `:15005`):

- Rerank: request `{"model", "query", "documents": [str], "top_n"?, "instruction"?, "return_documents"?}`; response `{"object": "list", "model", "results": [{"index", "score", "document"?}], "scored", "_helm"}`.
- Classify: request `{"model", "pairs": [[a, b?], ...]}` or `{"model", "texts": [...]}`; response `{"model", "results": [{"index", "logit", "prob"} ...], "num_labels", "_helm"}`.
- Limit `HELM_HF_MAX_INPUTS` (256) items; more answers `400`.

## 3. Status and observability (GET)

All read-only, no auth on loopback.

| Path | Purpose |
|---|---|
| `/healthz` | liveness and mode |
| `/v1/pressure` (alias `/pressure`) | pressure state, gate and memory status. Cheap. Does not call a model. |
| `/rationale` | which chain a classification resolves to (with `?classification=`), or recent decisions and memory status (without) |
| `/models` | tiers, installed Ollama models, channel status |
| `/waiting-room` | WaitingRoom counters and lounge view |
| `/v1/lounges` | lounge view per priority, plus database status |
| `/requests-by-priority` (alias `/live`) | live activity grouped P1 to P7 |
| `/processed-count-by-priority` | processed counts per priority over a window |
| `/recent-activity` | paged recent route events |
| `/callers` | who has been calling, with priority and exemption |
| `/thermal-history` | rolling control history |
| `/metrics` | counters, JSON or Prometheus text |
| `/isolation` | isolation state |
| `/forced-model/status` | forced-model state |
| `/reload` | re-read config (this one changes state, via GET) |
| `/helm` | text status report from the optional `helm_monitor` package |

### 3.1 `GET /healthz`

```json
{"ok": true, "ts": "2026-11-01T07:33:34+00:00", "spark_only_mode": false,
 "forwarding": "on", "isolation_mode": "TRAFFIC",
 "ollama_monitor": {"last_triggers": [], "checks_total": 0, "incidents_total": 0, "restarts_total": 0,
                    "last_restart_rc": null, "last_recovered": null, "last_check_age_s": null},
 "hf_worker": {"enabled": true, "url": "http://127.0.0.1:18815", "reachable": false, "...": "..."}}
```

`forwarding` is `"off"` only while isolation mode is `OFF`. **The path is `/healthz`; `/health` answers 404.** `ok` means the process is up, not that Ollama is healthy; check `/v1/pressure` and `/models` for that.

### 3.2 `GET /v1/pressure`

A large object. Key fields (all present on the verified run):

| Field | Meaning |
|---|---|
| `state` | the overall state: `GREEN`, `YELLOW`, `ORANGE`, `RED`, `DRAINING` |
| `queue_depth`, `running`, `max_concurrency`, `estimated_wait_ms`, `retry_after_ms`, `retry_after_source` | queue |
| `timeout_rate_5m`, `ollama_5xx_rate_5m`, `ollama_state`, `waitingroom_state` | components of the state |
| `thermal_state`, `thermal_max_c`, `thermal_zones`, `thermal_global_limit`, `thermal_inflight`, `thermal_enabled` | temperature gate |
| `isolation_mode`, `isolation_run_id`, `isolation_expires_in_s`, `exempt_roster_size`, `memory_roster_degraded` | isolation and roster |
| `memfit`, `memrelief`, `residency`, `contig`, `channels`, `lounges`, `lounge_db`, `identity`, `memstat` | sub-objects for each subsystem |
| `gpu_pct`, `gpu_blocked`, `cpu_pct`, `ram_pct` | host readings |
| `message` | a human sentence |

With `HELM_PRESSURE_ENABLED=false` it returns `{"enabled": false}`. With `HELM_PRESSURE_THERMAL_ENABLED=false`, `thermal_enabled` is false and `thermal_state` reads `UNKNOWN` while `state` stays `GREEN`.

### 3.3 `GET /rationale`

```bash
curl -s 'http://127.0.0.1:18790/rationale?classification=triage&agent=smoke'
```

```json
{"classification": "triage", "agent": "smoke", "lane": "default", "priority": null,
 "priority_enforced": "priority:order_only", "gpu_blocked": false, "gpu_reason": "",
 "lane_enforced": null, "primary": "LOCAL_SMALL",
 "resolved_chain": [{"tier": "LOCAL_SMALL", "provider": "ollama", "model": "llama3.2:3b"}],
 "explain": "ordered fallback chain; first entry tried first, rest on non-2xx"}
```

Query parameters: `classification`, `agent`, `lane`, `priority`, `gpu_blocked` (`1`/`true`/`yes` to simulate). An unknown classification returns `"primary": null` and an empty chain. Without `classification` it returns `{"recent_decisions": [...], "memfit": ..., "memrelief": ..., "residency": ...}`.

This is the fastest way to check a routing change after editing `helm-routes.yaml` and calling `/reload`.

### 3.4 `GET /models`

```json
{"tiers": [{"key": "LOCAL_SMALL", "provider": "ollama", "model": "llama3.2:3b"}, "..."],
 "ollama_installed": ["llama3.2:3b", "..."],
 "openrouter_keyed": false,
 "models": [{"name": "...", "backend": "ollama", "capability": "GENERATE", "status": "installed", "mode": "prod",
             "channels": 1, "channel_kind": null, "channel_inflight": 0, "channel_urls": null}],
 "hf_worker": {"...": "..."}}
```

`ollama_installed` is empty if Ollama is unreachable (best effort, 3 s timeout).

### 3.5 `GET /waiting-room` and `GET /v1/lounges`

`/waiting-room`: `{"cap", "cap_configured", "thermal_cap", "inflight": {model: n}, "waiting", "admitted_total", "waited_total", "timeout_total", "client_gone_total", "deadline_total", "aged_waiters", "aging_step_s", "lounges": {...}}`. `lounges.lounges` has `P1` to `P7`, each `{"queued", "held", "boarded", "left": {...}}`.

`/v1/lounges`: `{"live": {...the same lounge object...}, "identity": {...}, "db": {...}}`; with the database off, `db.enabled` is `false`.

### 3.6 `GET /requests-by-priority`, `/processed-count-by-priority`, `/recent-activity`, `/callers`, `/thermal-history`

| Path | Query (clamped) | Response keys |
|---|---|---|
| `/requests-by-priority` | `window_s` 5 to 600 (60) | `pressure`, `inflight[]`, `waiting[]`, `by_priority`, `recent[]`, `items_by_priority` |
| `/processed-count-by-priority` | `window_s` 60 to 90000 (86400) | `counts: {"P1": n, ...}`, `total`, `truncated` |
| `/recent-activity` | `page`, `page_size`, `sort` (`ts`), `dir` (`desc`) | `page`, `page_size`, `total`, `rows[]` of `{ts, priority, agent_id, app_id, model, tier, status, latency_ms}` |
| `/callers` | `window_s` 60 to 90000 (3600), `limit` 1 to 500 (50) | `callers[]` of `{agent_id, app_id, n, models[], last_ts, priority, registered, exempt_under_isolation}`, `unattributed`, `identity_live` |
| `/thermal-history` | `window_s` (240), `max_points` (600) | `points[]` of temperature, CPU, RAM, swap, PSI and state samples |

These read the in-memory ring and a bounded scan of `HELM_LOG`; they do not call a model. The scans are memoised, so a request can take a few seconds to show up (I saw a new caller appear on `/callers` before `/recent-activity` showed its row). `page_size` is clamped server-side (a request for 2 answered with 25).

### 3.7 `GET /metrics`

JSON by default: `{"routes_total", "gpu_blocked_total", "forced_total", "tokens_prompt_total", "tokens_completion_total", "latency_ms_sum", "by_classification", "by_tier", "by_lane", "by_status", "by_provider_class", "by_agent", "isolation_blocked_total", "isolation_exempt_total", "latency_ms_avg", "thermal": {...}}`. With `?format=prometheus` the body is `text/plain; version=0.0.4` with one `name value` or `name{key="x"} value` line per series (for example `helm_routes_total 3`, `helm_by_tier{key="LOCAL_MAIN"} 1`) and no `# TYPE` or `# HELP` lines. Counters reset on restart.

### 3.8 `GET /reload`

Re-reads `helm.conf` and every YAML/JSON config file. Returns `{"ok": true, "reloaded": true}`. Also done by `SIGHUP`. There is no validation response: errors appear in the log (`routes_missing`, `helm_conf_bad_value`, `channels_config_invalid`). Check `/rationale` afterwards.

### 3.9 `GET /isolation`

Declared isolation state: `mode`, `base_mode`, `override_active`, `forwarding`, `owner`, `run_id`, `expires_in_s`, `blocked_total`, `exempt_total`, `exempt_roster`, `config_dir`, `limits`, `faults`, `state_path`, and more. See [HELM-ISOLATION.md](HELM-ISOLATION.md).

## 4. Control endpoints

### 4.1 Isolation: `POST /isolation/activate` and `/isolation/deactivate`

Loopback only (from another address: `403 loopback_only`). Needs the bearer token; without it `401 unauthorized`.

```bash
AUTH="Authorization: Bearer $HELM_FORCED_MODEL_TOKEN"
curl -s -X POST http://127.0.0.1:18790/isolation/activate -H "$AUTH" \
  -d '{"mode":"TESTING","ttl_s":60,"owner":"me","run_id":"run-1"}'
```

```json
{"ok": true, "token": "isol-...", "mode": "TESTING", "run_id": "run-1", "ttl_s": 60, "ttl_clamped": false,
 "rearmed": false, "expires_in_s": 59, "deadline_at": "...", "resident_at_activation": [],
 "exempt_roster_size": 6, "memory_roster_degraded": false, "source_ip": "127.0.0.1"}
```

While active, a request from a caller outside the exempt roster is refused:

```
HTTP 503   Retry-After: 60   X-HELM-Isolation: TESTING   X-HELM-Admitted: false
{"error": "helm_isolation_active", "status": "deferred", "reason": "helm_isolation_testing",
 "retry_after_ms": 60000, "isolation_mode": "TESTING", "isolation_expires_in_s": 59, "bench_run_id": "run-1",
 "message": "HELM is in benchmark isolation (TESTING): ... This is a POLICY refusal, not a HELM outage ... do not fall back to ollama directly."}
```

Treat that as "back off", never as "HELM is down".

Activate body: `mode` (`TRAFFIC`, `TESTING`, `OFF`), `ttl_s`, `owner`, `owner_pid`, `bench_key`, `run_id`, `models_declared`, `token`. `OFF` requires `ttl_s` of at most 900 and answers `400 ttl_exceeds_max` above it. Deactivate body: `{"token": "<the token activate returned>"}` or `{"stale": true}` (only if `owner_pid` is dead). A wrong token answers `403 token_mismatch`. I verified activate, the 503 refusal and deactivate with the token. I did not exercise `OFF`.

### 4.2 Forced model: `/forced-model/*`

`GET /forced-model/status` needs no auth:

```json
{"enabled": false, "forced_model_id": null, "scope": null, "set_by": null, "set_at": null,
 "reason": null, "expires_at": null, "fallback_policy": null, "validation": null}
```

`POST /forced-model/enable`, `/disable`, `/update` need the bearer token (`401 unauthorized` otherwise). Bodies are in [CONFIGURATION](CONFIGURATION.md#13-forced-model). I verified the 401 only.

## 5. Checked bags

Hand HELM a request, get a ticket, collect the answer later. **Needs Postgres:** `HELM_BAGS_ENABLED=true` and `HELM_LOUNGE_DB_ENABLED=true`, else `503`:

```json
{"error": "HELM_BAGS_DISABLED", "error_id": "HELM-BAGS-DISABLED", "reason": "flag_off",
 "message": "HELM: checked bags are off (HELM_BAGS_ENABLED and HELM_LOUNGE_DB_ENABLED must both be true; bags never run without the lounge table)."}
```

(`reason` is `flag_off` or `db_off`.) That 503 is what I verified. The rest *was not exercised* and is taken from the source and `docs/FEATURE_NOTES.md`:

| Method and path | Body or query | Returns |
|---|---|---|
| `POST /v1/bags` | a `/route` body plus `callback_url?`, `deadline_s?`, `idempotency_key?`. `agent_id` is **required** (`400 HELM_BAG_NO_AGENT_ID`) | `202 {ticket, state, lounge, position_in_lounge, poll_url, helm_version}`. `409 HELM_BAG_IDEMPOTENCY_REUSED` on a reused key. |
| `GET /v1/bags/<ticket>` | `?wait_s=0..60` long poll | `200 {ticket, state, lounge, arrived_at, boarded_at, served_at, attempts, response_status, response?, error?}`; `404 HELM_BAG_UNKNOWN` |
| `POST /v1/bags/<ticket>/collect` | none | like GET, marks `collected`; `409 HELM_BAG_NOT_SERVED` if not yet served |
| `DELETE /v1/bags/<ticket>` | none | `200 {"state": "cancelled"}` while `queued` or `held`; `409 HELM_BAG_NOT_CANCELLABLE` after boarding |

Bag states: `submitted`, `queued`, `held`, `boarded`, `served`, `collected`, `cancelled`, `expired`, `parked`; after `served`, `callback_sent` or `callback_failed`. Delivery is **at least once**: a restart while a bag is `boarded` re-runs it; use `idempotency_key` and dedupe on the ticket. `served` means HELM answered the chain, not that the model succeeded; read `response_status`. A `callback_url` is refused (`400 HELM_BAG_CALLBACK_REFUSED`) unless its exact `host:port` is in `HELM_BAGS_CALLBACK_ALLOW`. Bags execute through the same `_route_core` as `/route`, so every gate applies identically. Full list of bag error codes: [ERROR_CATALOG.md](ERROR_CATALOG.md).

## 6. Error reference

| Status | Body `error` | Meaning | What to do |
|---|---|---|---|
| 400 | `unknown_semantic_model` | `helm/<name>` not configured; the body lists valid names | use a listed name or add it |
| 400 | `semantic_model_embedding_only` | `helm/embed` sent to a chat endpoint | use `/v1/embeddings` |
| 400 | `semantic_model_not_embedding` | chat name sent to an embeddings endpoint | use a chat endpoint |
| 400 | `route_validation_failed` | only when `route_validation.hard_reject` is true | fix the body |
| 400 | `missing 'input' (or 'prompt') field` | embeddings with no input | add `input` |
| 400 | `ttl_exceeds_max` | isolation `OFF` over 900 s | shorten `ttl_s` |
| 401 | `unauthorized` | bad or missing bearer token | send the right token |
| 403 | `cloud_refused` | named cloud lane not permitted (`reason` says why) | expected on local-only installs |
| 403 | `loopback_only` | `/isolation/*` from a non-loopback address | call from the host |
| 403 | `source not allowed` | bridge listener, source outside CIDR | fix `HELM_BRIDGE_ALLOW_CIDR` |
| 403 | `token_mismatch` | wrong isolation token on deactivate | use the activate token |
| 404 | `unknown path '...'` | no such endpoint | check this page |
| 429 | `rate limited` | bridge listener rate limit | slow down |
| 499 | `CLIENT_GONE` | you closed the connection while queued; nothing ran | n/a |
| 500 | `no tier resolved` | chat and generate endpoints: no tier for the classification (routes empty or incomplete) | fix `helm-routes.yaml` |
| 503 | `forced_model_unavailable_fail_closed` | **`/route` only**, when the chain is empty for the same reason. The name is misleading: it does not mean forced-model mode is on (verified with an empty routes file). | fix `helm-routes.yaml` |
| 502 | `ollama_unreachable: ...` | Ollama down or wrong address | check Ollama, `OLLAMA_HOST`/`OLLAMA_PORT` |
| 503 | `HELM_MEMFIT_DEFER` | cold load does not fit memory now; `Retry-After` set | wait, or free memory; see [Operations](HELM_OPERATIONS.md#44-memory-defer) |
| 503 | `HELM_CONTIG_DEFER` | contiguous-memory gate (GB10) | see Operations |
| 503 | `THERMAL_HOLD` | defined in the code but **not produced in 3.1** (its timeout is switched off; waiters now end at their deadline as `504`) | n/a |
| 503 | `helm_isolation_active`, `helm_forwarding_off` | isolation refusal | back off until the window closes |
| 503 | `lane_blocked`, `price_cap_no_eligible_tiers`, `spark_only_mode`, `outbound_gate_closed` | policy refusals | see CONFIGURATION |
| 503 | `HELM_BAGS_DISABLED`, `HELM_LOUNGE_DB_DOWN` | bag endpoints unavailable | enable the flags / fix Postgres |
| 504 | `HELM_DEADLINE` | your deadline passed while waiting; nothing ran | raise the deadline or lower load |

Error ids (`HELM-...`) and operator actions for the Release 2 errors are in [ERROR_CATALOG.md](ERROR_CATALOG.md).

## 7. Calling HELM from code

**OpenAI Python SDK:**

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:18790/v1", api_key="unused",
                default_headers={"X-HELM-Agent": "my-app", "X-HELM-Priority": "4"})
r = client.chat.completions.create(model="helm/small",
        messages=[{"role": "user", "content": "hi"}])
print(r.choices[0].message.content)
```

**Plain `requests`:**

```python
import requests
r = requests.post("http://127.0.0.1:18790/route", timeout=900,
    json={"task_type": "synthesis", "agent_id": "my-app", "priority": 5,
          "messages": [{"role": "user", "content": "Summarise ..."}]})
r.raise_for_status()
print(r.headers["X-Helm-Tier"], r.json()["message"]["content"])
```

**Client rules that keep you out of trouble:**

1. Set a client timeout at least as long as your tier's `timeout_s`; HELM may legitimately hold a request in a queue.
2. Treat `503` with `Retry-After` (memfit, contiguous, thermal, isolation) as *retry later*, with jitter. Do **not** fall back to calling Ollama directly: that is the contention HELM exists to prevent.
3. Never send a priority above what your caller deserves; there is no authentication behind the number.
