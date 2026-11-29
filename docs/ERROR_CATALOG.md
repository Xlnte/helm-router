# HELM error catalog (v3.0, extended to 3.8; current for release 4.0)

Durable, cross-boundary failure modes only. Ids appear as `error_id` in the response body
and/or the `route.jsonl` event. Every entry: symptom, meaning, causes, diagnosis, recovery. Config flags are
in `config/helm.conf.example`; design in the Release 2 brief (kept by the maintainers, not shipped).

| Id | Surface | Where |
|---|---|---|
| HELM-CLOUD-NOT-SERVED | 429/502/503/504 body `cloud_not_served` | caller |
| HELM-CLOUD-QUOTA | 503 body `cloud_not_served`, `status: deferred` (HELM 3.8) | caller |
| HELM-LOUNGE-DEADLINE | 504 body `HELM_DEADLINE` | caller |
| HELM-LOUNGE-DEADLINE-UNATTAINABLE | 503 body `HELM_DEADLINE_UNATTAINABLE` | caller |
| HELM-LOUNGE-STATE | log event | operator |
| HELM-LOUNGE-HOLD-THREAD | log event | operator |
| HELM-LOUNGE-HOLD-UNATTAINABLE | log + HELM-73 alarm | operator |
| HELM-LOUNGE-DB-DOWN | log; 503 `HELM_LOUNGE_DB_DOWN` on bag endpoints | operator / bag caller |
| HELM-LOUNGE-DB-IMPORT | log + HELM-73 alarm | operator |
| HELM-BAGS-DISABLED | 503 | bag caller |
| HELM-BAG-NO-AGENT-ID | 400 | bag caller |
| HELM-BAG-CALLBACK-REFUSED | 400; log `bag_callback_failed` | bag caller / operator |
| HELM-BAG-PARKED | log | operator |
| HELM-CHANNELS-CONFIG | log `channels_config_invalid` | operator |

## HELM-LOUNGE-DEADLINE (504 `HELM_DEADLINE`)
- **Symptom:** a request ends 504 with `{error: HELM_DEADLINE, error_id, status: "left", waited_ms, deadline_s, deadline_source, lounge, where}`.
- **Meaning:** the request's deadline passed while it waited (`where`: `thermal_gate`, `waiting_room`, `held`, `boarding`, `bag_queue`, `pre_dispatch` (HELM-362: time left was under one measured service time, so the call was not started)) and **nothing was run**. Exception: `where: "ollama_call"` means an explicit deadline cut a running call short. The slot is released; no leak.
- **Deadline sources:** header `X-HELM-Deadline-S` > body `deadline_s` > default `HELM_LOUNGE_DEFAULT_DEADLINE_S` (900). Memory callers have no default (`HELM_LOUNGE_MEMORY_DEADLINE_S=0`); an explicit deadline always applies. A bad value is ignored and counted (`deadline_bad_value_total`).
- **Diagnose:** `GET /v1/pressure` `lounges.left` and `lounges.deadline_sources`; route.jsonl `lounge_left` events.
- **Recovery:** caller retries or raises the deadline; a sustained rate means the lane is saturated (see `/v1/lounges`).

## HELM-LOUNGE-DEADLINE-UNATTAINABLE (503 `HELM_DEADLINE_UNATTAINABLE`)
- **Symptom:** a request ends 503 at once with `{error: HELM_DEADLINE_UNATTAINABLE, status: "deferred", reason: "deadline_unattainable", where: "thermal_gate", scope, queued_ahead, limit, service_s, estimated_wait_ms, deadline_s (declared), remaining_s (time left), deadline_source, retry_after_ms, retry_after_source}` and a `Retry-After` header.
- **Meaning:** HELM's measured wait for this scope (`(queued ahead + inflight + 1) / limit x service-time EWMA`) exceeds the time left on the request's deadline. Nothing was queued or run. The service-time EWMA samples only slots held by passengers that boarded (reached the upstream call); a slot released without boarding is not a sample. A fault inside the check is counted (`gate_errors`, event `thermal_gate_error op=deadline_refuse`) and the passenger queues as before. Memory-roster callers and requests without a deadline are never refused. Only active when `HELM_DEADLINE_REFUSE_ENABLED=true` and the scope has `HELM_DEADLINE_REFUSE_MIN_SAMPLES` service samples.
- **Diagnose:** `GET /v1/pressure` `scopes.<backend>.estimated_wait_s`, `deadline_unattainable_total`; route.jsonl `deadline_unattainable` events.
- **Recovery:** caller honours `Retry-After` or sends a longer deadline; sustained refusals mean the lane is oversubscribed (use `/v1/bags`). Kill switch: `HELM_DEADLINE_REFUSE_ENABLED=false` + `/reload`.

