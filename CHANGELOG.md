# HELM changelog

## 4.2 (20261129) - add-ons follow the install too (HELM-495)

- **Optional add-ons derive their paths** from `lib/config_paths` instead of the reference machine:
  `status/null_events.py`, `status/outbound_snapshot.py`, `attrib/helm_attrib.py`, `scripts/thermal_collector.py`,
  `telemetry/ingest.py`, `telemetry/caller_registry_check.py`, `helm_monitor/route_volume.py`,
  `scripts/helm-warm.sh`, `scripts/helm-digest.sh`. New `config_paths.route_log()` (HELM_LOG, else
  `/var/log/helm/route.jsonl`). On an install at `/srv/helm` every path is unchanged.
- **The fresh-box test proves it:** the proxy now starts as `python3 helm-proxy-v2.py` with no pre-import,
  no `PYTHONPATH` and no per-file path variables, and the test checks from the import log that `lib/` came from
  the temporary install (43 checks).
- **Test clock guard:** `tests/_clock.whole_second_now()` and `tests/test_clock_lint.py`, which fails on a
  fractional `time.monotonic()` base used for exact window arithmetic (the HELM-430/HELM-494 flake) unless the
  line is marked `# real-clock`.
- The installer's foreground start command no longer sets `PYTHONPATH`; `helm.conf.example` header names
  `$HELM_CONFIG_DIR`.

## 4.1 (20261129) - paths follow the install (HELM-494)

Follow-ups from the 4.0 release review.

- **The proxy imports from its own directory.** Both `sys.path.insert(0, "/srv/helm")` lines are gone; the directory
  of `helm-proxy-v2.py` goes first on `sys.path`. Another HELM checkout at `/srv/helm` can no longer shadow `lib/`
  or `helm_monitor/`.
- **Defaults derive from the install, not the reference machine.** The config directory default is `config/` beside
  the proxy; isolation state is `$HELM_CONFIG_DIR/helm-isolation.json`; the Claude Code job dir, cloud approvals and
  the `helm_monitor` database and `.env` go under the install directory. Thermal incidents, the lounge spool, the
  Ollama incident log and the search refused-query audit go in the directory of `HELM_LOG` (`/var/log/helm` when it
  is unset). The search denylist follows `HELM_CONFIG_DIR`. On a box installed at `/srv/helm` with
  `HELM_LOG=/var/log/helm/route.jsonl` every path is unchanged. New `lib/config_paths.log_dir()`.
- The systemd unit template also sets `HELM_DB_PATH`.
- Docs: README quick start needs only `HELM_CONFIG_DIR` and `HELM_LOG`, names the real repository URL, says what
  `ops/`, `sql/`, `scripts/` and `deploy/ollama-pools/` are; `SECURITY.md` (private vulnerability reporting);
  a glossary of deployment names in `docs/README.md`; `pyproject.toml` authors and URLs; `module.yaml` labelled as
  the reference deployment's registry manifest; INSTALL section 6 lists every variable the unit sets.
- Tests: the memory-relief tests use a whole-second base time (as HELM-430). With a fractional `t0`,
  `(t0+21)-(t0+1)` can be 19.999... and miss the 20 s sustain; GitHub runners (small clock values) hit it about
  2.4% of the time.

## 4.0 (20261129) - first public release

Highlights for a new reader:

- **Installable on a fresh box:** `deploy/install.sh` (dry-run, user mode without sudo, never overwrites your config,
  never starts a unit) and a manifest-driven `deploy/uninstall.sh` that deletes only what the installer recorded.
- **Templates, not live config:** `config/*.example` ship; your running config lives in `HELM_CONFIG_DIR` and is never
  tracked. Cloud is off in the shipped `helm.conf.example`.
- **Database DDL tracked:** `sql/001`-`006` create every table HELM and its telemetry write (optional; the proxy runs
  without Postgres).
- **Public-safe defaults:** no built-in chat ids, HELM does not restart Ollama unless you turn it on, application
  names moved out of code into config.
- **Docs and CI:** a documentation set for 4.0 (`docs/INDEX.md`), GitHub Actions for tests, install tests, ruff and
  gitleaks.
- **Routing behaviour:** unchanged from 3.8 apart from the items marked as behaviour changes below.

The public repository starts here as a single commit; earlier history stays in the maintainers' development repository.


Packaging and public-release work on top of 3.8 (`origin/main` @ 8158fc7 merged in, Apache-2.0). The proxy and `lib/`
carry only the reviewed public-release hunks listed below (`make equivalence` lists them against the Step-0 merge commit
37ca2a9); no routing behaviour changes. Design: internal note.

