# HELM feature notes by release

Long-form notes kept from the reference deployment, newest features first within each section. For a quick start see [../README.md](../README.md); for the full documentation set see [INDEX.md](INDEX.md).

## Overview (reference deployment)

HELM (`helm-proxy-v2.py`, port **18790**, loopback + docker-bridge 172.19.0.1) is the sole LLM
routing authority on this box. Every local/FORGE model call goes through it — never direct to
`ollama:11434` — so its WaitingRoom can apply admission control and priority ordering. The
memory system (memory-system/embeddings) depends on it and is never suspended.

## Install (fresh box)

```sh
deploy/install.sh --help                 # every flag and default
deploy/install.sh --prefix /opt/helm --no-systemd --no-sudoers   # user mode, no sudo
make install-check                       # acceptance test: temp prefix, free port, /healthz + /v1/pressure
```

**Preflight Ollama probe.** Step 1 of `install.sh` opens one TCP connection to
`OLLAMA_HOST:OLLAMA_PORT` (default `127.0.0.1:11434`, 2 s timeout) and closes it; no HTTP request is
sent. Here `OLLAMA_HOST` is a bare host name or IP, not a URL. If
nothing answers, the install stops with `ollama not reachable at HOST:PORT`. Point it at your
Ollama with `OLLAMA_HOST=... OLLAMA_PORT=... deploy/install.sh ...`.

**`--no-ollama-check`** skips that probe. Use it when Ollama is installed later or runs on another
host, and **always** when rehearsing an install on a box whose Ollama is in production use, so the
rehearsal never touches the live port. The acceptance test (`tests/install/test_fresh_box.sh`)
already passes it.

Configuration templates (`config/*.example`, `deploy/helm-proxy.env.example`) carry placeholders
such as `<secrets-dir>` and `<helm-host>` where the reference deployment had
site-specific values; set your own in the installed config or the environment.

## Reference deployment notes

- Runs as a **system-scope systemd unit** `helm-proxy.service` (`User=<service-user>`), converted from the
  original <service-user> user unit 2026-08-27 ("Task U") — check with `sudo systemctl status
  helm-proxy.service` (NOT `systemctl --user -M <service-user>@ ...`, which now shows the unit as
  disabled/dead; that copy at `<old-home>/.config/systemd/user/helm-proxy.service` is a stale
  leftover, superseded by `/etc/systemd/system/helm-proxy.service`). ExecStart
  `/srv/helm/helm-proxy-v2.py`.
- Health: `curl -s http://127.0.0.1:18790/healthz` · Reload config: `curl http://127.0.0.1:18790/reload` (or SIGHUP).
- Route log: `/var/log/helm/route.jsonl` (stdout/err: `/var/log/helm/proxy.log`). `/tmp/helm.log` is a stale v1 path.
- Semantic model names (`helm/small|large|coder|summary|embed`) resolve via `semantic_models:` in
  `helm-routes.yaml`. **`helm/embed` = qwen3-embedding:0.6b-q8_0 1024-dim (HELM-237, 20261029; was
  nomic-embed-text 768-dim) — never repoint it without an approved full re-embed plan** (mixed
  embedding spaces silently corrupt similarity search). A request with **no `model`** on an embeddings
  endpoint is treated as `helm/embed` (v3.2, HELM-318) and marked (`model_defaulted` log field, response
  header `X-HELM-Embed-Model-Defaulted`, counter `embed_model_defaulted_total`).
- **OpenAI shim (v3.2):** `stream:true` on `/v1/chat/completions` returns *synthesized* SSE (HELM-191): the
  generation is buffered upstream, then emitted as a correct `chat.completion.chunk` stream ending in
  `finish_reason` and `data: [DONE]` (first byte arrives after the full generation; token-level streaming is
  a separate L ticket). `GET /v1/models` returns the OpenAI list (HELM-204). A literal `model` the chat
  endpoints ignore (HELM-14 contract) is now visible: `X-HELM-Model-Requested` / `X-HELM-Model-Served`
  response headers, `model_requested` / `model_substituted` on `legacy_route` and `legacy_generate` events,
  `/metrics` `model_substituted_total` (HELM-131 / HELM-286; no 404 - decision D-1).