## HELM-LOUNGE-STATE
- **Symptom:** log `lounge_illegal_transition`, `lounge_db_bad_op`, `lounge_db_row_error`.
- **Meaning:** a passenger state change outside the allowed table, or a malformed/poison writer op. The transition is refused or the op dropped and counted (`illegal_transition_total`, `row_errors_total`); the request itself is unaffected.
- **Diagnose:** the log line carries ticket and class only (no prompts). A rising counter is a bug: file it in HELM.

## HELM-LOUNGE-HOLD-THREAD
- **Symptom:** log `lounge_hold_thread_dead` or `lounge_hold_error` (`where: pass`).
- **Meaning:** the hold-pass thread `helm-lounge-hold` died or a pass raised. Held passengers still leave by their deadline or the implicit cap; they are not stranded.
- **Recovery:** `GET /reload` restarts the thread (idempotent). `/v1/pressure.lounges.hold_loop.alive` must be true. Kill switch: `HELM_LOUNGE_MEMFIT_HOLD_ENABLED=false` (today's immediate 503).

## HELM-LOUNGE-HOLD-UNATTAINABLE
- **Symptom:** log `lounge_hold_unattainable` and a HELM-73 alarm: a model/agent/priority held longer than `HELM_LOUNGE_HOLD_UNATTAINABLE_ALARM_S` (600) with `attainable=false`.
- **Meaning:** the memory the passenger needs cannot be freed by anything HELM may evict (protected or in-flight residents). It waits for its deadline or the implicit cap.
- **Recovery:** free memory by hand (operator decision), or let the deadline end it. Do not raise the reserve to "make room".

## HELM-LOUNGE-DB-DOWN
- **Symptom:** log `lounge_db_down`, `lounge_writer_error`, `lounge_queue_dropped`, `lounge_spool_error`, `lounge_db_no_dsn`, `lounge_writer_dead`; `/v1/pressure.lounge_db.up=false`. Bag endpoints answer 503 `HELM_LOUNGE_DB_DOWN` only when neither Postgres nor the spool could take the row.
- **Meaning:** the lounge writer cannot reach Postgres. Live rows spool (`/var/log/helm/lounge-spool.jsonl`, 0600) and replay in order on reconnect; a full queue drops LIVE rows (counted), never bag rows, and never blocks a request. Routing is unaffected.
- **Causes:** Postgres down, role/password mismatch, `HELM_LOUNGE_PG_URL` missing from the process environment (`lounge_db_no_dsn`), `pg_hba`, spool disk full (`HELM_LOUNGE_SPOOL_MAX_MB`).
- **Diagnose:** `/v1/pressure.lounge_db` (`up, writer_alive, queue_depth, spool_depth, down_total, down_since`); the HELM-73 alarm fires after 15 min down.
- **Recovery:** fix the cause; the spool replays by itself. Kill switch: `HELM_LOUNGE_DB_ENABLED=false` + `/reload` (spool kept, replayed on the next enable).

## HELM-LOUNGE-DB-IMPORT
- **Symptom:** log `lounge_db_import_failed`, alarm `helm-lounge-db-import`; `/v1/pressure.lounge_db.import_ok=false`, `enabled` stays false.
- **Meaning:** `import psycopg2` failed (<service-user>'s psycopg2 is a user-site package). The DB half stays off; bags cannot run.
- **Recovery:** repair the package for user <service-user>; `/reload`.

## HELM-BAGS-DISABLED (503)
- **Symptom:** any `/v1/bags*` call answers 503 `HELM_BAGS_DISABLED` with `reason: flag_off | db_off`.
- **Meaning:** `HELM_BAGS_ENABLED` or `HELM_LOUNGE_DB_ENABLED` is false. Bags never run without the lounge table. Both are false at the 3.0 restart by design.
- **Recovery:** the staged flips in the deploy checklist (DB flag, then bags flag >= 24 h later), each by `/reload`.

## HELM-BAG-NO-AGENT-ID (400)
- **Symptom:** `POST /v1/bags` answers 400 `HELM_BAG_NO_AGENT_ID`.
- **Meaning:** a bag needs an `agent_id` (header `X-HELM-Agent` or body `agent_id`). A new API has no legacy callers, so HELM does not guess one.

## HELM-BAG-CALLBACK-REFUSED (400, and log)
- **Symptom:** `POST /v1/bags` with `callback_url` answers 400 `HELM_BAG_CALLBACK_REFUSED` with a `reason`; or log `bag_callback_failed` after the 4 sends.
- **Meaning:** the `host:port` pair is not in `HELM_BAGS_CALLBACK_ALLOW` (default empty = poll only), or it is HELM's own port or an Ollama port (refused even if listed), or the resolved IP is link-local/multicast/unspecified/reserved, or the target answered a redirect (not followed). A failed callback keeps the bag `served`; polling works.

## HELM-BAG-PARKED
- **Symptom:** log `bag_parked`; bag state `parked`.
- **Meaning:** `left_reason max_attempts`: HELM restarted while the bag was `boarded` more than `HELM_BAGS_MAX_ATTEMPTS` (3) times. `left_reason max_retries`: the bag got `HELM_BAGS_MAX_RETRIES` (30) retry outcomes in a row without a deadline (typically a permanent 503: `lane_blocked`, `forced_model_unavailable_fail_closed`, price cap, `cloud_requires_human_escape`); the log carries `retries`, `status` and `error`, and the last response is stored as the bag's `error`. The retry count is in memory (a restart resets it). Execution is at-least-once; a parked bag is not retried.
- **Recovery:** `max_attempts`: the caller resubmits (use an `idempotency_key`); find why HELM keeps restarting. `max_retries`: fix the refusal named in `error` (lane, forced model, price cap), then resubmit.

## HELM-CHANNELS-CONFIG
- **Symptom:** log `channels_config_invalid` (`error_id` HELM-CHANNELS-CONFIG).
- **Meaning:** a `channels.models` entry is invalid (value not 1/2/4/8, `base_urls` count mismatch, non-loopback URL, or a `slots` value above the key's scope cap). The model keeps today's cap; nothing is clamped.

## HELM-ROUTE-UNKNOWN-TIER
- **Symptom:** log `route_unknown_tier` (`error_id` HELM-ROUTE-UNKNOWN-TIER, fields `tier`, `classification`, `agent_id`); `/metrics` `unknown_tier_total` rises.
- **Meaning:** `pick_tier_chain` met a `local_tier`/`cloud_tier` in `helm-routes.yaml` that is not defined under `tiers:` (for example a stale `CLOUD_FREE` / `CLOUD_PREMIUM`, deleted in v3.2 by HELM-226 / HELM-95). The tier is dropped from the chain as before; the route still serves from the remaining tiers. Logged once per tier per 5 minutes; every hit is counted.
- **Recovery:** fix the classification in `helm-routes.yaml` (remove the reference or define the tier), then `GET /reload`.

## HELM-CLOUD-NOT-SERVED (429 / 502 / 503 / 504 body `cloud_not_served`, HELM 3.5, HELM-357)
- **Symptom:** a `helm/cloud` + `web_search` request fails fast with `{error: cloud_not_served, reason, ...}`; log `cloud_not_served`; `/metrics` `cloud_not_served_by_reason{key=...}` rises.
- **Meaning:** MiniMax did not produce an answer and HELM, by rule, ran no local model (`fallback: none`, `fallback_source` says why). Reasons: `thinking_exhausted` (502, M3 spent the whole completion budget inside `<think>`; token fields in the body), `rate_limited` (429, `retry_after_s` when MiniMax sent `Retry-After`), `timeout` (504), `overloaded` (503, MiniMax 529/503), `upstream_error` (502, any other non-2xx or in-band error), `provider_unreachable` (502).
- **Diagnose:** `route.jsonl` events `cloud_fallback_disabled` (the chain was shaped cloud-only) and `cloud_not_served` (reason, status, upstream_status, latency_ms, tokens); `cloud_minimax_call` ok=false carries `reason` and `retry_after_s`.
- **Recovery:** `rate_limited` / `overloaded` / `timeout`: the caller retries later (HELM never retries). `thinking_exhausted`: prompt or budget problem, not transient. To get the old local fallback: send `cloud_fallback: "local"` per request, or set `HELM_CLOUD_WEB_SEARCH_NO_FALLBACK=false` and `GET /reload`.

## HELM-CLOUD-QUOTA (503 body `cloud_not_served`, `status: deferred`, HELM 3.8, HELM-361; mode `HELM_CLOUD_QUOTA_MODE`, default off)
- **Symptom:** a `helm/cloud` call returns in about 1 ms with `{error: cloud_not_served, error_id: HELM-CLOUD-QUOTA, status: deferred, reason, retry_after_ms, retry_after_source, window_reset_at}` and `Retry-After`; route.jsonl `cloud_quota_refused`; `/v1/pressure.cloud_quota.minimax.state` is `open` or `probe`.
- **Meaning:** the MiniMax Token Plan window is spent (3 consecutive Token Plan 429s), or one probe is already in flight, or `pace` mode is shedding bulk callers. HELM sent NOTHING upstream and ran no local model on a cloud-only request. `reason`: `quota_exhausted`, `quota_probe_pending`, `quota_paced`. `retry_after_source`: `upstream_retry_after`, `learned_window`, `hour_boundary`, `probe_interval`, `pace` (always clamped 15..3600 s).
- **Diagnose:** `/v1/pressure.cloud_quota` (state, window spend, learned budget, `learned_resets`); route.jsonl `cloud_quota_state` (every transition), `cloud_quota_shadow` (shadow mode), `cloud_quota_fault` (a breaker fault; the call proceeded as 3.7).
- **Recovery:** the caller retries after `Retry-After` or defers the work. Operator: `HELM_CLOUD_QUOTA_MODE=off` + `GET /reload` restores 3.7 behaviour at once. A first upstream Token Plan 429 (before the breaker opens) is `cloud_not_served` reason `quota_exhausted`, status 429.

## Bag API error strings (no catalog id; HTTP status + `error`)
| Status | `error` | Meaning |
|---|---|---|
| 400 | `HELM_BAG_BAD_BODY` | the body is not a JSON object |
| 400 | `HELM_BAG_BAD_DEADLINE` | `deadline_s` outside 1..86400 |
| 409 | `HELM_BAG_IDEMPOTENCY_REUSED` | this `agent_id` already used the `idempotency_key`; the body carries the existing `ticket` and `poll_url` |
| 409 | `HELM_BAG_NOT_SERVED` | `collect` on a bag that is not yet `served` |
| 409 | `HELM_BAG_NOT_CANCELLABLE` | `DELETE` on a bag that is `boarded` or finished (cancel works only while `queued` or `held`) |
| 404 | `HELM_BAG_UNKNOWN` | no such ticket (a DB error on the read-through is 503 `HELM_LOUNGE_DB_DOWN`, never a guessed 404) |
| 500 | `HELM_BAG_WORKER_ERROR` | the bag thread raised; the bag retries (`bag_retry_total`) |

A 400 at submit that comes from request validation is the same 400 `/route` would give.

## Unchanged ids
`HELM-MEMFIT-DEFER` (503, `held_ms` added when a hold ran), `HELM-MEM-CONTIG-SHORT`: unchanged when a hold is not allowed or `HELM_LOUNGE_MEMFIT_HOLD_ENABLED=false`.

## HELM-207 / HELM-322 / HELM-343 search (`POST /v1/search`, HELM 3.3+, flag `search.enabled`, default OFF)
Refusal vs failure are distinguishable by SHAPE: 403 `search_refused` = the query did NOT leave the box; 429/502/504 = it did.

| Status | `error_id` | Meaning |
|---|---|---|
| 403 | `HELM-SEARCH-REFUSED` | `{error: search_refused, stage: A\|B0\|B1\|B2\|C, reason, detail, request_id, query_sha12}`. `reason` is a closed set (`lib/helm_search/contract.py::REASONS`), counted as `search_refused_total{stage,reason}`. `detail` is fixed text and never echoes the query. `flag_off` = the feature is disabled. `guard_unavailable` = a model guard could not run: not built (no `local_route`, see the `search_guards_not_built` reload line), the local call was refused (TESTING isolation: expected, never an incident), errored, or hit `guard.timeout_s` (HELM 504). Fail closed, never skipped, never cached, never written to the refused-query audit (HELM-343 D-3). HELM-343 (3.4) guard reasons: `guard_unparseable` (B1/B2 reply broke the strict JSON contract), `guard_unsafe` (B1: private person / tenant data / secret / low confidence), `not_a_search` (B0, B1 or B2), `adversarial_leak_possible` (B2). B1 pass + B2 refuse is counted `search_guard_disagreement_total`; every guard call `search_guard_call_total{stage,model,parsed}` and a `search_guard_call` event (no query text); repeats served from the verdict cache count `search_guard_cache_hits_total`. `search_denylist_missing` (reload line, level error when enabled; `state` absent|unreadable|disabled_in_config) = B0 rule 7 is skipped and B1/B2 are told so in their prompt. `search_ctx_build_failed` = the ctx raised at reload; `/v1/search` then answers 503 `search_unavailable` (HELM-343 FILE-5). `provider_not_configured` (stage C, HELM-322) = the provider has no key in env or no `search_url`; zero I/O. Refused-query audit (`refused_audit.plaintext_file`, 0600; `null` or `""` = OFF, HELM-343 FILE-4) masks the matched text of `secret_pattern`/`pii_pattern` refusals as `[REDACTED:<reason>]` |
| 429 | `HELM-SEARCH-RATE-LIMITED` | HELM-322. `{error: search_rate_limited, provider, upstream_status: 429, retry_after_s, request_id, query_sha12}`. The provider refused for quota (MiniMax Token Plan, `rate_limit_error`); nothing failed and the query DID leave the box. `retry_after_s` = upstream `Retry-After` (seconds or HTTP-date) when sent, else `null`. HELM never retries or sleeps; counted `search_rate_limited_total{provider}`, logged on `search_provider_call` with `upstream_status: 429`. No HELM-side per-caller quota (by design, no cap) |
| 400 | `HELM-SEARCH-BADREQ` | `{field}` names the bad field (`q`, `n`, `provider`, `verify`, `lang`, `priority`, `task_id`, `body`) |
| 502 | `HELM-SEARCH-UPSTREAM` | the provider failed after the query left the box (`provider`, `upstream_status`); never a 200 |
| 504 | `HELM-SEARCH-TIMEOUT` | `search.deadline_s` exceeded (`stage`: `outbound` = before the provider call, the query did not leave; `provider` = after). Counted `search_timeout_total{stage}`, logged `search_timeout` |
| 499 | (client gone) | caller left while queued in the cloud room |
| 503 | `HELM-SEARCH-UNAVAILABLE` | search package/context not loaded; counted `search_unavailable_total` (no log line: no ctx to log through) |
| 500 | `HELM-SEARCH-INTERNAL` | handler bug, logged `search_internal_error`, counted `search_internal_error_total` |

200 `search_status: "ok_empty"` with `results: []` is the only legal empty success. Every result row carries `tag` (`confirmed|disputed|unverified`);
until the inbound-verification ticket lands every row is `unverified` and `verification.inbound.status` is `not_built`
(`skipped_by_caller` when the request says `verify: "outbound_only"`, HELM-322 D3). Every 200 carries `raw_count` (organic rows
upstream returned before the `n` cap), `region` (`CN`), `disclaimer` and `provider_hints_applied: []` (`lang` is logged, not forwarded).