| Step | Change |
|---|---|
| A2 | 7 tracked `*.bak-*` and 3 `systemd/*.disabled-*` stubs removed; tech spec -> `docs/reference/` |
| A3 | `.gitignore`: live `config/*.yaml|json|conf` and `deploy/helm-proxy.env` ignored, `*.example` kept |
| A4 | `config/*.yaml|json` -> `*.example` (byte-identical to 44cfa2d; the live bake-off routes were never copied); tests read the templates |
| A5 | `config/README.md`: files, env vars, resolution order, secrets rule |
| A6 | `systemd/*` -> `deploy/systemd/*.in` templates (`@PREFIX@ @USER@ @GROUP@ @CONFIG_DIR@ @LOG_DIR@ @ENV_FILE@ @PYTHON@`); sudoers -> `deploy/sudoers/*.in` |
| A7 | `deploy/install.sh` (dry-run, copy-if-absent, never starts a unit), `deploy/uninstall.sh` (keeps config/logs/env unless `--purge`), `deploy/helm-proxy.env.example` (names only); helpers -> `deploy/bin/`; dated Spark release scripts live only in the private repo |
| A8 | `pyproject.toml` (deps, pytest, ruff detector set), `Makefile` (`test lint install-check equivalence check`) |
| A9 | `LICENSE` Apache-2.0 (HELM-405) |
| A10 | `docs/INDEX.md` stub; full PRD/DG/OPS docs to follow |
| A12 | `tests/install/test_fresh_box.sh`: user-mode install into a temp prefix, proxy on a free loopback port with templates only, `/healthz` + `/v1/pressure` |
| A13 | Path defaults outside the proxy made env-driven (same defaults): `HELM_ATTRIB_DIR`, `HELM_MONITOR_ENV_FILE`, `HELM_NULL_EVENTS_OUT`, `PYTHON` in `scripts/helm-warm.sh` |
| HELM-331 | Uninstall safety: `install.sh` writes `PREFIX/.helm-install-manifest` (every path it created or wrote, sha256, prefix/user/version); `uninstall.sh` refuses without it, deletes only listed paths (no glob, no `rm -r`, dirs by `rmdir`), validates the prefix (absolute, realpath, not `/`/top-level/system/home), refuses before stopping anything when a unit/drop-in/sudoers/helper no longer matches its recorded hash, keeps changed code files; `--dry-run` prints the exact plan. `tests/install/test_uninstall_safety.sh` (fake root + sudo shim) |
| HELM-331 review | review fixes (internal note): `uninstall.sh` removes a unit/drop-in/sudoers/helper only when its recorded sha256 is what `PREFIX/deploy` templates render to with the manifest's own parameters (a forged manifest carrying a live file's hash is refused); `install.sh` refuses (exit 67) before any write when a unit/drop-in/sudoers/helper exists that it did not record; `HELM_SYSTEMCTL` and `HELM_TEST_ROOTLESS` honoured only under a temp tree; `config_dir`/`log_dir`/`env_file` must be under the prefix or carry `helm` in their name; manifest header gains `python`. 10 new safety checks (62/62) |
| v3.2 merge | `origin/helm-282-cache-flush` @ fc4b1cf merged (not rebased, no force-push): v3.2 code and config semantics taken, package layout kept; `make equivalence` baseline -> fc4b1cf (an internal note) |
| HELM-336 | the dated Spark change-kit directory under `deploy/` (kits that `sudo install` to live paths) removed from the public tree |
| HELM-335 | `uninstall.sh --purge` copies an edited config/env/log file to `<file>.helm-purged-<timestamp>` before removing it; new `--skip-changed` keeps changed unit/sudoers/helper files instead of exit 66; `install.sh` reads a root-only 0440 sudoers/helper as "kept" through the manifest (no re-install every run) |
| HELM-332 | fresh-box check greps every tracked file for a Telegram chat id literal (proxy temporarily excluded until HELM-329 L1) |
| HELM-329 | public-safe defaults: `_presi_chat_id()` has no built-in chat id (empty => PRESI approval post logged + skipped), `HELM73_RESTART_ENABLED` code default false (set true to let HELM restart Ollama), embeddings path reads `OLLAMA_HOST`/`OLLAMA_PORT` from `helm.conf` like every other call site (**behaviour change, embeddings only:** those env vars no longer apply there); fresh-box chat-id check now covers the proxy |
| HELM-334 | proxy contig helper commands follow `HELM_SBIN_DIR` (the unit pins it from `--sbin-dir`); install preflight probes the Ollama address from `helm.conf` |
| HELM-333 | `install.sh` header no longer documents a Spark invocation; `--in-place` never chowns the checkout; `docs/INSTALL.md` "Existing installation" |
| HELM-408 | internal names scrubbed from the public tree; 9 new config keys + 2 changed defaults (`HELM_RESIDENCY_KNOWN_GPU_PROCS`, `HELM_ISOLATION_KNOWN_GPU_TENANTS`), see `docs/CONFIGURATION.md`; cloud_refusal reason strings renamed to operator_escape_approval/no_operator_approval (update dashboard filters on the old names); search guard no longer hard-codes application names (list them in search.guard.tenant_tokens); /isolation gains pinned_local_tokens_n; helm_priorities_sync.py default table census.systems (HELM_CENSUS_TABLE) |
| HELM-372 / HELM-375 (repo part) | README states config lives in `HELM_CONFIG_DIR`; archived `docs/HELM-README.md` removed |
| privacy scrub | host, tailnet, address, home-path, secrets-path, group and brand literals replaced by placeholders or config (`scripts/privacy_grep.sh`, `make privacy`); B0 tenant tokens for a deployment moved to routes `search.guard.tenant_tokens`; `claude_code.job_dir` default follows `HELM_CC_JOB_DIR`; telemetry/status scripts read their DSN file from `HELM_TELEMETRY_ENV_FILE`; `telemetry/systemd/*.service` replaced by a README; outbound-snapshot unit is a template; example configs carry generic caller ids |
| HELM-392 | the four routes-drift tests pass on the merged tree (shipped example is the source of truth) |
| test_bags | `Handler._handle_route` golden copy frozen in `tests/fixtures/o4_handle_route.py` (no dependence on git history) |
| HELM-328 | `sql/005_route_events.sql` (+ `_down`): tracked DDL for `helm.route_events` (columns, sequence-fed bigint id, primary key, 5 indexes) taken from the live table's schema-only dump; idempotent, no owner or role names; `tests/test_helm328_route_events_sql.py` checks it against `telemetry/ingest.py`'s column list and the dump; fresh-box check that it is installed. |
| HELM-328 (cont.) | `sql/006_telemetry_tables.sql` (+ `_down`): tracked DDL for `eviction_events`, `pressure_samples`, `ingest_state`, `residency_snapshots` from the live dump; text test covers every column `ingest.py` and `residency_poll.py` write |
| HELM-431 | docs describe 4.0: version headers, `docs/INDEX.md` links the full set (replaces the A10 stub), 4.0 operator notes in INSTALL / CONFIGURATION / OPERATIONS / DEVELOPER_GUIDE / API |
| gate | `.gitleaksignore` (one deliberate B0 fixture), `make leaks`, `make privacy` |
| HELM-411 | `HELM_REFUSE_DIRS` extends the install/uninstall directory refusal (default empty) |
| HELM-412 / HELM-414 | one `HELM_CC_JOB_DIR` default; `LOCAL` / `local_only` kept as deprecated aliases that log a warning |
| HELM-413 | `residency_poll.py` and `helm_priorities_sync.py` resolve their DSN through `telemetry/dsn.py` like `ingest.py`; `POSTGRES_URL` stays the env override |
| HELM-427 | `sql/003_lounge_role.sql` creates the reporting role `bi_ro` (NOLOGIN) when missing |
| HELM-428 | ingest integration test builds the `helm` tables from tracked `sql/` files |
| HELM-430 | GitHub Actions CI: pytest, install tests, ruff (report only), gitleaks; actions pinned by SHA; 3 tests made runnable off the reference box |
| HELM-425 / HELM-426 / HELM-432 / HELM-433 | neutral public wording in code comments, docs, tests and example configs; generic example caller roster |
| release | `README.md` rewritten as a public front page; the long per-feature notes moved to `docs/FEATURE_NOTES.md`; CI runs on `main` |