- Network membership (for example a private Tailscale network) is the authorization boundary; do not add auth layers here.
- **Cloud gate (HELM-148, v1.6):** a request reaches ANY cloud provider only if its
  **registered** priority (helm-priorities.yaml / census; a request-body priority never counts) is
  **P1/P2** AND the operator has **granted** it cloud (census `llm_access` in `helm-apps.yaml` with
  `CLOUD_MASTER` on, or the operator's `/cloudok` escape approval, which unlocks `:free` tiers only) AND it
  is **not never_cloud** (request body or census). P3 and lower never reach cloud; nothing is
  granted by a name in the request. One function decides: `_cloud_gate`, run by `dispatch()` at
  every non-local tier; refusals log `cloud_gate_refused` with a `reason`. Grant keys in a request
  body are stripped (`reserved_grant_key_stripped`); request data never becomes a file path
  (approval tokens and claude_code job ids are pattern-checked and contained).
- **WaitingRoom wait on every event (ST-004 delivery 0, v1.7):** `route`, `legacy_route`,
  `legacy_generate`, `embed` and `embed_fail` events carry `wr_wait_ms` (ms from arrival at
  `admit()` to admission; `0` = admitted at once) and `wr_admit` (`clean` | `timeout` | `none`).
  `none` means the request never entered the WaitingRoom (cloud tier, refused pre-queue) and
  carries `wr_wait_ms: null` — a missing wait never reads as a zero wait. Log-only: no
  telemetry column, query it as `raw->>'wr_wait_ms'` in `helm.route_events`.
- **Memory roster + lane aging (ST-004 delivery 2, v1.8):** the memory-critical roster
  (thermal-RED exemption, benchmark-isolation exemption, aging) is read from
  `memory_roster:` in `helm-priorities.yaml` — emitted by `telemetry/helm_priorities_sync.py`
  from the overlay's `memory_roster` (3..8 never_cloud tokens; `--apply` is refused without it)
  — and no longer derived from `never_cloud` (review F-02). A file without the key runs the
  degraded path (`helm_memory_roster_degraded` with `reason: key_absent`, counted,
  `memory_roster_degraded` + `memory_roster_source` on `/v1/pressure`). Lane aging: a waiting
  `memory_roster` request gains one WaitingRoom level per `HELM_LANE_AGING_STEP_S` (helm.conf,
  default 45 s, `0` = off — a manual edit, then `/reload`), floor P2, never above; nobody else
  ages. The aged level never leaves the WaitingRoom: payload/logged `priority` and the cloud gate
  keep the resolved value; `wr_aged_levels` (only when > 0) on the event and `aged_waiters` on
  `/v1/pressure` are the only traces (review F-05).
- **Contiguous-memory gate for cold loads (HELM-266 under HELM-260, v2.26, 20261021):**
  on GB10 unified memory every COLD model load creates a CUDA context, and the NVIDIA driver
  needs physically contiguous RAM (order>=9 blocks in `/proc/buddyinfo`) for it; with none free
  the runner dies in `ggml_cuda_init` while 20-70 GB are "available" (tiny pool crash loops
  20261021 14:00 and 15:00, 96 + ~60 `tier_failed`). `_contig_gate_admit` now runs after the
  WaitingRoom (and after memfit on the global Ollama) for **every** Ollama instance — main, pool
  tiers, the embed handler. Warm (model on that instance's `/api/ps`): admitted at once, no lock.
  Cold: one cold load box-wide at a time (`_CONTIG_LOADER`; a second cold load waits, bounded,
  until the first shows resident or `_contig_load_done` reports its outcome), then
  `/proc/buddyinfo` Normal supply (blocks of order >= `HELM_CONTIG_MIN_ORDER`, default 9) must be
  >= `HELM_CONTIG_NEED_MB` (default 64). Short: kernel compaction via `HELM_CONTIG_COMPACT_CMD`
  (`sudo -n /usr/local/sbin/helm-compact-memory`, a root-owned argument-less script behind
  `/etc/sudoers.d/<service-user>-helm-compact`; rate-limited `COMPACT_MIN_INTERVAL_S`), re-read, bounded
  wait (`WAIT_S` 45, poll 2), else **503 `HELM_CONTIG_DEFER`** with `error_id
  HELM-MEM-CONTIG-SHORT`, `Retry-After`, the numbers in the body; counted, on `/v1/pressure`
  `contig`, paged via alertlib (`helm-contig-short`, cooldown 30 min). Bounded entry:
  `QUEUE_MAX` 16 waiters, `LOCK_WAIT_S` 180. Memory-critical callers bypass. Gate faults admit as
  2.25 did, logged `contig_fault` (`HELM-CONTIG-FAULT`) and counted. Events: `contig_gate`
  (admit, with the supply seen), `contig_short`, `contig_compact[_error]`, `contig_load_done`
  (outcome next to the supply at admit — the pair that calibrates `NEED_MB`),
  `contig_inflight_expired`, `contig_alert`. Kill switch `HELM_CONTIG_ENABLED=false`. Deploy kit:
  `deploy/bin/` + `deploy/sudoers/` (was `deploy/helm-266/`).
- **Channels switch (v2.29, 20261027):**
  `channels:` in `helm-routes.yaml` gives ONE model **1, 2, 4 or 8 parallel channels; default 1 for every
  model** not listed (= unchanged behaviour). A channel is one Ollama process serving the model; HELM
  spreads that model's concurrent requests across the listed `base_urls` by least in-flight, so N
  concurrent requests run concurrently instead of one at a time. **Why processes and not
  `OLLAMA_NUM_PARALLEL`:** Ollama 0.32.15 loads every *embedding* model with `numParallel=1` whatever the
  env says (`server/sched.go load()`: "Embedding models should always be loaded with parallel=1"), so the
  embed pool's `OLLAMA_NUM_PARALLEL=4` gives an embedder one slot per process (every runner it starts is
  `-np 1`). Measured 20261027: 4 concurrent Harrier requests through HELM finished 0.048 / 0.083 / 0.118 /
  0.153 s with `wr_wait_ms 0`, `gate_wait_ms 0` — serialised by that one slot, not by HELM. Chat models
  already get in-process channels from `OLLAMA_NUM_PARALLEL` (tiny pool = 6, HELM-219); this switch is the
  same one-pool-process-per-channel idea applied where Ollama will not do it in-process.
  **To set it for a model:** add it under `channels.models` with `channels: N` and exactly N loopback
  `base_urls` (channel 1 = the primary embed pool `HELM_EMBED_BASE_URL`, extra channels =
  `ollama-pool@embed-chN` instances from `deploy/ollama-pools/pool-embed-chN.env`,
  `OLLAMA_MAX_LOADED_MODELS=1`, pinned), then `/reload`. **Only
  `hf.co/mradermacher/harrier-oss-v1-0.6b-GGUF:Q8_0` (jobs app, JSCT-203) uses it today, at 4 channels
  (:11536, :11546, :11547, :11548); every other model stays at 1.** Honoured by the embeddings path and, since v3.0, by chat tiers
  (see "Channels for chat models" below). The ThermalGate scope (`embed`,
  limit 4 in GREEN) and the per-model WaitingRoom cap (`WAITING_ROOM_CAP`) are unchanged, so channels above
  those caps cannot all be used at once. A bad entry (`channels` not in 1/2/4/8, wrong `base_urls` count,
  non-loopback URL) logs `channels_config_invalid` and the model runs on 1 channel; a down channel is probed
  at `/reload` and every 30 s (`channel_down` / `channel_up`) and never fed live traffic; all channels down
  = channel 1 = exactly the v2.28 path. Events `embed` / `embed_fail` carry `channel` (1-based, used) and
  `channels` (configured N); `/v1/pressure` `channels` shows per-channel in-flight and cooldowns. Deploy:
  `deploy/20261027_HELM_CHANNELS_DEPLOY.sh` (install + enable the three instances, pin, restart HELM,
  verify; `rollback` disables them). Tests: `tests/test_helm_channels.py`.
- **Channels for chat models (v3.0, HELM-283; review C-9):** an entry under `channels.models` has a `kind`:
  - `processes` (the default when `base_urls` is present, so every v2.29 entry keeps working): N Ollama
    processes, one per `base_urls` entry, picked by least in-flight after admission. Harrier is the only
    one today (4).
  - `slots`: N parallel slots inside the ONE Ollama instance the tier already uses. `channels` is 1, 2, 4
    or 8; `per_backend: {tiny: 4, ollama: 2}` overrides it per backend label. No `base_urls`. HELM sets the
    WaitingRoom key's cap to N. **A value above the key's scope cap is refused, not clamped** (logged
    `channels_config_invalid`, error id `HELM-CHANNELS-CONFIG`; the key keeps today's cap): the cap is the
    instance's own `OLLAMA_NUM_PARALLEL`, i.e. the pool's GREEN top limit (tiny pool = 6) or, on the main
    instance, `WAITING_ROOM_CAP` (4). HELM cannot make Ollama run more slots than it was started with.
  - **No entry = today's behaviour exactly:** tiny pool key cap 6, main key cap 4. There is no
    `instances:` block (it would be a third copy of `OLLAMA_NUM_PARALLEL`).
  Kill switch: `HELM_CHANNELS_CHAT_ENABLED=false` + `/reload` (chat tiers ignore `channels:`).
  Commented example (kept here, NOT in `config/helm-routes.yaml`, which carries live uncommitted edits):
  ```yaml
  channels:
    models:
      # Bolt E4B on the tiny pool (live since 20261030 02:00 with no entry: its WR key `<bolt>@tiny` has cap 6).
      # "hf.co/unsloth/NVIDIA-Nemotron-3.5-Bolt-E4B-GGUF:UD-Q8_K_XL":
      #   kind: slots
      #   channels: 4                      # 1/2/4/8, must be <= the key's scope cap (tiny 6, main 4)
      #   per_backend: {tiny: 4, ollama: 2}   # optional; OCR_PRIMARY runs Bolt on main
  ```
  **Where it shows:** `GET /models` rows (`models[]`) carry `channels` (effective count), `channel_kind`
  (`slots` | `processes` | null when no chat tier serves the model), `channel_inflight` (channel in-flight for
  processes, WaitingRoom in-flight for slots) and `channel_urls` (processes only). A model with no entry
  reads the scope cap its key already has (a model on the tiny pool: `slots`, 6). `GET /v1/pressure`
  `channels.models` has `{model: {kind, channels, inflight, down}}`. Chat events carry `channel`,
  `channels` and `channel_kind`. Tests: `tests/test_helm_channels.py`, `tests/test_helm283_chat_channels.py`.
- **Page-cache flush before compaction (HELM-282, v2.28, 20261027):**
  HELM-280 (20261027 20:02) showed the v2.27 lever is a no-op at the wall: 31 `contig_compact` lines, every one
  `supply_after_mb 0`, 14 cold loads dead in `kgrctxAllocMainCtxBuffer` with 6.3 GB MemFree — all of it in
  <= 512 KiB fragments, **zero order>=8 blocks**. `sync; drop_caches=1; compact_memory=1` took order-8 from 0
  to 225 in 22 s and the 35B loaded. So the gate now (1) reports the order>=8 count (`blocks_ge8` on
  `contig_gate`/`contig_short`/the 503 body/`last_supply`; HELM-280 E8: order-8, not order-9, predicts a
  load passing CUDA init), (2) treats `blocks_ge8 < HELM_CONTIG_FLUSH_MIN_BLOCKS8` (32) as a second
  compaction trigger next to `supply_mb < NEED_MB`, and (3) **after** the compaction, if order>=8 is still
  below that floor, runs `HELM_CONTIG_FLUSH_CMD` (`sudo -n /usr/local/sbin/helm-flush-caches`, a second
  root-owned argument-less script behind `/etc/sudoers.d/<service-user>-helm-flush`: `sync; echo 1 > drop_caches;
  echo 1 > compact_memory`), at most once per `HELM_CONTIG_FLUSH_MIN_INTERVAL_S` (600 s). Every flush is a
  `contig_flush` event with order-8 / supply / MemFree / Cached before and after and `ms`; a failed or
  missing helper is `contig_flush_error` (counted, `last_flush.ok=false`, the gate decides as v2.27 on the
  supply it has); a rate-limited skip is `contig_flush_skipped` (`reason=rate_limit`, counted). **v3.1 (HELM-314):** `contig_gate` carries `compact_skipped` / `since_last_compact_s` / `flush_skipped` / `interval_bypassed`; `HELM_CONTIG_ZERO_SUPPLY_COMPACT` (true) lets `blocks_ge_min == 0` bypass the compaction interval once per pass; `HELM_CONTIG_SHORT_WAIT_S` (0 = off, cap 30) + `_MIN_PRIO` (5) is an optional bounded supply wait before an `admit_short` for P5-P7 (`admit_after_wait`). `/v1/pressure
  contig` adds `flushes_total`, `flush_errors_total`, `flush_skipped_total`, `admits_after_flush_total`,
  `last_flush`, `flush_enabled`, `flush_min_blocks8`, `flush_min_interval_s`, `flush_next_allowed_in_s`; a
  flush that restores order-9 supply admits as `action=admit_after_flush`. drop_caches **1** not 3:
  dentries/inodes are what Postgres and memory-index re-stat on every query; the driver needs file pages, and 1 freed
  39 GB. Cost (the Postgres/memory-index file cache, measured once in the runbook) is why the interval is 10 min: a
  failing storm would otherwise flush every 30 s with the compaction, and a second flush minutes after the
  first has nothing left to drop. `HELM_CONTIG_FLUSH_ENABLED=false` = v2.27 exactly (hot-reload). Tests
  `tests/test_helm282_cache_flush.py` (17). Kit `deploy/bin/` + `deploy/sudoers/` (was `deploy/helm-282/`).
- **HELM-266 recalibration (v2.27, 20261021 22:xx):** the v2.26 gate deferred 135 cold
  loads in 3 h (61/h grader) that would mostly have succeeded: the Normal-zone order>=9 count is
  structurally ~0 on this box (1.8 M pages long-term pinned by CUDA/UVM, scattered through the
  pageblocks; whole-zone compaction with 74 GB free still produced 0 blocks) and the kernel
  satisfies NVRM's order>=9 `GFP_KERNEL|__GFP_RETRY_MAYFAIL` allocation by compacting inside the
  allocation, so isolated attempts pass (13/13 single-start loads 20261020-21) and only retry
  storms fail (26-49 llama-server starts/min). The DMA zone's order 9-13 blocks are behind
  `lowmem_reserve` (headroom ~2 MB, `pgalloc_dma` flat) and never count. v2.27 keeps the
  serialiser and the compaction, admits the single attempt when supply is short
  (`HELM_CONTIG_ADMIT_SHORT=true`, `contig_gate.action=admit_short`), and opens a box-wide
  backoff only on an OBSERVED failure (`contig_load_done` 5xx/None -> `contig_load_failed`,
  `HELM_CONTIG_FAIL_BACKOFF_S` 30 s, x2 per consecutive failure, cap 300 s; refusals carry
  `reason=load_failed_backoff` and `Retry-After` = remaining; the next admit forces a
  compaction). `/v1/pressure contig` adds `admits_short_total`, `load_failures_total`,
  `backoff_shorts_total`, `consecutive_failures`, `backoff_remaining_s`, `last_load_failure`.
  Only a 2xx closes the breaker (4xx / Ollama 503 busy are neutral); 3+ consecutive failures
  page. `HELM_CONTIG_ADMIT_SHORT=false` + `HELM_CONTIG_FAIL_BACKOFF_S=0` is v2.26 exactly.
- **Config out of <old-home> (INFRA-464, v2.25, 20261019):** every HELM config file
  (`helm.conf`, `helm-routes.yaml`, `helm-priorities.yaml`, `helm-apps.yaml`,
  `helm-model-prices.yaml`, `helm-state.json`, `agent-flags.yaml`) now resolves through
  `lib/config_paths.py`: per-file env var > `$HELM_CONFIG_DIR/<name>` (default
  `/srv/helm/config`) > a one-release, counted and warned fallback to `<old-home>/<name>`
  (removed after 2.25). `/isolation` shows `config_dir` and `config_legacy_paths` (must be
  `[]` once the move kit has run). `PRESI_BOT_TOKEN` leaves `helm.conf` for
  `<secrets-dir>/helm-proxy.env` as `HELM_PRESI_BOT_TOKEN`. `census-helm-apps-sync`
  writes one file; `helm-priorities-sync` takes `--live /srv/helm/config/helm-priorities.yaml`.
- **Nightly digest: read-only monitor DB fails visibly, route volume read from route.jsonl (HELM-258, version stays 2.24, 20261018):**
  the 20261018 22:00 digest posted a `sqlite3.OperationalError: attempt to write a readonly database` traceback
  and "Route volume (24h): helm.log missing". Two defects: (1) `/srv/helm/data/helm_monitoring.sqlite3` is
  `<operator>:<service-group> 0646`, and the digest/proxy run as `<service-user>`, who is in `<service-group>` and so gets the group bits
  (`r--`); `get_today_state()` INSERTed a new-day row on a status read and died. (2) `helm-digest.sh` set
  `HELM_LOG` without `export`, so its inline python always fell back to `/tmp/helm.log` (gone since
  HELM-106), and counted only `event == "route"` (the `/route` endpoint; `legacy_route` and `embed` are the
  bulk). Fix: `repository.get_today_state(create=False)` for read surfaces, `repository.db_write_check()`
  (zero-row `UPDATE … WHERE 0` probe; `BEGIN IMMEDIATE` passes on a read-only WAL file), `/helm` status
  appends `MONITOR DB NOT WRITABLE` with user/uid/path/error, new `helm_monitor/route_volume.py` reads
  `route.jsonl` + `.1` with the proxy's `_LIVE_EVENT_TYPES` (pinned by test), and the digest posts every
  section it can, sends tracebacks to the journal not TG, and exits 3 when a section is degraded so the unit
  shows failed (five-point fail-open rule). `HELM_DIGEST_DRY_RUN=1` previews the message. The file-mode fix
  itself is a manual sudo step (`chmod 0664 /srv/helm/data/helm_monitoring.sqlite3*`). No change to
  `helm-proxy-v2.py`, no unit change; the timer picks the script up on the next run.
- **Telemetry tests re-synced with the live HELM-142 ingest (HELM-255, telemetry-only, version stays 2.24, 20261018):**
  `5312af0` (2026-09-24) recorded the HELM-142 `telemetry/ingest.py` onto main as a code-only commit; its
  tests stayed on the unmerged branch `fix/helm-142-ingest-rotation`. The pre-HELM-142 test double read the
  LAST `helm.ingest_state` write as the checkpoint, so after `ingest.py` began writing the companion
  `route.jsonl#head_fp` fingerprint row, five `telemetry/tests/test_ingest.py` tests compared a sha256
  fingerprint to a byte count. Fix: `telemetry/tests/test_ingest.py` and `test_ingest_integration.py` are
  taken from that branch (per-key `state` dict, 18 HELM-142 rotation/oversize tests) plus one HELM-255
  regression test pinning that the checkpoint row and the fingerprint row are distinct keys. No code change
  to `ingest.py`, no unit change, no restart.
- **Embed pool gets its own ThermalGate slot scope (HELM-252, v2.24, 20261016 09:50; merged with HELM-250 as 2.24 on 20261018):** when
  `HELM_EMBED_BASE_URL` is set, `_handle_embeddings` acquires its box-wide slot with `backend=<pool label>`
  (`embed`) — the HELM-219 pool-scope mechanism dispatch() already uses for tiny-pool tiers — instead of the
  shared `ollama` scope. `_thermal_backend_labels()` adds the pool label from the conf (the pool is conf-, not
  tier-configured) so `_thermal_update()` configures it; defaults `_BACKEND_LIMIT_DEFAULTS["embed"]` =
  GREEN 4 / YELLOW 4 / ORANGE 2 / RED 0 / UNKNOWN 1, per-zone override `HELM_THERMAL_LIMIT_<ZONE>_EMBED`
  (env or helm.conf, hot-reload). RED stays 0: a memory embed runs on the box-wide RED reserve exactly as
  before (HELM-216). Cause (20261015 23:16-23:42Z): four `LOCAL_EXTRACT` gemma-26B chats (159-430 s each,
  `example-extract` P6) held all 4 GREEN box-wide slots; 63 memory-critical embeds queued behind them in the
  gate (`client_gone where=thermal_gate inflight=4 limit=4`), memory-search p95 reached 24 s, 10 searches
  > 5 s — while `ollama-pool@embed` answered every embed it received in 9-45 ms and every slow embed logged
  `wr_wait_ms 0` (the WaitingRoom was never the queue). The memory reserve is RED-only, so in GREEN a memory
  embed had no slot of its own. The 23:16 memfit admit itself was correct (need 38.7 GB vs MemAvailable 76.7 GB;
  the NVRM OOM line is the GPU-side allocator settling, no evict-all followed). `embed` / `embed_fail` events
  now carry `gate_scope` (`embed`|`ollama`) and `gate_wait_ms` (ThermalGate wait), so this wait is visible.
  No pool configured: byte-identical to v2.22. Tests `tests/test_helm252_embed_gate_scope.py` (21).
- **Real Ollama token counts on route events (HELM-250, v2.23, 20261016 03:33):** `_extract_usage`'s
  ollama branch ignored `eval_count` / `prompt_eval_count` and estimated with tiktoken, which is not installed
  for the unit's interpreter (`/usr/bin/python3`), so every Ollama `route` event logged `tokens_prompt 0 /
  tokens_completion 0 / tokens_estimated true` (346/346 on 20261015) and the same dead counter silently
  switched off `ctx_upgrade`. Now: Ollama's own counts are used (`tokens_estimated false`; a present-but-0
  key is a real count); `tokens_estimator` names the source (`provider` | `tiktoken` | `chars4`); the
  tiktoken-missing fallback estimates `ceil(len/4)` instead of 0, logs `token_estimator_fallback` once per
  process and counts every use (`helm_token_estimator_fallback_total` on `/metrics`) — five-point fail-open
  rule, never a silent 0. `route`, `legacy_route` and `legacy_generate` events add `done_reason` and
  `thinking_chars` (`len(message.thinking)`), the two fields that would have made the 20261015 empty-reply
  class (8,192 tokens of thinking, `done_reason length`, content `''`) a one-line diagnosis; the legacy
  paths meter from the RAW reply before shape translation and `legacy_generate`'s translated reply carries
  the real `done_reason` + `eval_count` instead of a hard-coded `stop`. Thinking tokens count in the
  estimate. Tests `tests/test_helm250_token_counts.py` (26). Verify after deploy:
  `grep '"event": "route"' /var/log/helm/route.jsonl | grep '"provider": "ollama"' | tail -5` shows
  `tokens_completion > 0`, `tokens_estimated false`, `done_reason`. Rollback: restore
  `helm-proxy-v2.py.bak-<deploy-stamp>-HELM-250` (made at deploy), restart.
- **Tier-spec Ollama timeout (HELM-248, v2.22, 20261015 18:08, urgent for the 20261016 13:34 TWF run):**
  the Ollama call timeout is now resolved by `_tier_timeout_s(tier_spec, model)`: tier `timeout_s` →
  `context_window >= 131072` is heavy (`HELM_TIMEOUT_HEAVY_S`, 300) → the legacy model-NAME rules
  (`_lane_timeout`: 131k/35b/qwen3.6/laguna/coder-next/nemotron → 300, else 120), so every tier without
  either key keeps exactly its old timeout. Defect class: name-substring lane selection — `LOCAL_EXTRACT`
  (gemma-4-26B, 131k) matched no hint → 120 s; with HELM-240 passing `max_tokens 8192`, the 20261015 TWF
  run got 31 × 502 `ollama_unreachable: timed out` at exactly 120 s and lost 24/30 threads. `LOCAL_EXTRACT`
  now carries `timeout_s: 900` (= TWF client `TWF_HELM_TIMEOUT_MS`). Route events log `ollama_timeout_s`;
  a timed-out warm call returns 502 with `error_id: HELM-OLLAMA-CALL-TIMEOUT`, `timeout_s`, `elapsed_s`
  (event `ollama_call_timeout`). Tests `tests/test_helm248_tier_timeout.py`. Rollback: restore
  `helm-proxy-v2.py.bak-20261015-1757-HELM-248` + `config/helm-routes.yaml.bak-20261015-helm248-pre` to
  `<old-home>/helm-routes.yaml`, restart.
- **LOCAL_EXTRACT tier + `helm/extract` (HELM-242, v2.19, 20261014 21:50):** new tier
  `LOCAL_EXTRACT` = `hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:Q8_0` (28 GB, ctx 131072, tier3 on-demand, not
  pinned), new classification `extraction` (local only), new semantic name `helm/extract`, and one
  `agent_overrides` entry: `example-extract` (crawler money-signal extraction, crawler
  `twf/extract.py`, still sends `task_type: synthesis`) now resolves `synthesis -> LOCAL_EXTRACT`. Every other
  synthesis caller and `helm/large` stay on `LOCAL_HEAVY` (Qwen3.6 35b) until gemma passes the standard
  general/review/coder benches. Evidence: Reddit bake-off, 134 threads, 3 blind graders — quality 514 vs 449,
  invalid signals 6 vs 26, failures 3 vs 7.
  Config only, hot-reloaded (`GET /reload`); no code change; crawler unchanged. Rollback = restore
  `config/helm-routes.yaml.bak-20261014-helm242-pre` to `<old-home>/helm-routes.yaml` + `/reload`.
- **Embed pool ON + HELM-235 (MEMSYS2-264, v2.18, 20261014 00:50):** `HELM_EMBED_BASE_URL=http://127.0.0.1:11536`
  is set in helm.conf, so every `/v1/embeddings` + `/api/embed` call lands on `ollama-pool@embed` (enabled); the
  three memory embedders are resident there and no longer on :11434. Tiers `LOCAL_MID`/`LOCAL_LIGHT`/`LOCAL_TINY`/
  `LOCAL_OCR_PRIMARY` now carry `base_url :11535` + `backend: tiny` like `LOCAL_UNFILTERED_FAST`, so the second
  copy of `huihui-e2b-16k` never loads on the global Ollama (its failed loads were what triggered the evict-all that
  cold-reloaded the embedders mid-search). Config only, hot-reloaded; no code change.
- **Test suite bounded (HELM-217 part 3, v2.17):** `python3 -m pytest tests` completes in ~100 s
  (was a >600 s hang). `tests/conftest.py` caps every test at 60 s by SIGALRM (`HELM_TEST_TIMEOUT_S`,
  `@pytest.mark.timeout`); the nine thermal tests that waited on a timeout HELM-195c ignores now use
  `alive=`; three tests of switched-off HELM-195c paths are named skips. Report kept by the maintainers (not shipped).
- **Embedding pool (HELM-231, v2.16):** `/v1/embeddings` and `/api/embed` forward to a dedicated
  Ollama process (`ollama-pool@embed`, `deploy/ollama-pools/pool-embed.env`, :11536) when
  `HELM_EMBED_BASE_URL` is set in helm.conf (hot-reload; loopback only; unset = global Ollama,
  byte-identical). Nothing else is routed there, so no load can fail and trigger Ollama's
  evict-all-for-OOM retry against the pinned memory embedder (142 evict-alls in 24 h on
  20261010-11 drove 128/132 slow memory-search searches). Embed events carry `backend` (`embed`/`ollama`).
- **Memory-fit admission (HELM-229, v2.15):** HELM, not the caller, decides whether a cold
  local model load fits. After the thermal slot + WaitingRoom admit a global-Ollama chat,
  `_memfit_admit` checks `/api/ps`: resident → admit; else need = size (`/api/tags`) ×
  (1 + `HELM_MEMFIT_OVERHEAD_PCT`/100) + `HELM_MEMFIT_RESERVE_GB` against `MemAvailable`.
  Fits → admit (cold). Does not fit → unload (keep_alive:0, largest first, only as many as
  needed) idle resident models whose recent users' priority is ≤ the requester's, wait
  bounded (`HELM_MEMFIT_EVICT_WAIT_S`) for `/api/ps` + `MemAvailable` to confirm, then admit;
  otherwise **503 `HELM_MEMFIT_DEFER` + Retry-After** (`HELM_MEMFIT_RETRY_AFTER_S`, 60 s) naming
  the shortfall and the blocking models — never a 910 s hang into `502 ollama_unreachable`.
  Never evicted: `*embed*`, `residency.tier1_always_warm`, `HELM_MEMFIT_PROTECTED_MODELS`.
  Memory-critical callers (`_is_memory_critical_caller`) bypass the gate (path unchanged).
  A cold load that still times out returns `502 ollama_load_timeout`
  (`HELM-OLLAMA-LOAD-TIMEOUT`), counted. Gate faults admit as before but are logged
  (`memfit_fault`), counted and shown on `/v1/pressure` `memfit`. Kill switch
  `HELM_MEMFIT_ENABLED=false` (helm.conf + `/reload`). Defaults: `_MEMFIT_DEFAULTS` in the
  proxy. Tests: `tests/test_helm229_memfit.py`.
- **Memory OOM set (HELM-292, v2.31, 20261029)** — after the 20261029 16:01 OOM reboot
  (memfit admitted a gemma4-31b load on MemAvailable 40.9 GB with swap 45 MiB free; the load took
  29–38 GiB; the kernel killed 16 small services and never a runner):
  1. **Memfit gates (fix 1).** need = size × (1+overhead) + **KV estimate** + reserve, reserve
     **6 → 10 GiB**. KV from `/api/show` geometry (layers × kv_heads × (k+v) × 2 B × ctx total,
     ÷ `full_attention_interval` for hybrids) when readable, else min(60 % × size, 12 GiB).
     Before the fit test, hard gates defer a COLD load outright (never a resident one):
     `swap_low` (SwapFree < 1 GiB and MemAvailable − need < 5 GiB), `psi_high`
     (`/proc/pressure/memory` some avg10 ≥ 20 % or full avg10 ≥ 5 %), `relief_hold` (3b active,
     model ≥ 8 GiB), `layer_budget` (`HELM_MEMFIT_LAYER_BUDGET_GB`, default
     `tiny=12,embed=20`; the main layer stays under eviction). **Pool and channel loads are gated too** (dispatch for pool
     tiers, the embed handler for a cold embedder on the instance it will use). A refusal is
     `503 HELM_MEMFIT_DEFER` with `error_id HELM-MEMFIT-DEFER`, `gate`, `gates`, `layer`,
     `kv_gb`, `swap_free_gb`, `psi_*`, `layer_budget_gb` and Retry-After; counted per gate
     (`/v1/pressure` `memfit.defer_by_gate`). All thresholds in `_MEMFIT_DEFAULTS`, hot-reloadable.
  2. **Harrier keep-alive (fix 2).** `channels.models[<model>].keep_alive` (Harrier `30m`) is sent
     on every forwarded call, so the four jobs app channel runners (~10.6 GiB) leave memory when
     idle; qwen3-embedding stays pinned by helm-warm-pin. The deploy script warms at 30m, not -1.
  3. **Record and show (3a).** The 1 Hz sampler tick records SwapFree, memory PSI, Shmem and
     **GPU-held memory by remainder** (nvidia-smi says N/A on GB10) — `/v1/pressure` `memstat`,
     `/thermal-history` points, the read-only thermal collector (`thermal_*.json` fields 7–10) and
     the status page's existing THERMAL / GPU chart in **bright magenta** (solid = swap free,
     dashed = PSI, dotted light = Shmem, solid light = GPU-held). No alerting.
  4. **Automatic relief (3b).** On the same tick: when SwapFree < 1 GiB and (PSI some ≥ 10 % or
     MemAvailable < 8 GiB) for 20 s, HELM unloads one idle, unprotected resident model per 30 s
     (largest, then longest idle; global Ollama, embed pool and channels; **never the tiny pool,
     never `*embed*`, never a model with in-flight requests**), holds large cold loads until
     SwapFree ≥ 3 GiB and PSI < 5 % for 60 s, logs `memrelief_unload` with the measured values,
     counts, and shows state on `/v1/pressure` and `/rationale` (`memrelief`). Telegram FYI
     `HELM_MEMRELIEF_TELEGRAM` default false. Kill switch `HELM_MEMRELIEF_ENABLED=false`.
  5. **v2.32 relief fixes (review FN-1, FN-2, 20261029).** The hold also ends when PSI some
     < 5 % and MemAvailable ≥ 16 GiB for 60 s (`HELM_MEMRELIEF_EXIT_MEMAVAIL_GB`), because swap
     stays full for days after pressure ends; and it ends after 900 s of continuous calm (danger restarts that clock; review FN-A)
     (`HELM_MEMRELIEF_HOLD_MAX_S`, logged `memrelief_hold_timeout`, counted
     `memrelief.hold_timeouts_total`, `releases_by_reason`). Relief now runs on its own daemon
     thread `helm-memrelief` every `HELM_MEMRELIEF_INTERVAL_S` (1 s), not inside the thermal
     sampler, so a slow Ollama cannot stall thermal sampling and relief works with
     `HELM_THERMAL_SAMPLE_EVENT_ENABLED=false`; thread health on `/v1/pressure`
     `memrelief.loop` (alive, last tick, last result, errors, last error).
     HELM-302: switching `HELM_MEMRELIEF_ENABLED` off during a hold clears the hold on the next
     tick (`memrelief_hold_cleared_disabled`, counted as release reason `disabled`).
  6. **v2.33 residency reconciler (HELM-307, 20261030).** Thread `helm-residency`, every
     `HELM_RESIDENCY_INTERVAL_S` (60 s), reads `/api/ps` on every instance (main, embed pool,
     channels, tiny pool) plus `nvidia-smi` and unloads (`keep_alive:0` on that instance) any
     resident model that is not always-warm (`tier1_always_warm` + `HELM_MEMFIT_PROTECTED_MODELS`, roster not name), not on the tiny
     lane, not in flight, and idle past its budget (`HELM_RESIDENCY_IDLE_S` per layer,
     `HELM_RESIDENCY_IDLE_OVERRIDE_S` per model). **Dry-run by default**
     (`HELM_RESIDENCY_ENFORCE=false` logs `residency_would_unload`); flip + `/reload` to enforce.
     Skips while memrelief holds or acted within `HELM_RESIDENCY_RELIEF_GRACE_S`. Foreign GPU
     processes (`HELM_RESIDENCY_KNOWN_GPU_PROCS`) are reported, never killed. Error ids
     `HELM-RESIDENCY-UNLOAD`, `-FOREIGN-GPU`, `-LOOP`, `-CONFIG`; state on `/v1/pressure`
     `residency`. Kill switch `HELM_RESIDENCY_ENABLED=false`. Per-model keep-alive: routes
     `residency.on_demand_keep_alive` (`default`, `models`) is sent on every main-instance chat
     (`_residency_keep_alive`); a caller keep_alive wins. HELM-294: the geometry KV estimate is
     capped at 4x the weights (was 1x). Tests: `tests/test_helm307_residency.py`.
  Tests: `tests/test_helm292_memfit_swap_gate.py`.
- Isolation mode (TRAFFIC / BENCHMARKING=`TESTING` / OFF) is now shown live on
  `manage.html` (:9456) — CLI to switch it: `docs/reference/20260908_ISOLATION_MODES.md`; full reference:
  `docs/HELM-ISOLATION.md`.

## Lounges, deadlines, checked bags (v3.0, Release 2)

Spec: Release 2 brief (kept by the maintainers, not shipped). Errors: `docs/ERROR_CATALOG.md`.
Flags: `config/helm.conf.example` (env > helm.conf > default; all hot by `GET /reload` except `HELM_LOUNGE_PG_URL`).

**Vocabulary.** Passenger = one request. Lounge = the passengers of one priority P1..P7, box-wide. Channel = a free
slot on the target model (see Channels above). Boarding = the request is forwarded to Ollama. Strict priority across
lounges, per-model boarding second. A request whose memfit/contig check says "not now" is **held** in the lounge
(it keeps its place, holds no gate slot) instead of getting an immediate 503.

**Live passenger states** (every existing caller): `arrived -> queued -> boarded -> served`; `queued <-> held`
(memfit defer / contig loader busy; both slots released); `left(client_gone)` = 499 as before; `left(deadline)` =
504 `HELM_DEADLINE`; `lost` = HELM restarted (row only, the caller retries).
**Checked-bag states:** `submitted -> queued -> boarded -> served -> collected`; `queued <-> held`; `cancelled`
(before boarded); `expired` (own `deadline_s` passed); restart while queued/held/boarded = back to `queued`,
`attempts + 1`; `attempts > HELM_BAGS_MAX_ATTEMPTS` (3) = `parked` (`left_reason max_attempts`); `retries >=
HELM_BAGS_MAX_RETRIES` (30) retry outcomes = `parked` (`left_reason max_retries`); `callback_sent | callback_failed` after `served`
(a failed callback keeps the bag `served`; polling works).

**Gate order** for a non-memory passenger (memory-roster callers skip 5 and 6, as before):
1. isolation gate (terminal 503) - 2. deadline check - 3. ThermalGate (box-wide, ranked memory > priority > arrival)
- 4. WaitingRoom per `model@backend` (cap = channels) - 5. memfit - 6. contig - 7. boarded: forward, release both
slots in `finally`. A defer at 5/6 on the last local tier releases the slots and holds; the **ordered hold pass**
(thread `helm-lounge-hold`, tick `HELM_LOUNGE_HOLD_TICK_S`) wakes held passengers in `(priority, arrival)` order and
claims memory in that order. A held passenger keeps its original arrival seqs; new arrivals do not overtake it on the
cold path. A passenger the pass releases keeps its claim (state `released`, newcomers on the layer still yield to it)
until its re-entry memfit returns, at most `HELM_LOUNGE_HOLD_RELEASE_GRACE_S` (60 s); `/v1/pressure`
`lounges.hold.held.released_claims` counts them.

**Deadlines.** Precedence: header `X-HELM-Deadline-S` > body `deadline_s` > default `HELM_LOUNGE_DEFAULT_DEADLINE_S`
(900 s), values 1..86400. **Memory callers have no default deadline** (`HELM_LOUNGE_MEMORY_DEADLINE_S=0`); they honour
only an explicit one. The default bounds the **wait** only; only an explicit deadline also bounds the Ollama call
(`where: ollama_call`). A hold under the default deadline ends after `HELM_LOUNGE_HOLD_IMPLICIT_MAX_S` (120 s) with
today's `503 HELM_MEMFIT_DEFER` plus `held_ms`, so callers that honour 503 + Retry-After keep their contract. 504
`HELM_DEADLINE` is terminal (no fallback tier), nothing ran, and the slot is released.

**Invariants (each has a test):** I1 box-wide priority first; I2 per-model rule second; I3 a held passenger holds no
slot; I4 memory callers never enter the hold registry; I5 arrival order survives a hold; I6 strict memory priority
only with `HELM_LOUNGE_HOLD_STRICT=true`; I7 hold wake signals (memfit admit, unload, relief release, contig load
done, `/reload`, tick); I8 P7 bags board only on an idle ThermalGate, at most `HELM_BAGS_P7_IDLE_CONCURRENCY` at a time;
I9 the hold exists only in `dispatch()` (embeds get deadline and counts, not holds); I10 the residency reconciler never
unloads a model passengers are waiting for (`cls: waiting, action: keep, reason: passengers N`).

**Checked-bag API** (same listener, network-membership auth, JSON; `agent_id` **required**: 400 `HELM_BAG_NO_AGENT_ID`;
bodies are the `/route` body shape). Needs **both** `HELM_BAGS_ENABLED=true` and `HELM_LOUNGE_DB_ENABLED=true`, else 503
`HELM_BAGS_DISABLED` (`reason: flag_off | db_off`). Both ship **false**.

| Method + path | Body / query | Returns |
|---|---|---|
| `POST /v1/bags` | `/route` body + `callback_url?` `deadline_s?` `idempotency_key?` | 202 `{ticket, state, lounge, position_in_lounge, poll_url, helm_version}` (`durability: "spool"` if Postgres was down); 409 on a reused `idempotency_key` with the existing ticket; 503 `HELM_LOUNGE_DB_DOWN` only if neither Postgres nor the spool could take the row |
| `GET /v1/bags/<ticket>` | `?wait_s=0..60` (long poll) | 200 `{ticket, state, lounge, arrived_at, boarded_at, served_at, attempts, response_status, response?, error?}`; 404 unknown |
| `POST /v1/bags/<ticket>/collect` | none | 200 as GET with `response`, marks `collected` (repeat collects are idempotent); 409 if not `served` |
| `DELETE /v1/bags/<ticket>` | none | 200 `{state: "cancelled"}` while `queued` or `held`; 409 once `boarded` or finished |
| `GET /v1/lounges` | none | per lounge: depth, held, oldest wait, top agents, models, unattributed, bags; plus `db {...}` |

- **At-least-once.** A restart while a bag is `boarded` re-runs it. A caller that cannot tolerate a repeat sends an
  `idempotency_key` (unique per `agent_id`; a reuse returns 409 with the existing ticket) and dedupes on the ticket.
- **`served` means HELM answered the chain**, not that the model succeeded: read `response_status`. A 2xx or 4xx is
  stored (4xx as `error`); a 504 from the bag's own deadline is `expired`. Retryable outcomes (503 isolation, memfit
  or contig defer, 429/5xx without a deadline) put the bag back to `queued` with `not_before = now + 60 s`
  (`bag_retry_total{reason}`). Each retry outcome counts `retries` (shown on GET); at `HELM_BAGS_MAX_RETRIES` (30)
  the bag parks (`left_reason max_retries`, log `bag_parked` HELM-BAG-PARKED), so a permanent 503 (`lane_blocked`,
  forced model unavailable, price cap, cloud escape) stops after ~30 min instead of retrying forever. The count is in
  memory: a restart resets it (the restart path has its own `attempts` cap).
