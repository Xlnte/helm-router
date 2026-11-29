# HELM Developer Guide (DG)

For someone who wants to run HELM from source, change it, or test it. Version described: 4.0. The text was written at 3.1 (commit `44cfa2d`); 4.0 is 3.8 plus packaging work. Line numbers, file counts and test counts below are from 3.1 unless marked, and were not re-measured at 4.0. Companion documents: [PRD](HELM_PRD.md), [Operations Runbook (OPS)](HELM_OPERATIONS.md), [Architecture](ARCHITECTURE.md), [Configuration](CONFIGURATION.md), [API](API.md).

Citations point at files and functions in this repository. Where the repository does not establish a fact, the guide says **Not established**.

## 1. Quickstart

You need Python 3.12 and `git`. You do **not** need Ollama, a GPU, or Postgres to develop HELM or to run its tests.

```bash
git clone https://github.com/Xlnte/helm-router.git helm && cd helm
python3 -m venv .venv && . .venv/bin/activate
pip install pyyaml pytest
python3 -m pytest -q -p no:cacheprovider tests telemetry/tests
```

Expected on a healthy checkout of 3.1 (at 4.0 the packaging branch's own record is `1559 passed, 39 skipped, 0 failed` on its last full run; I did not re-run it for this guide): `1252 passed, 36 skipped` and no failures, in about 5 minutes (measured twice on one machine under load: 289 s and 315 s; see 4.1 for why tests are skipped).

### 1.1 Run the proxy locally against a stub Ollama

Running the real proxy gives you real responses to look at. This setup touches nothing outside a temporary directory and calls no real model.

1. Make a scratch directory and a minimal config (the files from [INSTALL](INSTALL.md#3-edit-the-configuration)):

```bash
D=$(mktemp -d); mkdir -p $D/cfg $D/log
cp config/helm-priorities.yaml config/helm-apps.yaml config/helm-model-prices.yaml \
   config/helm-state.json config/agent-flags.yaml $D/cfg/
# write $D/cfg/helm-routes.yaml from INSTALL.md section 3.2
```

2. A stub Ollama (about 20 lines, no dependencies). Save as `$D/stub_ollama.py`:

```python
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _r(self, code, body):
        p = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(p))); self.end_headers(); self.wfile.write(p)
    def do_GET(self):
        if self.path.startswith("/api/ps"):   return self._r(200, {"models": []})
        if self.path.startswith("/api/tags"): return self._r(200, {"models": [{"name": "llama3.2:3b", "size": 2000000000}]})
        self._r(404, {})
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); b = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/api/chat":
            return self._r(200, {"model": b.get("model"), "message": {"role": "assistant", "content": "stub reply"},
                                 "done": True, "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 7})
        if self.path == "/api/embed":
            inp = b.get("input"); n = len(inp) if isinstance(inp, list) else 1
            return self._r(200, {"model": b.get("model"), "embeddings": [[0.1, 0.2, 0.3, 0.4]] * n})
        if self.path == "/api/show": return self._r(200, {"model_info": {}})
        self._r(404, {"error": "not found"})

ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
```

3. Start both on free ports. **Every path variable is set to the scratch directory**, so the proxy cannot touch a real install, and the two switches disable gates that read host state:

```bash
python3 $D/stub_ollama.py 11998 &
STUB=$!
printf 'OLLAMA_PORT=11998\nPROXY_PORT=18998\nHELM_PRESSURE_THERMAL_ENABLED=false\nHELM_MEMFIT_ENABLED=false\nHELM_MEMRELIEF_ENABLED=false\nHELM_RESIDENCY_ENABLED=false\nHELM73_RESTART_ENABLED=false\nHELM_CONTIG_ENABLED=false\n' > $D/cfg/helm.conf
env -i PATH=$PATH HOME=$D \
  OLLAMA_HOST=127.0.0.1 OLLAMA_PORT=11998 HELM_PROXY_PORT=18998 \
  HELM_CONFIG_DIR=$D/cfg HELM_LOG=$D/log/route.jsonl \
  HELM_ISOLATION_STATE=$D/cfg/iso.json HELM_THERMAL_INCIDENT_DIR=$D/log/inc \
  HELM_LOUNGE_SPOOL_PATH=$D/log/spool.jsonl HELM_CLOUD_APPROVAL_DIR=$D/log/appr \
  HELM_FORCED_MODEL_TOKEN=dev-token \
  python3 helm-proxy-v2.py &
PROXY=$!
sleep 5; curl -s localhost:18998/healthz
```

Why each switch: the temperature, memory and residency subsystems read the **host** and, on a real machine, can unload models from whatever Ollama they reach; `HELM73_RESTART_ENABLED=false` stops the Ollama hang monitor from ever calling `systemctl`. With `OLLAMA_PORT` pointing at the stub, none of them has anything to act on. Note that at 3.1 `OLLAMA_HOST`/`OLLAMA_PORT` had to be in both `helm.conf` and the environment (the embeddings path read the environment); from 4.0 (HELM-329) `helm.conf` alone is enough.

**Do not run the proxy from a checkout while `OLLAMA_PORT` could reach a real Ollama you care about** unless you understand the gates above.

Stop the two background processes by the PIDs you captured: `kill $PROXY $STUB`. Do not use a pattern match such as `pkill -f helm-proxy`: it would also match any other HELM on the machine.

This exact procedure was run for this guide: `/healthz` answered, `helm/small` returned `stub reply`, and `helm/embed` returned a vector. Its processes were stopped with `kill` on those PIDs.

## 4.0 changes for developers

From `CHANGELOG.md` and the 4.0 commit log (kept in the private development repository; the public repository starts at 4.0 as a single commit) (not re-measured here):

- **Install tooling:** `deploy/install.sh`, `deploy/uninstall.sh`, `Makefile` (`make test lint install-check equivalence leaks privacy check`), `tests/install/` shell checks (fresh-box install into a temporary prefix; uninstall safety).
- **Database files:** `sql/001` to `sql/006` are all tracked; `003` to `006` each have a `_down` file. `005` and `006` create the telemetry tables. The ingest integration test builds its tables from the tracked `sql/002`, `003_lounge`, `005` and `006` files.
- **One database-address lookup for the telemetry scripts:** `telemetry/dsn.py` (see [CONFIGURATION](CONFIGURATION.md#telemetry-database-address)).
- **Renames you will see in code and logs:** the escape-approval strings are renamed (4.0): refusal reason `no_operator_approval` in `cloud_gate_refused`, grant `operator_escape_approval` in `cloud_gate_allowed`; `/isolation` reports `pinned_local_tokens_n`.
- **Deprecated aliases kept:** `LOCAL` in an app's `llm_access` (use `FORGE`) and `local_only` in the routes file (use `spark_only`) still work and log one `helm_config_alias_deprecated` event per alias per process.
- **Privacy gate:** `scripts/privacy_grep.sh` (`make privacy`) reads `scripts/privacy_patterns.local`, or the file named by `PRIVACY_PATTERNS`; neither is in the repository, and the gate exits 2 when the file is missing.

## 2. Project structure

The repository is one service plus its helpers. Layout at 3.1:

| Path | What it is | Notes |
|---|---|---|
| `helm-proxy-v2.py` | **the proxy**: about 17,500 lines, 4 classes, about 500 top-level functions | everything in section 6.3 |
| `lib/` | `config_paths.py` (config file resolution), `forced_model.py` (forced-model state, token), `helm_lounge.py` (pure lounge and bag logic), `outbound_gate.py` (kill-switch flag file) | imported by the proxy |
| `config/` | example config files for the seven config inputs | see [CONFIGURATION](CONFIGURATION.md) |
| `helm_monitor/` | spend tracker, OpenRouter meter, report builder, notifier; backs `GET /helm` and the nightly digest | optional; the proxy tolerates its absence (`MONITOR_ENABLED`) |
| `tests/` | the test suite | section 4 |
| `sql/` | Postgres migrations: tables, bench runs, lounge tables, role | optional features only |
| `deploy/` | release scripts, sudo helper kits, `ollama-pools/` units and env files | see Operations |
| `systemd/` | unit files: proxy, digest timer, thermal collector, warm timer | templates; paths are the reference deployment's |
| `scripts/` | `helm-digest.sh`, `helm-warm.sh`, `thermal_collector.py`, small adapters | operational helpers |
| `telemetry/` | route-log loader into Postgres, priority sync, caller registry check | integrated with the reference deployment's registry; **unsupported elsewhere** |
| `status/` | operator web page and helpers | same: unsupported elsewhere |
| `ops/`, `attrib/` | a chat-bot handler and an attribution helper | same |
| `docs/` | this documentation and the reference docs (isolation, forced model, residency, error catalog) | |
| `module.yaml`, `VERSION`, `CHANGELOG.md` | metadata and release notes | section 6.5 |

Release 4.0 adds a `deploy/` install path (`deploy/install.sh`, `deploy/systemd/*.in`), `config/*.example` templates, `pyproject.toml`, `Makefile` and `LICENSE` (Apache-2.0) with `NOTICE`; it carries the 3.2 to 3.8 changes in `CHANGELOG.md` and only the reviewed public-release edits to `helm-proxy-v2.py` and `lib/` (a split of the proxy into a Python package is not part of 4.0). The layout table and line ranges below describe 3.1. Function names are the stable handle across that change; line numbers are not.

### 2.1 Where things are in `helm-proxy-v2.py` (3.1 line ranges)

Use this to find code. Line numbers will drift; the section banner comments in the file (`# ====`) and the function names will not.

| Lines | Content |
|---|---|
| 1 to 360 | header, imports, token estimation, provider class, `sys.path` setup |
| 361 to 597 | `helm.conf` parsing helpers, metrics counters, Prometheus text |
| 598 to 1403 | cloud cascade: access lists, OpenRouter free rotation, prices and budget, lanes, priority resolution, `never_cloud` |
| 1404 to 2129 | cloud gate, operator approval file protocol, client-gone detection |
| 2130 to 2527 | `class WaitingRoom` |
| 2528 to 2928 | pressure (phase 1), Ollama saturation |
| 2929 to 3901 | thermal thresholds, `/proc` readers, sampler, incident journal |
| 3902 to 5064 | `class ThermalGate`, thermal admission and defer, memory roster |
| 5065 to 6108 | isolation modes |
| 6109 to 6694 | pressure state, 429 defer, live tracking |
| 6695 to 7803 | lounges: deadlines, hold loop, database writer |
| 7804 to 8149 | checked bags |
| 8150 to 8726 | status bodies |
| 8727 to 8960 | `identify`, `log_line`, config loading, `reload_config` |
| 8961 to 9110 | GPU checks |
| 9111 to 9821 | `classify`, semantic names, identity headers, cloud lane, route validation |
| 9822 to 10164 | `pick_tier_chain`, sampling options |
| 10165 to 10749 | `dispatch`, timeouts |
| 10750 to 11219 | embedding pool, channels |
| 11220 to 12193 | memory-fit admission |
| 12194 to 12697 | memory relief |
| 12698 to 13137 | residency reconciler |
| 13138 to 13997 | contiguous-memory gate |
| 13998 to 14540 | backends: Ollama, OpenRouter, MiniMax, claude_code |
| 14541 to 15105 | HF worker backend |
| 15106 to 15310 | `_route_validate`, `_route_core` |
| 15311 to 16471 | `class Handler`: `do_GET`, `do_POST`, `do_DELETE`, the endpoint handlers |
| 16472 to 16888 | `_dispatch_with_fallback`, tool-call and response translation |
| 16889 to 17270 | Ollama hang monitor |
| 17271 to 17463 | bridge listener, `_sighup`, `main()` |

The file shares one module-level namespace: counters, locks and caches are globals (about 230 module-level constants and default dictionaries). That is why the tests extract functions rather than import the module (section 4).

## 3. Dependencies and configuration

| Dependency | Version | Needed for | Where |
|---|---|---|---|
| Python | 3.12 in production | everything | |
| PyYAML | any recent | YAML config | `_load_yaml_or_json` (lazy import) |
| `psycopg2` | any | lounge database writer | lazy import on first enable (`_lounge_db_import`) |
| `requests` | any | `telemetry/` only | |
| `pytest` | any recent | tests | |

There is no `requirements.txt` at any release; 3.1 also had no `pyproject.toml` (4.0 adds one, for dependencies, pytest and ruff settings only; no wheel is published). Configuration is documented in full in [CONFIGURATION](CONFIGURATION.md). The only secret names are `HELM_FORCED_MODEL_TOKEN`, `HELM_BRIDGE_TOKEN`, `OPENROUTER_API_KEY`, the cloud provider key named in `cloud_providers.*.key_env`, `HELM_LOUNGE_PG_URL`, `HELM_PRESI_BOT_TOKEN` (alias `AGENT_BOT_TOKEN`, `helm-proxy-v2.py:1723`). Never put a value in a config file or in a commit.

## 4. Running and testing

```bash
python3 -m pytest -q -p no:cacheprovider tests telemetry/tests     # everything
python3 -m pytest -q tests/test_helm148_cloud_gate.py              # one file
python3 -m pytest -q tests -k "memfit"                             # by name
```

### 4.1 How the suite works, and what it needs

- **The proxy is never imported by the tests.** Each test file parses `helm-proxy-v2.py` with `ast`, copies the functions and constants it needs into a fresh namespace together with fakes (`log_line` collects events, `_conf` is a dict, no sockets), and `exec`s that (`tests/test_helm_thermal_pressure.py:_load_namespace` is the pattern). A function that depends on a name nobody listed fails loudly (`missing from ...`). Consequence: **if you rename or move a function, the tests that extract it fail until you update their wanted-lists.** Search the tests for the function name before renaming.
- **Nothing may reach a real service.** `tests/conftest.py` states the rule: no test may touch HELM on its port, Ollama, or a database; a test that does is a defect.
- **Per-test time cap.** `tests/conftest.py` kills any test that runs longer than `HELM_TEST_TIMEOUT_S` seconds (default 60) with `SIGALRM`; `@pytest.mark.timeout(n)` overrides one test, `HELM_TEST_TIMEOUT_S=0` disables the cap. A previous hang over 600 s motivated it.
- **Tests that read the shipped routes file** use `tests/_shipped_config.py:shipped_tiers`, which ignores temporary `TEST_*` tiers and requires any pool tier (`base_url`) to set `backend`.
- **Skipped tests.** Tests that need Postgres (for example `tests/test_lounge_db_integration.py`, `telemetry/tests/test_ingest_integration.py`) skip unless you supply a DSN in `HELM_LOUNGE_TEST_PG_URL`; the round trip runs in a rolled-back transaction. The 36 skips in the measured run (`pytest -rs`) were: 32 in `telemetry/tests/test_ingest_integration.py` ("isolated PostgreSQL DSN required"), 1 in `tests/test_lounge_db_integration.py` (`HELM_LOUNGE_TEST_PG_URL` not set), and 3 whose code path is switched off in 3.1: two in `tests/test_helm148_cloud_gate.py` (the WaitingRoom-timeout cloud escape, commented out because waiting no longer times out) and one in `tests/test_helm175_hf_worker.py` (a RED 429 refusal on the HF path, also commented out). A skipped test marks behaviour that exists in the file as dead code; do not delete those code blocks without reading the skip reason.

| Test family (files) | Covers |
|---|---|
| `test_helm148_cloud_gate`, `test_helm_permissions`, `test_helm_stage1`, `test_helm201_minimax` | cloud gate, app permissions, per-run governance, the named cloud lane |
| `test_helm_thermal_pressure`, `test_helm217_*`, `test_helm252_*`, `test_helm253_*` | thermal zones, gate, wait fields |
| `test_helm229_memfit`, `test_helm292_*`, `test_helm295_*`, `test_helm266_*`, `test_helm282_*`, `test_helm314_*` | memory fit, relief, layer budget, contiguous gate |
| `test_helm114_isolation` | isolation modes |
| `test_lounge_*`, `test_bags` | lounges, holds, writer, bags |
| `test_helm_channels`, `test_helm283_*`, `test_helm231_*`, `test_helm218_219` | channels, pools, embed pool |
| `test_helm240_*`, `test_helm250_*` | sampling options, token counts |
| `test_config_paths`, `test_r2_conf_example` | config resolution; the shipped `helm.conf.example` stays consistent with the code |
| `test_helm_status`, `test_helm_bypriority`, `test_repository`, `test_spend_tracker`, `test_openrouter_meter` | status views, monitor package |

One test, `tests/test_bags.py`, runs `git show b74b30b:helm-proxy-v2.py`, so it needs the full history of the repository; a shallow clone or a history rewrite breaks it.

### 4.2 Linter configuration

The project's internal practice is to run `ruff` with the rule set `S110,S112,E722,BLE001` (silent-exception detectors) on changed files. 3.1 shipped no `ruff` configuration; 4.0 puts the rule set in `pyproject.toml`. Run it by hand or with `make lint`: `ruff check --select S110,S112,E722,BLE001 helm-proxy-v2.py lib`. (I did not run it for this guide.)

## 5. Debugging

### 5.1 The log

Every decision is a JSON line in `HELM_LOG` (and on stdout). Fields common to route events: `ts`, `event`, `agent_id`, `id_source`, `app_id`, `priority`, `classification`, `lane`, `tier`, `provider`, `model`, `status`, `latency_ms`, `attempts`, `wr_wait_ms`, `gate_wait_ms`, `gate_scope`, `lounge`, `deadline_s`, `tokens_prompt`, `tokens_completion`.

```bash
# the last routing decisions
tail -n 200 /var/log/helm/route.jsonl | grep -v thermal_sample | python3 -c '
import sys, json
for l in sys.stdin:
    e = json.loads(l)
    if e.get("event") in ("route","legacy_route","legacy_generate","embed","embed_fail"):
        print(e["ts"][11:19], e["event"], e.get("agent_id"), e.get("priority"), e.get("tier"), e.get("status"), e.get("latency_ms"))'
```

Gate events worth knowing: `cloud_gate_refused` (with `reason`), `semantic_resolution`, `route_validation_soft_violation`, `config_loaded`, `routes_missing`, `helm_conf_bad_value`, `memfit_*`, `contig_*`, `helm_isolation_*`, `lounge_*`, `bag_*`, `client_gone`, `thermal_sample` (very frequent when the zone is hot; filter it out).

### 5.2 Questions and the quickest answer

| Question | Command |
|---|---|
| Which model will serve task X for caller Y? | `curl 'localhost:18790/rationale?classification=X&agent=Y'` |
| Did my config reload take? | `curl localhost:18790/reload` then `/rationale` |
| Why was I refused? | read `X-HELM-*` headers and the error body; then `grep cloud_gate_refused` or the `error_id` in the log |
| Is it hot, full, or just busy? | `curl localhost:18790/v1/pressure` (`state`, `thermal_state`, `memfit`, `queue_depth`) |
| Who is hammering it? | `curl 'localhost:18790/callers?window_s=3600'` |
| Is a request stuck? | `/waiting-room` (`waiting`, `inflight`) and `/v1/lounges` (`held`) |
| What does the error code mean? | [ERROR_CATALOG.md](ERROR_CATALOG.md) |

### 5.3 Common development failures

| Symptom | Cause |
|---|---|
| a test fails with `missing from ...: [...]` | you renamed or removed a function a test extracts; update the test's wanted-list |
| the proxy exits on start with `[HELM Phase2] REFUSING ...` | `HELM_BRIDGE_BIND` is `0.0.0.0` or not an address on this machine; or set without `HELM_BRIDGE_TOKEN` |
| `/route` returns the backend body but `X-Helm-Attempts: 2` | a refused cloud tier counted as an attempt; look for `cloud_gate_refused` |
| config edit has no effect | you edited `helm.conf` with an inline `#` comment (it became part of the value), or forgot `/reload` |
| thermal numbers look wrong in dev | your machine has real thermal zones and the signal is on; set `HELM_PRESSURE_THERMAL_ENABLED=false` |

## 6. Making changes

### 6.1 Changes that need no code

Most changes are configuration: a new model for a task (`tiers:`), a new kind of work (`classifications:`), a new size name (`semantic_models:`), a caller's priority (`helm-priorities.yaml`). Edit, `GET /reload`, check `/rationale`. Keep the old value in a comment next to the new one with a date; the reference deployment's routes file does this on every tier.

### 6.2 Adding an endpoint or a gate

- **An endpoint** is a branch in `Handler.do_GET` or `do_POST` (`helm-proxy-v2.py:15367` and `:15751`). Read-only status endpoints must not call a model, must be cheap, and should clamp their query parameters (see `/callers`).
- **A gate** (anything that can refuse or delay a request) follows the pattern the existing gates share. Check each point before you open a change:
  1. a kill switch that works by `helm.conf` edit plus `/reload`, with a stated "off equals the previous release" behaviour;
  2. defaults defined once in a `_*_DEFAULTS` dictionary and read through the same `env > helm.conf > default` helper as its neighbours (`_pressure_conf_num`, `_memfit_conf`, `_lounge_*`);
  3. a distinguishable failure: a refusal returns a shaped body with an `error`, a `reason` and, if the caller can retry, `Retry-After`; a gate that itself breaks logs the real exception, counts it, shows the count on `/v1/pressure`, and then **admits** (fails open) rather than blocking the platform. Never return an empty list, `None` or zero as the only failure signal;
  4. a status block on `/v1/pressure` so an operator can see it working;
  5. the request path never blocks on an external service that is optional (Postgres, a chat bot).
- **Memory-critical callers** (the memory roster) must keep working through every new gate. Add them to the test that asserts the roster is exempt.
- **Never hold a global lock while calling out** (Ollama, `nvidia-smi`, Postgres). The existing code takes data under the lock, releases it, then calls.

### 6.3 Tests for a change

A bug fix adds a regression test. A new gate adds tests for: the off switch, the refusal body, the memory-roster exemption, the failure path (the gate's own dependency is down), and a reload. Follow the AST-extraction pattern in a file next to the area you touch (`tests/test_helm292_memfit_swap_gate.py` is a good model), list every function and constant you need in the wanted-sets, and keep the namespace free of sockets.

### 6.4 Code-style conventions seen in the code

- Standard library only, apart from lazy optional imports (`yaml`, `psycopg2`).
- Comments carry the ticket id and the reason a rule exists, plus the rollback (for example "Rollback: delete this tier and `/reload`"). Keep that habit: the next reader cannot ask you.
- Numeric configuration readers must not swallow a bad value silently: use `_conf_bad_value` (logs `HELM-CONF-BAD-VALUE`).
- Request-path helpers are written not to raise; broad `except Exception` carries `# noqa: BLE001` plus a comment saying why it is safe.

### 6.5 Versioning and releases

Version lives in `VERSION` and `module.yaml`, and release notes in `CHANGELOG.md`. The rule used in the repository: bump by **0.1** for a small change or a few new features behind flags, by **1.0** for a breaking change, a rewrite or a new major capability (`CHANGELOG.md` entries 3.0 and 3.1 state it). Bump in the same commit as the change. Each `CHANGELOG.md` entry lists the change, the switch that undoes it, and the tests that cover it.

### 6.6 Git workflow

Not established as a public convention. The reference deployment ran the live service from a long-lived release branch (`helm-282-cache-flush`) and kept `main` stale; the 4.0 packaging plan resets that. Use short topic branches and small commits, one logical change per commit, and run the full suite before pushing.

## 7. Extending HELM: where to hook in

| Want to | Where |
|---|---|
| support another local backend | `dispatch` (`:10165`) picks a provider by `tier.provider`; add a `_call_<provider>` next to `_call_ollama` and teach `order_tiers_by_access` and the cloud gate whether it is local or cloud. The `provider != "ollama"` test in `dispatch` and `_provider_class` decide what counts as local; read both before adding one. |
| add a cloud provider to the named lane | `cloud_providers:` in routes, `_call_minimax` (`:14290`) as the model; OpenAI-compatible endpoints need only config |
| add a new priority policy | `_resolve_priority` (`:1504`) and `helm-priorities.yaml` |
| change how heat maps to limits | `_thermal_next_state`, `_thermal_limits_for` (`:4180`) |
| add a kind of request lane | `_apply_lane` (`:1406`) and `_validate_route_body`'s allowed lane names (the `lanes:` keys) |