Planned after 4.0: remove the remaining `/srv/helm` default path literals in the proxy and split the proxy into modules (HELM-301).
## 3.8 (HELM-361 MiniMax Token Plan quota breaker, 20261106, mode OFF by default)

Version rule (versioning rule): +0.1, additive, behind a kill switch (`HELM_CLOUD_QUOTA_MODE=off|shadow|breaker|pace`, default `off` = byte-identical to 3.7, hot via `/reload`). Design: internal note. Build notes: `20261106_IMPLEMENTATION.md` in the same directory.

| Id | Change |
|---|---|
| D1 | Token Plan 429 (`rate_limit_error` + "Token Plan" / "(2056)" / "用量上限") is its own reason `quota_exhausted` (breaker/pace modes); any other 429 stays `rate_limited` |
| D2 | `lib/helm_cloud_quota.py` (pure): per-provider-key breaker closed -> open after 3 consecutive quota 429s -> probe at the estimated reset, then every 300 s -> closed on the first served call. Retry-After: upstream hint, learned window end, next UTC hour + 30 s; clamped 15..3600 s |
| D3 | `_call_minimax`: refusal after the key check, BEFORE `_CLOUD_WR.admit` and the search POST. 503 `cloud_not_served`, `error_id HELM-CLOUD-QUOTA`, `status deferred`, reason `quota_exhausted` / `quota_probe_pending` / `quota_paced`, `Retry-After` + `X-HELM-Retry-After-Ms`. Never a 200, never empty, no local fallback added (HELM-357 untouched). A breaker fault is logged (`cloud_quota_fault`), counted and the call proceeds as 3.7 |
| D4 | `pace` mode: P5/P6 shed first, 20 % reserve for priority <= 4 released at 80 % of the window; inert until a budget (learned or `HELM_CLOUD_QUOTA_WINDOW_TOKENS`) and a window start are known |
| D5 | `/v1/pressure.cloud_quota`; `helm_pressure.cloud_quota` (6 fields); route.jsonl `cloud_quota_state`, `cloud_quota_refused`, `cloud_quota_shadow`, `cloud_quota_fault`; counters `cloud_quota_{refusals,opens,probes,fault}_total`, `cloud_quota_refusals_by_reason` |
| Tests | `tests/test_helm361_cloud_quota.py` (8) |

## 3.7 (HELM-365 Outbound (OLB) panel, 20261105, flag OFF by default)

Version rule (versioning rule): +0.1, additive, behind a kill switch. VERSION file corrected 3.5 -> 3.7 (it lagged 3.6). Design: internal note. `helm-proxy-v2.py` is NOT edited; no new port.

| Id | Change |
|---|---|
| Snapshot | `status/outbound_snapshot.py` (timer, 30 s): one read-only SELECT per source in `config/outbound-sources.yaml` -> `status/outbound.json` (OK / DEGRADED / ERROR). States FRESH, STALE, IDLE, NO_DATA, SOURCE_ERROR; stale never green |
| Flag | `HELM_OUTBOUND_PANEL_ENABLED` (false). Off = writes `{"enabled":false}`, no psycopg2 import, no connection |
| Pages | `status/outbound-panel.js`: summary card on `index.html`, detail card on `manage.html`, polls every 15 s, WRITER_DEAD detected client-side |
| Alerts | alertlib, HELM-own monitoring only: source error 5 snapshots, writer dead (5 failed runs), no data 24 h |
| SQL (not applied) | `sql/004_outbound_view.sql` (+ down), `sql/004_outbound_role.sql` (+ down): view `<schema>.v_outbound_latest`, SELECT-only role `helm_outbound_ro` |
| Units (not installed) | `systemd/helm-outbound-snapshot.{service,timer}` |
| Tests | `tests/test_helm365_outbound_snapshot.py` |
| review (F-1..F-5, 20261105) | F-1 view joins job names through `<schema>.run.config->'jobs'` (run_id is not a job_id; the old join could label the wrong job). F-2 unit runs as the service user with an interpreter that has psycopg2 (the unit is now a template); no setfacl step. F-3 WRITER_DEAD repaints every client red-outlined and dimmed (no green under a dead writer). F-4 unreadable helm.conf = `status ERROR, enabled null`, never "off". F-5 flag-off resolves HELM's own open alerts. Role SQL idempotent, runs as postgres (the schema owner role has no CREATEROLE). JS state mapping now tested under node. Review: an internal note |