- **Poll-only by default.** `callback_url` is refused (400 `HELM_BAG_CALLBACK_REFUSED`) unless `HELM_BAGS_CALLBACK_ALLOW`
  lists its exact `host:port`. HELM's own port and every Ollama port are refused even if listed. The host is resolved
  once and connected by IP (link-local, multicast, unspecified, reserved refused), no redirects are followed, 10 s timeout.
  **Callback schedule:** one send at once, then retries after 10, 30 and 90 s (4 sends); the body is
  `{ticket, state, response_status}` plus `response`, never the request.
- Execution is the same `_route_core` as `/route` (cloud gate, isolation, memfit, contig, priority identical); a bag
  waits in the ordinary gates by rank. Boarding: dispatcher `helm-bag-dispatch`, one thread per bag, at most
  `HELM_BAGS_MAX_INFLIGHT` (32).

**Postgres half** (`helm.lounge_passengers`, `lounge_boots`, `lounge_minutes`; migration `sql/003_lounge*.sql`, role
`helm_lounge`). OFF at the 3.0 restart; flip `HELM_LOUNGE_DB_ENABLED=true` by `/reload` at least 24 h later. The
request path only does `put_nowait`; a full queue drops live rows (counted), never bags. Postgres down: ops go to the
spool (`/var/log/helm/lounge-spool.jsonl`, mode 0600) and replay in order; on the first connection per process: replay,
boot row, restart recovery (once). `HELM_LOUNGE_PG_URL` is **process environment only**, set in
`<secrets-dir>/helm-proxy.env`; `psycopg2` (<service-user> user site) is imported lazily on first enable. Status:
`/v1/pressure.lounge_db`.

**Kill switches** (each by editing `helm.conf` + `GET /reload`, no deploy): `HELM_LOUNGE_MEMFIT_HOLD_ENABLED=false`
(today's immediate 503), `HELM_MEMFIT_LAYER_SUM_INSTANCES=false` (v2.33 per-instance budget),
`HELM_CHANNELS_CHAT_ENABLED=false`, `HELM_THERMAL_GREEN_LOW_PRIO_LIMIT=` (empty), `HELM_LOUNGE_DB_ENABLED=false`,
`HELM_BAGS_ENABLED=false`, `HELM_LOUNGE_ENABLED=false` (no lounge states or deadlines at all).

**Flags (defaults at the 3.0 restart):**

| Flag | Default | Meaning |
|---|---|---|
| `HELM_CHANNELS_CHAT_ENABLED` | `true` | chat tiers honour `channels:` |
| `HELM_MEMFIT_LAYER_SUM_INSTANCES` | `true` | HELM-295 layer-sum budget across instances |
| `HELM_NUM_CTX_PIN` | `false` | HELM-288 pin `num_ctx` on main tiers |
| `HELM_THERMAL_GREEN_LOW_PRIO_LIMIT` | `3` | P5-P7 take at most 3 of 4 main slots in GREEN; empty = off |
| `HELM_LOUNGE_ENABLED` | `true` | deadlines, lounge states, `/v1/lounges` |
| `HELM_LOUNGE_DEFAULT_DEADLINE_S` / `_MEMORY_DEADLINE_S` | `900` / `0` | default wait bound; memory callers none |
| `HELM_LOUNGE_MEMFIT_HOLD_ENABLED` | `true` | hold instead of 503 on memfit/contig defer |
| `HELM_LOUNGE_HOLD_IMPLICIT_MAX_S` / `_HOLD_STRICT` / `_HOLD_TICK_S` / `_HOLD_UNATTAINABLE_ALARM_S` | `120` / `false` / `5` / `600` | hold tuning |
| `HELM_LOUNGE_HOLD_RELEASE_GRACE_S` | `60` | a released passenger's memory claim lasts until its re-entry memfit, at most this long |
| `HELM_LOUNGE_DB_ENABLED` | **`false`** | writer thread + table |
| `HELM_LOUNGE_SPOOL_PATH` / `_SPOOL_MAX_MB` / `_QUEUE_MAX` / `_BATCH_MS` | `/var/log/helm/lounge-spool.jsonl` / 256 / 20000 / 200 | writer |
| `HELM_LOUNGE_RETENTION_DAYS` / `HELM_BAGS_RETENTION_DAYS` | 90 / 30 | row retention |
| `HELM_BAGS_ENABLED` | **`false`** | bag endpoints (also needs the DB flag) |
| `HELM_BAGS_MAX_INFLIGHT` / `_MAX_ATTEMPTS` / `_P7_IDLE_ONLY` / `_P7_IDLE_CONCURRENCY` | 32 / 3 / `true` / 1 | bag boarding |
| `HELM_BAGS_MAX_RETRIES` | 30 | retry outcomes before a bag parks (`left_reason max_retries`); in-memory, a restart resets it |
| `HELM_BAGS_CALLBACK_ALLOW` | `""` | exact `host:port` list; empty = poll only |

**Telemetry.** Every route/embed event carries `lounge`, `passenger_kind`, `gate_scope`, `gate_wait_ms`, `hold_ms`,
`hold_reason`, `lounge_wait_ms`, `deadline_s`, `deadline_source`, `boarded_at`, `ticket` (bags), `channel`, `channels`,
`channel_kind`. New events: `lounge_left`, `lounge_hold`, `lounge_hold_end`, `lounge_hold_unattainable`,
`lounge_hold_thread_dead`, `lounge_restart_recovery`, `lounge_db_down`, `lounge_db_up`, `lounge_queue_dropped`,
`lounge_db_import_failed`, `bag_*`. Live status: `/v1/pressure` keys `lounges`, `lounge_db`, `identity`, `channels`.

**Tests and deploy.** Lounge/bag tests: `tests/test_lounge_*.py`, `tests/test_bags.py`. The Postgres round trip is a
rolled-back transaction, skipped unless a DSN is given (controller step C-1; the DSN is never printed):
```bash
cd <checkout> && set -a && . <secrets-dir>/helm.env && set +a
HELM_LOUNGE_TEST_PG_URL="$HELM_TELEMETRY_DSN" python3 -m pytest -q tests/test_lounge_db_integration.py
```
Deploy and verify scripts for this release are change kits kept in the private repo; they are not part of the public tree.
Check 1 (the temporary `HELM_MEMFIT_RESERVE_GB=200` squeeze, which blocks every non-memory cold load for ~150 s) is
**opt-in**: run the verify script with `--intrusive` (deploy: `--intrusive-verify`) once, in an idle gap (precheck's
`running == 0`), and record the run in the runbook. Without it blocker 1 is "not proven" (exit 2). A squeeze left
behind by a killed run is stripped at the next verify start (self-heal + `/reload`). Readiness after the restart is
`/v1/pressure` 200 and `/v1/lounges` 200 (404 on 2.33) plus `VERSION` equal to the release being deployed (this was the 3.0 restart check; `VERSION` is 4.0 in this release).

## Search-only endpoint `POST /v1/search` (v3.3, HELM-207 / HELM-322)
MiniMax web search results **without** an M3 chat completion, behind HELM's outbound confirmation. Package
`lib/helm_search/` (no network code; the proxy injects `_json_post_bearer`); config = the `search:` block of
`helm-routes.yaml`, hot via `/reload`. Design notes kept by the maintainers (not shipped).

| Item | Rule |
|---|---|
| Request | `{q, agent_id, priority?, n? (1..n_max=10, default 8), verify? ("full" \| "outbound_only"), lang?, provider? ("auto"), task_id?}`; `n > n_max` is 400 `field=n`, never a silent cut |
| Modes | `search.enabled` + `mode`: `off` (403 `flag_off`, zero provider calls) -> `guard_only` (B0 verdict, no provider call) -> `canary` (only `canary_agents`) -> `open`. **HELM-343 (v3.4): B1 (`guard.model_a`, helm/small) and B2 (`guard.model_b`, helm/large, adversarial prompt) run in-process through `/route` as `helm-search-guard` at max(caller priority, `priority_cap`) with a `timeout_s` deadline; any guard that cannot run refuses `guard_unavailable` (fail closed). `guard_only` returns the B0+B1+B2 verdict with zero provider calls.** |
| Floor | memory callers, embedders, `never_cloud` requests, local-only (`spark_only_mode`), panic gate, isolation OFF -> 403 at stage A; nothing reaches `api.minimax.cn` except through this pipeline or the chat lane |
| 200 | `results[]` (`rank,title,link,snippet,date,source_engine,tag`), `search_status` `ok`\|`ok_empty`, `raw_count`, `region: "CN"`, `disclaimer` (HELM's provenance notice; `disclaimer:` in the routes file, default in `lib/helm_search/providers/minimax.py`), `provider_hints_applied: []`, `verification.inbound.status` (`skipped_by_caller` for `outbound_only`, else `not_built`); every row `tag: unverified` until HELM-344 |
| Failure shapes | 403 refused (did not leave the box) · 429 `search_rate_limited` + `retry_after_s` (MiniMax quota; HELM never retries) · 502 `search_failed` · 504 `search_timeout{stage}` · 499 client gone · 503 unavailable · 500 internal. Full table: `docs/ERROR_CATALOG.md` |
| Logs | `route.jsonl` events `search_request`, `search_refused`, `search_provider_call` (`raw_count`, `upstream_status`, `cwr_wait_ms`), `search_timeout`: `query_sha12` only, never query text. Refused-query audit (local, 0600, 14 d) masks secret/PII matches |
| Quota | none in HELM, by design (no cap); MiniMax's own 429 is surfaced as the 429 shape |
| Client | `helm_client.search()` (helm_client 1.2.0) returns a `SearchResponse` with `status` in `ok, ok_empty, refused, rate_limited, failed, timeout` |

## helm/cloud fallback policy (v3.5, HELM-357)
An explicit cloud lane (`model: helm/cloud`) with `web_search: true` answers from MiniMax only; when MiniMax fails HELM
returns the failure at once and runs no local model (the local tiers have no web search, and every caller discarded
their answer). Decision order in `_cloud_fallback_mode`:

| Step | Condition | Mode / `cloud_fallback_source` |
|---|---|---|
| 1 | lane is `live_auto` | `local` / `live_lane` (never cloud-only) |
| 2 | caller sent `cloud_fallback: "none"` or `"local"` | that value / `caller` |
| 3 | kill switch `HELM_CLOUD_WEB_SEARCH_NO_FALLBACK=false` (env > helm.conf) | `local` / `kill_switch` (a caller's explicit `cloud_fallback` in step 2 still wins) |
| 4 | `web_search` is exactly `true` | `none` / `web_search_rule` |
| 5 | otherwise | `local` / `default` (today's chain) |

Failure body: `{error: "cloud_not_served", reason, tier, provider, lane, fallback: "none", fallback_source,
upstream_error, upstream_status, detail, task_id, hint}`; reason -> HTTP: `thinking_exhausted` 502, `rate_limited` 429
(`retry_after_s`), `timeout` 504, `overloaded` 503, `upstream_error` 502, `provider_unreachable` 502. A missing provider key
stays 503 `cloud_refused`. Logs: `cloud_fallback_disabled`, `cloud_not_served`; counter `cloud_not_served_by_reason`.
Catalog: `docs/ERROR_CATALOG.md` HELM-CLOUD-NOT-SERVED.

### MiniMax Token Plan quota breaker (v3.8, HELM-361; `HELM_CLOUD_QUOTA_MODE`, default `off`)
`lib/helm_cloud_quota.py` sits in `_call_minimax` after the key check and before the cloud WaitingRoom and the search
POST. A Token Plan 429 (`rate_limit_error` + "Token Plan" / "(2056)" / "用量上限") is reason `quota_exhausted`; three in a
row open the breaker, which refuses at once with 503 `cloud_not_served` / `error_id HELM-CLOUD-QUOTA` / `status deferred`
/ `Retry-After` (upstream hint > learned window end > next UTC hour + 30 s, clamped 15..3600 s), sends nothing upstream and
holds no slot; one probe per estimated reset, then every 300 s; closed on the first served call. Modes: `off` (3.7
byte-identical) | `shadow` (decide + `cloud_quota_shadow`, forward as today, reason stays `rate_limited`) | `breaker` |
`pace` (P5/P6 shed first, 20 % reserve for priority <= 4, released at 80 % of the window). Keys and defaults:
`config/helm.conf.example` v3.8 block (all hot via `/reload`). Visibility: `/v1/pressure.cloud_quota`; route.jsonl
`cloud_quota_state` / `cloud_quota_refused` / `cloud_quota_shadow` / `cloud_quota_fault`. Rollback: `HELM_CLOUD_QUOTA_MODE=off`
+ `/reload`. Catalog: HELM-CLOUD-QUOTA.

## Layout
| Path | What |
|---|---|
| `helm-proxy-v2.py` | the live 5,611-line router (v2) |
| `lib/` | `forced_model.py`, `outbound_gate.py` (imported via sys.path) |
| `helm_monitor/` | OpenRouter spend metering / status subsystem |
| `config/` | snapshots of the 8 operational config files — SEE WARNING BELOW |
| `systemd/` | `helm-proxy.service` + `.d/` drop-ins (`bridge.conf`, `helm72-ordering.conf`), warm/digest units |
| `scripts/` | `helm-warm.sh`, `helm-digest.sh`, `bin/waitingroom-*` |
| `tests/` | `test_helm_*.py` + helm_monitor tests |
| `docs/` | ERROR_CATALOG.md (v3.0 error ids), HELM-RESIDENCY.md, HELM-FORCED-MODEL.md |
| `sql/`, `data/` | helm_monitor schema; `sql/003_lounge*.sql` lounge tables + role (v3.0); live sqlite (data/ is gitignored) |
| `telemetry/` | satellite absorbed 20260828: `ingest.py` (route.jsonl → Postgres `helm.*`, every 60s), `residency_poll.py` (every 2m), `helm_priorities_sync.py` + overlay (HELM-90 census→`helm-priorities.yaml`, timer currently disabled) |
| `attrib/` | satellite absorbed 20260828: `helm_attrib.py` HELM-74 call-attribution observer (`helm-attrib.service`, currently disabled/stopped by design); runtime `attrib.db`/`logs/` live here, gitignored |
| `status/` | satellite absorbed 20260828: static dashboard (`index.html`, `manage.html`) served by Caddy `:9456`, plus `null_events.py` NULL-priority monitor (`helm-null-events.timer`, every 60s); HELM 3.7 adds `outbound_snapshot.py` + `outbound-panel.js` (Outbound/OLB card on both pages; `helm-outbound-snapshot.timer`, 30 s; flag `HELM_OUTBOUND_PANEL_ENABLED` off; DSN env `HELM_OUTBOUND_RO_DSN`; SQL in `sql/004_outbound_*`) |

## Config location
Config lives in `HELM_CONFIG_DIR` (installer default `<prefix>/config`; resolution order in `lib/config_paths.py`). `config/*.example` are the shipped templates; the running files are untracked and gitignored. `config/helm.conf` can hold `PRESI_BOT_TOKEN`, so it is never committed.
**v3.2 (HELM-263):** `config/helm-priorities.yaml` (generated by `telemetry/helm_priorities_sync.py`),
`config/helm-apps.yaml` (generated by `census-helm-apps-sync.service`) and `config/helm-state.json` (forced-model
runtime state) are **untracked and gitignored**; the repo carries `config/*.example` templates only. They are
resolved by path (`lib/config_paths.py`), never through git, so a merge no longer touches the live copies.
**Thermal zones v4 (v2.4, HELM-178, 20260927; v3 table 86/89/93 superseded):** one box-wide
in-flight limit across every Ollama-bound path, set by the SoC thermal zone (GREEN <87C: 4 · YELLOW >=87
(leave <85): 3, P5-P7 1 · ORANGE >=90 (leave <88, sampled every 1 s): 1, P5-P7 1 · RED >=92.5: 0, leave on
the first sample <90C, no dwell),
a background sampler, and a bounded wait ending in 503 `THERMAL_HOLD`. While ORANGE/RED every sampler tick
emits a `thermal_sample` event with cpu_pct/ram_pct (kill switch `HELM_THERMAL_SAMPLE_EVENT_ENABLED=false`);
`/v1/pressure` carries `gpu_pct` (cached from `_gpu_blocked()`'s nvidia-smi read), `cpu_pct`, `ram_pct` in
every zone for the status-page header badges (`status/index.html`, `manage.html`). Table, rationale and history: the HELM-THERMAL block in `helm-proxy-v2.py`; runbook kept by the maintainers (not shipped). Kill switch
`HELM_THERMAL_GLOBAL_ENABLED=false`. Second local backends call `_thermal_slot_acquire()`/`_release()`.
Secrets: **`<secrets-dir>/helm-proxy.env`** is the ONLY `EnvironmentFile=` of
`helm-proxy.service` since HELM-170 (v1.9, 20260924) — `OPENROUTER_API_KEY`, `HELM_FORCED_MODEL_TOKEN`,
`HELM_BRIDGE_BIND/TOKEN/ALLOW_CIDR`; registry `<secrets-dir>/manifest.yaml` (app: helm). HELM no
longer reads anything under `<old-home>/.openclaw/` (the `.env` fallbacks in `helm-proxy-v2.py` and
`helm_monitor/config.py` were removed). `/srv/helm/.env` (gitignored) is unchanged.

## Consolidated satellite modules (2026-08-28)
`<ops-tree>/helm-telemetry` (git history preserved via subtree, incl. HELM-121),
`<ops-tree>/helm-attrib`, and `<ops-tree>/helm-status` were moved into `telemetry/`,
`attrib/`, `status/`; their systemd units (`helm-telemetry-ingest`, `helm-residency-poll`,
`helm-priorities-sync`, `helm-attrib`, `helm-null-events`) and the Caddy `:9456` static root
now point at `/srv/helm/...`. `<ops-tree>/helm_ops` (TG-lane library) is NOT yet absorbed —
it has live importers in crm/tg_bot and digest; tracked as HELM-123.

## History
Git history before 2026-08-27 was imported from the dated `.bak-*` / `.candidate-*` lineage of
`helm-proxy-v2.py` in `<old-home>` (HELM's only prior version history). The complete pre-extraction
archive (all baks, config baks, units) is kept offline by the maintainers, sha256-verified.

## License

Copyright 2026 The HELM Authors. Licensed under the Apache License, Version 2.0. See [LICENSE](../LICENSE).