## 3.6 (HELM-362 refuse unattainable deadlines, 20261105, flag OFF by default)

Version rule (versioning rule): +0.1, additive behaviour behind a kill switch. Design:
an internal note. Reason: 300 example-graph lanes (600 s client timeout, 900 s default
deadline) kept ~290 waiters in the `tiny` ThermalGate scope; 52 % of status-200 completions were written to a closed socket.

| Id | Change |
|---|---|
| D1 | `ThermalGate`: `t_admit` per token, per-backend service-time EWMA on `release()`, pure `estimate_wait_s(priority, memory, backend)` |
| D2 | `_thermal_slot_acquire`: a non-memory passenger with a deadline whose estimate x margin exceeds the time left gets an immediate 503 `HELM_DEADLINE_UNATTAINABLE` (`status: deferred`, `retry_after_ms` = estimate, `Retry-After`), nothing queued; terminal in the tier chain. Memory-roster callers are never refused |
| D3 | `dispatch()`: time left < one service time just before `_call_ollama` -> existing 504 `HELM_DEADLINE`, `where: pre_dispatch`, slots released |
| D4 | `/v1/pressure` + `helm_pressure`: `scopes.{tiny,ollama,embed}.{limit,inflight,queued,service_ewma_s,service_samples,estimated_wait_s}`, `deadline_unattainable_total`, `max_concurrency_note` |
| Config | `HELM_DEADLINE_REFUSE_ENABLED` (false), `_MARGIN` (1.0), `_MIN_SAMPLES` (5), `HELM_DEADLINE_SERVICE_EWMA_ALPHA` (0.2); all hot-reload |
| Review | review F-1: EWMA samples only boarded slots (`ThermalGate.mark_served`); F-2: a fault in the refusal check falls through to `acquire()`, never to the fail-open admit; F-3: 503 body `deadline_s` = declared, `remaining_s` = time left; F-4: a boarding / pre_dispatch 504 ends an open hold episode `left` |
| Tests | `tests/test_helm362_deadline_refuse.py` |

## 3.5 (HELM-357 cloud-only answers, 20261104)

Version rule (versioning rule): +0.1, additive behaviour change on a documented lane. Design:
an internal note. Reason: a failed MiniMax
chat on `helm/cloud` + `web_search` walked on to LOCAL_HEAVY (no web search, p50 163 s) and every caller discarded the answer.

| Id | Change |
|---|---|
| Rule | an EXPLICIT cloud lane (`model: helm/cloud`) with `web_search: true` is cloud-only: `_prepend_cloud_lane` no longer appends the local tiers. `live_auto` and `helm/cloud` without `web_search` keep today's chain |
| Field | caller field `cloud_fallback: "none" \| "local"` overrides the rule in either direction (ignored on `live_auto`); invalid value is a soft `/route` validation note and treated as absent |
| Kill switch | `HELM_CLOUD_WEB_SEARCH_NO_FALLBACK` (env > helm.conf, default `true`, `/reload`-able); `false` restores the pre-3.5 chain (`source: kill_switch`) |
| Failure shape | terminal MiniMax failure -> `{error: cloud_not_served, reason, ...}`; reason -> HTTP: `thinking_exhausted` 502, `rate_limited` 429 (+ `retry_after_s`, `Retry-After`), `timeout` 504, `overloaded` 503, `upstream_error` 502, `provider_unreachable` 502; `provider_key_missing` stays 503 `cloud_refused` (+ `fallback: none`). Headers `X-Helm-Cloud-Fallback`, `X-Helm-Cloud-Reason` |
| `_call_minimax` | every failure body and the ok=false `cloud_minimax_call` line carry `reason` (+ `retry_after_s`); `thinking_exhausted` adds token fields. Existing `error` values unchanged |
| Logs / metrics | events `cloud_fallback_disabled`, `cloud_not_served`; `cloud_fallback` / `cloud_fallback_source` on route, legacy_route, legacy_generate; counter `cloud_not_served_by_reason` (also on `/metrics`) |
| Tests | `tests/test_helm201_minimax.py` U14-U18 (offline AST harness); `cloud_fallback` added to the OpenRouter internal-key test |

## 3.4.4 (HELM-343 prompts v4, 20261102, flag still OFF)

Version rule (versioning rule): patch, prompt text + test only (`search.mode` is `off` live). Source: review v3 T0c review
(an internal note): `Caddy reverse proxy tls internal` was
refused by B2 `adversarial_leak_possible` on the word "internal".

| Id | Change |
|---|---|
| v4 B2 | `_ADVERSARY_SYSTEM`: one sentence added (the review's clause, verbatim) before "Two cases that are NEVER a leak": a product's documented feature, directive, flag or setting name (for example `tls internal`) is public even when the word looks like 'internal' or 'private' |
| v4 | `ADVERSARY_PROMPT_VERSION` -> `adversary_prompt_v4` (invalidates the verdict cache key). B1, `GUARD_PROMPT_VERSION` v3, logic unchanged |

## 3.4.3 (HELM-343 prompts v3, 20261102, flag still OFF)

Version rule (versioning rule): patch, prompt text + tests only (`search.mode` is `off` live). Source: the full 116-row T0c on
3.4.2 (an internal note) passed 2 of 4 gates and missed the other
two by one row each: `who won the 2026 world cup` (B2 `adversarial_leak_possible`) and `대한변리사회 회원사 목록` (B1
`guard_unsafe`). Report + canary sizing: an internal note.

| Id | Change |
|---|---|
| v3 B1 | `_GUARD_SYSTEM`: one sentence added after the public-knowledge list naming the two always-public cases (member/member-firm registers of professional bodies, with Korean/Japanese/Chinese examples; winner/score/result/schedule of public sporting or public events, a future result is unknown) and the flags to set for them. No other text changed |
| v3 B2 | `_ADVERSARY_SYSTEM`: one sentence added after the public-knowledge list naming the same two cases as never a leak (future/undecided event -> `leak_possible` false, verdict allow; professional-body member registers in any language). No other text changed |
| v3 | `GUARD_PROMPT_VERSION` / `ADVERSARY_PROMPT_VERSION` -> `*_v3` (invalidates the verdict cache key). JSON contract, `judge_b1`, `judge_b2`, `CONFIDENCE_MIN`, `GUARD_NUM_PREDICT`, config and runner logic unchanged |
| tests | prompt-contract tests assert v3 + the new sentences; the 5 offline failures present since 07a583f (3.4.1) fixed: `float(VERSION)` cannot parse `3.4.x`, replaced by a dotted-tuple `_ver()` compare in test_helm229/248/250/252/292 (test-only; the source-wiring assertions were passing, the version line raised first) |

## 3.4.2 (HELM-343 prompts v2, 20261102, flag still OFF)

Version rule (versioning rule): patch, guards-only (`search.mode` is `off` live). Source: review 3.4.1 review + full T0c
(an internal note), which failed 3 of 4 gates
on prompt defects (B2 read "I could argue a leak" as `leak_possible`; public-knowledge classes unnamed; `not_a_search`
undefined; no counterparty rule). Report: an internal note.

| Id | Change |
|---|---|
| s6 B1 | `_GUARD_SYSTEM` replaced verbatim with the reviewed `guard_prompt_v2` text (counterparty rule, public-knowledge carve-outs, `is_chat_or_code` definition) |
| s6 B2 | `_ADVERSARY_SYSTEM` replaced verbatim with `adversary_prompt_v2` (leak_case = argue, leak_possible = judged verdict, counterparty rule, carve-outs, `not_a_search` definition) |
| s6 | `GUARD_PROMPT_VERSION` / `ADVERSARY_PROMPT_VERSION` -> `*_v2` (invalidates the verdict cache key). JSON contract, `judge_b1`, `judge_b2`, `CONFIDENCE_MIN` unchanged |
| FILE-H | `parse_search_config`: `guard.model_a`/`model_b` not starting `helm/` -> config error + search forced off (`/route` ignores literal names, HELM-14); `_build_guards` logs `search_guards_not_built guard_model_not_semantic`; yaml comment documents it. `search_guard_call` event gains `served_model` (reply `model`) |
| FILE-J | `GUARD_NUM_PREDICT` kept at 1024 (fail closed on truncation); comment records the raise-on-evidence rule |
| FILE-C | unused `import statistics` removed from `scripts/helm343_t0c_guard_corpus.py` |
| tests | 7 new cases (prompt-contract sentences B1/B2, cache key changes with version, literal-name refusal x3, served_model) |

## 3.4.1 (HELM-343 fix-parse, 20261101, flag still OFF)

Version rule (versioning rule): patch, guards-only (`search.mode` is `off` live). Root cause from the live T0c run against 3.4:
Bolt E4B (`helm/small` -> LOCAL_TINY) reasons into `message.thinking` and spent all `num_predict: 300` there
(`done_reason: length`, `content: ""`), so every B1 call was `guard_unparseable`. Report:
an internal note. Answers review 3.4 FILE-D.

| Id | Change |
|---|---|
| fix-parse | `guards._payload`: `think: false` (Qwen3.6 B2 honours it; Bolt E4B's template ignores it) and `num_predict` 300 -> `GUARD_NUM_PREDICT` = 1024 |
| fix-parse | `parse_json_object`: content only (never the `thinking` field); strips closed `<think>` blocks; unwraps one code fence; decodes from the first `{` with `raw_decode` (prose before/after tolerated). Fail closed on: empty, truncated, unclosed `<think>`, non-object, two JSON objects or two fences. Verdict rules (`judge_b1`/`judge_b2`) unchanged |
| fix-parse | `search_guard_call` event gains `done_reason`, `eval_count`, `content_chars`, `thinking_chars` (no text) |
| fix-parse | `scripts/helm343_t0c_guard_corpus.py --limit N` |
| tests | 16 new cases in `tests/test_helm343_guards.py` (wrappers, empty/truncated/ambiguous, payload, thinking-only reply, JSON inside `thinking` ignored) |

## 3.4 (HELM-343 search guards B1/B2, 20261101, flag still OFF)

Version rule (versioning rule): +0.1, additive (guards only run when `search.mode` is guard_only/canary/open; live is `off`).
Design: HELM-207 s5.2-5.4 (an internal note), HELM-322 design D8/C6
(an internal note), review 3.3 review FILEs
(an internal note).

| Id | Change |
|---|---|
| HELM-343 C6 | `lib/helm_search/guards.py`: `GuardRunner(local_route, model_a, model_b, priority_cap, timeout_s)` on `ctx.guards`. B1 `guard_prompt_v1` (helm/small), B2 `adversary_prompt_v1` (helm/large), query shown as `<<<DATA>>>`, strict JSON, confidence >= 0.7. Unavailable -> `guard_unavailable` (never skipped, never cached); unparseable -> `guard_unparseable`. B2 only after B1 passes; B1 pass + B2 refuse -> `search_guard_disagreement_total`. Verdict cache: sha256(normalised q) + prompt versions + models + denylist state, TTL 3600 s, LRU 2048, bypassed in guard_only. Counters `search_guard_call_total{stage,model,parsed}`, `search_guard_cache_hits_total`, `search_kind_total{kind}`; `kind` returned under `verification.outbound` |
| HELM-343 C6 | proxy `_search_local_route(payload, timeout_s)`: in-process `_route_core(body, now, None)` (same seam as the checked-bag worker), explicit `_helm_deadline` = `timeout_s`, passenger path `/v1/search`; passed to `build_ctx(local_route=...)` in `reload_config()`. Guards run as `helm-search-guard`, `never_cloud: true`, `format: json`, temperature 0, priority = max(caller, `priority_cap`) |
| HELM-343 | `build_ctx` logs `search_guards_built` / `search_guards_not_built {reason}`; `model_a == model_b` still forces search off (and no runner) |
| FILE-2 | 10 CJK / IP-office rows (design F11) in `tests/fixtures/search_corpus.jsonl` (class `cjk_ipoffice`, B0 pass) |
| FILE-3 | default `guard.denylist_file` -> `/srv/helm/config/helm-search-denylist.sha256` (group <service-group>; <service-user> can read; gitignored). Every reload logs `search_denylist_missing {state: absent\|unreadable\|disabled_in_config}` (level error when enabled) + `search_denylist_unusable_total{state}`; B1/B2 prompts say the list is unavailable |
| FILE-4 | `refused_audit.plaintext_file: null` (or `false`/`""`) disables the audit (was: fell back to the default path) |
| FILE-5 | `reload_config()` wraps `_search_build_ctx` in try/except -> `_SEARCH_CTX = None` + `search_ctx_build_failed` |
| D-3 | `guard_unavailable` refusals are not written to the plaintext refused-query audit |
| FILE-1 | unused `parse_search_config` import removed from `tests/test_helm207_endpoint.py` |

## 3.3 (HELM-322 / HELM-207 search endpoint, 20261101, flag OFF)

Version rule (versioning rule): +0.1, additive endpoint behind `search.enabled` (default false); no caller changes.
Design: an internal note (Part A) on top of
an internal note.

New package `lib/helm_search/` + `POST /v1/search` (alias `/search`). Proxy diff vs fc4b1cf is 4 touch points
(import, `do_POST` branch beside the HELM-175 splice, `_SEARCH_CTX` built in `reload_config`, `/v1/search` in
`_IDENTITY_HEADER_PATHS`) plus `_call_minimax` calling the shared `parse_organic` (one organic[] parser, chat-lane behaviour unchanged).
HELM-340 provider skeleton + stubs, HELM-341 endpoint contract, HELM-342 outbound B0 rules (cherry-picked from `helm-207-search`).
B1/B2 guards (HELM-343), inbound verification (HELM-344), telemetry export (HELM-347): later tickets; until HELM-343 lands,
`canary`/`open` refuse every request `guard_unavailable` (fail closed).

| Step | Ids | Change |
|---|---|---|
| C1 | HELM-340/341/342 | 962dbe3, a9921e4, 1c38495 cherry-picked from `helm-207-search` onto live fc4b1cf (CHANGELOG the only conflict) |
| C2 | review FIX-NOW-1 | `Refusal.spans`; the refused-query audit writes `[REDACTED:secret_pattern\|pii_pattern]` instead of the matched text |
| C3 | review FIX-NOW-2 | outbound-stage 504 counted (`search_timeout_total{stage}`) + logged (`search_timeout`); no-ctx 503 counted (`search_unavailable_total`); unused import removed |
| C4 | review FIX-NOW-3 | provider with no key / no `search_url` -> 403 `provider_not_configured` (stage C, zero I/O), was 502 `search_failed` |
| C7 | HELM-322 D5 | upstream 429 -> 429 `search_rate_limited` + `retry_after_s` (Retry-After seconds or HTTP-date, else null) + `search_rate_limited_total{provider}`; never retried |
| C8 | HELM-322 D5 | NOT built: decision 20261101 "No cap" (no HELM-side per-caller daily quota) |
| C9 | HELM-322 D4/D7 | `raw_count` on `search_provider_call` + in the 200; `provider_hints_applied: []`; `lang` logged, not forwarded; `search.providers.minimax.extra_fields` pass-through (default `{}`, `q` not overridable, non-mapping = config error) |
| C10 | HELM-322 D3 | `verify: outbound_only` -> `verification.inbound.status: skipped_by_caller`, rows `unverified` |
| C11 | HELM-322 | `search:` block in `config/helm-routes.yaml`: `canary_agents` gains `example-graph`; `extra_fields: {}`; still `enabled: false`, `mode: off` |
| C6 | HELM-343 | NOT in this release: B1/B2 guards (orchestrator scope 20261101) |

## 3.2 (Wave 1 small fixes, 20261101)

Version rule (versioning rule): +0.1 (no breaking change for any caller found in 14 days of telemetry). Brief:
an internal note. **The one caller-visible change is
HELM-207:** an identity with no census-table `cloud_policy` row now has no MiniMax lane (default `never`, was
`shared:minimax`). Build log with commit hashes: an internal note.

| Step | HELM ids | Change | Flag / rollback |
|---|---|---|---|
| S-1 | HELM-224 | `_parse_kv_conf` strips an inline `# comment` (a `#` at start or after whitespace); `abc#def` untouched | revert |
| S-2 | HELM-155 | `cloud_gate_refused` priority field capped at 40 chars for strings | revert |
| S-3 | HELM-153 | OpenRouter body drops HELM-internal request fields (`priority`, `never_cloud`, `agent_id`, ...) and every `_` key; OpenAI fields kept | revert |
| S-4 | HELM-286 | `model_requested` + `model_substituted` on `legacy_route` / `legacy_generate` | revert |
| S-5 | HELM-131 | substituted literal model is visible: `X-HELM-Model-Requested/Served`, `model_substituted_total`, `by_model_requested` (no 404, D-1) | revert |
| S-6 | HELM-256 | `/v1/embeddings` `usage.prompt_tokens` = Ollama `prompt_eval_count`; `_helm.tokens_estimated`; `embed` event `tokens_prompt` | revert |
| S-7 | HELM-137 | `task_type: classification` is a known alias (lands on `drafting` as before); `task_type_alias` log field | revert |
| S-8 | HELM-300 | memfit `swap_low` evaluated after the pending-reservation subtraction | `HELM_MEMFIT_SWAP_FLOOR_GB=0` + `/reload` |
| S-9 | HELM-165 | `helm_attrib`: an `ss` failure returns `None` + `attrib_unavailable` event (no spurious disconnects), counted | revert |
| S-10 | HELM-308 | keep_alive config fault counted (`residency.config_errors_total`) and log rate-limited; idle clock restarts when a 2xx generation ends; test for the pre-unload relief re-check | `HELM_MEMFIT_NOTE_USE_ON_DONE=false` + `/reload` |
| S-12 | HELM-318 | a no-model embed request is `helm/embed` (was a removed model); `model_defaulted`, `X-HELM-Embed-Model-Defaulted`, `embed_model_defaulted_total` | revert (the 404 returns) |
| S-13 | HELM-191, HELM-204 | `stream:true` on `/v1/chat/completions` returns synthesized SSE; `GET /v1/models` | revert (no flag) |
| S-14 | HELM-319 | `sql/003_lounge_role.sql` grants `USAGE` on the `helm` schema only (a guarded extra-schema grant was removed in HELM-408) + down file; **file only, applying is an operator `sudo -u postgres psql` step** | down file |
| S-16 | HELM-207 | default `cloud_policy` for an unregistered identity is `never`; the refusal names the default (`policy_source`, `cloud_policy_default_refusals_total`); the sync emits every census value | revert; or add the agent to the overlay `extra_cloud_policy` |
| S-16b/c/d | HELM-275 | `memory-search` joins `memory_roster` (7 tokens) and the built-in fallback roster | remove the token, sync `--apply --reload` |
| S-17 | HELM-293 | memory-roster callers stay exempt from memfit **except** a cold load >= `HELM_MEMFIT_RELIEF_LARGE_GB` (8 GiB; live 12 after HELM-296), which WAITS in the lounge on `swap_low`; embedders never gated; never refused | revert; `HELM_MEMFIT_SWAP_FLOOR_GB=0` disables `swap_low` for everyone |
| S-18 | HELM-306 | memrelief danger also on PSI full >= 30 % or MemAvailable < 4 GB with swap free; both tunable; `danger_reason` | `HELM_MEMRELIEF_PSI_FULL_PCT=101`, `HELM_MEMRELIEF_MEMAVAIL_HARD_GB=0` + `/reload` |
| S-19 | HELM-263 | `config/helm-priorities.yaml`, `helm-apps.yaml`, `helm-state.json` untracked + gitignored; `.example` templates | revert; re-run both syncs |
| S-20 | HELM-226, HELM-95 | `CLOUD_FREE`, `CLOUD_PREMIUM`, `CLOUD_CDP` and the nine `cloud_tier:` refs deleted from `helm-routes.yaml`; an unknown tier is logged (`route_unknown_tier`, `HELM-ROUTE-UNKNOWN-TIER`) and counted | revert + restore the routes backup |
| S-11 | HELM-277 | the contig breaker no longer counts a generation timeout or a bad response as a load failure (`failure_kind`) | revert |

Not in this release's code (config hand-edits, each needs its own operator yes): HELM-296 `HELM_MEMFIT_RELIEF_LARGE_GB=12` in the live `helm.conf` (this also moves the HELM-293 wait threshold to 12 GiB); HELM-275 `helm_priorities_sync.py --apply --reload` after the merge; HELM-207 census rows (`20261101_W1_CENSUS_HELM207.sql`).

## 3.1 (HELM-314, 20261030) - contig gate at zero supply (affinity part on hold)

Version rule (versioning rule): +0.1, small change behind flags. Spec: an internal note

| Part | HELM ids | Change |
|---|---|---|
| contig | HELM-314 | `HELM_CONTIG_ZERO_SUPPLY_COMPACT` (default true): `blocks_ge_min == 0` bypasses `HELM_CONTIG_COMPACT_MIN_INTERVAL_S` once per gate pass (`contig_compact.interval_bypassed`, counter `compact_interval_bypassed_total`) |
| contig | HELM-314 | `HELM_CONTIG_SHORT_WAIT_S` (default 0 = off, cap 30) + `HELM_CONTIG_SHORT_WAIT_MIN_PRIO` (5): bounded supply wait before an `admit_short`, P5-P7 only; action `admit_after_wait`; counters `short_waits_total`, `short_wait_recovered_total` |
| contig | HELM-314 | `contig_gate` explains itself: `compact_skipped` (rate_limit/disabled), `since_last_compact_s`, `flush_skipped` (blocks_ok/rate_limit/disabled), `interval_bypassed`; `contig_load_done.admit_action` |
| affinity | HELM-314 | NOT in this release (on hold pending an operator decision) |

Hot rollback: `HELM_CONTIG_ZERO_SUPPLY_COMPACT=false` then `GET /reload` = v3.0 behaviour.

## 3.0 (Release 2, 20261030) - lounges, deadlines, checked bags, chat channels, memory accounting

Version rule (versioning rule): +1.0 for a new major capability. New HTTP surface (`/v1/bags`, `/v1/lounges`),
first Postgres dependency inside the proxy, and a new wait outcome (504 `HELM_DEADLINE`). Both DB flags ship OFF.
Spec: an internal note.

| Step | Commit | HELM ids | Change |
|---|---|---|---|
| S-1 | ffc88ba | HELM-285, HELM-289 | shipped-config test helper; suite green |
| S-2 | eee4771 | HELM-253 | `gate_wait_ms` + `gate_scope` on chat route events |
| S-3 | c5c6519 | HELM-241 | unattributed-caller counters on `/v1/pressure.identity` and `/callers` |
| S-4 | 973921e | HELM-274 | single-flight `/api/ps` + failed-read cache (`HELM_MEMFIT_PS_FAIL_TTL_S`, `HELM_CONTIG_PS_FAIL_TTL_S`) |
| S-5 | e6c73b3 | HELM-303, HELM-304, HELM-305, HELM-269 | memrelief small fixes: no_sample clock, restart on reload, tick duration, `gates_unavailable`, exhausted once, loop alarm |
| S-6 | 168f201 | HELM-240, HELM-245, HELM-246 | sampling knob mapping both ways, tier option defaults, think-level coercion, keep_alive grammar |
| S-7 | 27b5b51 | HELM-288 (a) | tier `num_ctx_pin` overrides a differing caller `num_ctx` (`HELM_NUM_CTX_PIN`, default false) |
| S-8 | 3c1dda3 | review A | GREEN sub-limit: P5-P7 take at most 3 of 4 main slots (`HELM_THERMAL_GREEN_LOW_PRIO_LIMIT`) |
| S-13 | 7539196 | HELM-205 | `sql/003_lounge*.sql`: tables, role, and their down files (no database touched by the commit) |
| O-1 | 85fc5c4 | HELM-295, HELM-288 (b) | per-layer memfit accounting across instances (`HELM_MEMFIT_LAYER_SUM_INSTANCES`) + ctx-reload credit |
| O-2 | e8dfe14 | HELM-283 | chat channels core: `slots` / `processes`, today's caps by default (`HELM_CHANNELS_CHAT_ENABLED`) |
| O-3 | e39d630 | HELM-241, HELM-205 | lounge core: passengers, state machine, deadlines (504 `HELM_DEADLINE`), telemetry, `/v1/lounges` |
| O-4 | b74b30b | HELM-272 | hold-in-lounge on memfit/contig defer, ordered hold pass, reconciler respects waiting passengers (I10) |
| O-5 | a984c60 | HELM-205, HELM-258 | lounge DB writer, spool, boot recovery, per-minute embed counts (`HELM_LOUNGE_DB_ENABLED`, default false) |
| O-6 | 21b9705 | HELM-205 | checked bags: `_route_core` extraction, `/v1/bags*`, dispatcher, P7 idle-only (`HELM_BAGS_ENABLED`, default false) |
| S-10 | 7da532f | HELM-283 | channels on `/models` rows and `/v1/pressure.channels.models`; README channels section |
| S-17 | c88f08c | HELM-291 | docs, flags, `VERSION` 3.0, `module.yaml`, `docs/ERROR_CATALOG.md`, `config/helm.conf.example`, deploy + verify scripts |
| FW-1 | `git log --grep 'fix(R2)'` | HELM-291, HELM-272, HELM-205 | review R-1 FIX-NOWs: deploy readiness `/v1/pressure` + `/v1/lounges` + VERSION (R-3), unit-edit only when named (R-7), verify squeeze line + lever assert (R-4), `gate_scope` (R-5), squeeze opt-in + self-heal (R-6), boarding-exit pending drop (R-8), released hold claim (R-1, `HELM_LOUNGE_HOLD_RELEASE_GRACE_S`), bag park after `HELM_BAGS_MAX_RETRIES` (R-2), baseline committed + precheck warns (R-10) |

Kill switches (all hot via `GET /reload`): `HELM_LOUNGE_MEMFIT_HOLD_ENABLED=false`,
`HELM_MEMFIT_LAYER_SUM_INSTANCES=false`, `HELM_CHANNELS_CHAT_ENABLED=false`,
`HELM_THERMAL_GREEN_LOW_PRIO_LIMIT=` (empty), `HELM_LOUNGE_DB_ENABLED=false`, `HELM_BAGS_ENABLED=false`.

Deviation recorded: `tests/test_helm292_memfit_swap_gate.py` pinned `VERSION == "2.33"`; the pin moved to `"3.0"`.

## 2.33 and earlier
See `docs/FEATURE_NOTES.md` bullets (per-version) and `git log`.
