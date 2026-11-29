# Installing HELM

This page takes you from an empty Linux machine with Ollama on it to a running HELM that answers a first request. Budget about 20 minutes.

Related pages: [CONFIGURATION](CONFIGURATION.md) (every setting), [API](API.md) (every endpoint), [Operations](HELM_OPERATIONS.md) (running it).

> **Which release this page describes.** The installer (`deploy/install.sh`), the unit templates (`deploy/systemd/*.in`) and the config templates (`config/*.example`) are new in release 4.0. I ran that installer in user mode against a scratch prefix to write this page (`--no-systemd --no-sudoers --no-ollama-check`) and it behaved as described. I did **not** run its root, systemd and sudoers steps, so those parts are described from reading the script. On a checkout of the 3.1 commit the same files exist without the `.example` suffix and without the installer; section 9 (manual install) covers that case. Paths such as `/opt/helm` are the installer's defaults; every path is configurable.

## 1. What HELM needs

| Requirement | Needed for | Notes |
|---|---|---|
| Linux, x86-64 or ARM64 | everything | HELM reads `/proc` and `/sys` for memory and temperature. macOS and Windows are not supported. |
| Python 3.12 | everything | The reference deployment runs 3.12. The code uses 3.10+ syntax (`dict \| None`); older than 3.12 is untested. |
| Ollama | local models | Any recent Ollama reachable over HTTP. HELM talks to `/api/chat`, `/api/embed`, `/api/ps`, `/api/tags`, `/api/show`. The minimum version is not established. |
| PyYAML (`python3 -c "import yaml"`) | reading `*.yaml` config | The proxy imports it lazily. Without it, it looks for an adjacent `.json` file instead and raises an error if there is none (`_load_yaml_or_json`, `helm-proxy-v2.py:8863`). Install it. |
| `systemd` | running as a service | Optional. You can run HELM under any supervisor. |
| PostgreSQL 16 and `psycopg2` | lounge database, checked bags, telemetry | **Optional.** HELM runs fully without it; those features ship off. |
| `nvidia-smi` | GPU process checks | Optional. Used only for the `BLOCK_USERS` policy and isolation contamination checks. |
| `sudo` rules for two helper scripts | contiguous-memory gate | **Only for GB10 unified-memory machines.** Skip it elsewhere and set `HELM_CONTIG_ENABLED=false`. |

HELM has no third-party Python dependency beyond PyYAML. The proxy is a single file built on `http.server` (`helm-proxy-v2.py`).

**Hardware note.** HELM was built and tuned on an NVIDIA DGX Spark class machine (128 GB unified memory). Its temperature thresholds and memory-pressure gates assume that hardware. On a different machine, plan to either retune them or turn them off; section 3.1 shows how and [CONFIGURATION](CONFIGURATION.md) lists every number.

## 2. Install with the installer

```bash
sudo useradd --system --home /opt/helm --shell /usr/sbin/nologin helm
git clone <your-helm-repo-url> helm-src && cd helm-src
deploy/install.sh --dry-run                      # prints every command, runs none
sudo deploy/install.sh                           # applies it
sudo chown -R helm:helm /opt/helm/config         # see note below
```

`<your-helm-repo-url>` is the URL of the published HELM repository. Without `--no-systemd` the installer creates the service user if it is missing (step 5b) and chowns the config directory and `PREFIX/data` to it (not with `--in-place`). Creating the user first, as above, and the `chown` line are harmless if repeated: the proxy writes `helm-state.json` and, when you use isolation, `helm-isolation.json` into the config directory, so the service user must own it.

What `install.sh` does, in order (each step prints what it did, or `kept`):

| Step | Action |
|---|---|
| 1 preflight | needs Python 3.12 with `yaml`, and `rsync` for a copy install; checks Ollama is reachable on `OLLAMA_HOST:OLLAMA_PORT` unless `--no-ollama-check` |
| 2 files | copies the checkout to `--prefix` (default `/opt/helm`), excluding `.git`, `tests`, `_work_`, `data`, `*.bak-*`; `--in-place` uses the checkout itself |
| 3 config | copies each `config/*.example` to `<prefix>/config/<name>` **only if that file is absent**; it never overwrites your files |
| 4 log dir | creates `--log-dir` (default `/var/log/helm`), mode 750, owned by the service user |
| 5 env file | copies `deploy/helm-proxy.env.example` to `--env-file` (default `/etc/helm/helm-proxy.env`), mode 600, only if absent; the file lists secret **names** with empty values |
| 6 units | renders `deploy/systemd/*.in` into `/etc/systemd/system`, runs `daemon-reload`, `enable helm-proxy` (not the digest, warm and thermal-collector units) |
| 6b sudoers | installs the two contiguous-memory helper scripts and sudoers rules (GB10 hardware only; skip with `--no-sudoers`) |
| 7 verify | prints the commands to start and check it. **It never starts or restarts a unit.** |

Options: `--prefix DIR --user NAME --group NAME --config-dir DIR --log-dir DIR --env-file FILE --python PATH --sbin-dir DIR --in-place --no-systemd --no-sudoers --no-ollama-check --dry-run`. A second run changes nothing and says so: I re-ran it on the scratch prefix and it reported `rsync: 0 path(s) changed`, `kept` for every config file, the log directory and the env file, and `nothing to do (already installed)`.

Default layout after install:

| Path | Contents |
|---|---|
| `/opt/helm/` | the code (`helm-proxy-v2.py`, `lib/`, `helm_monitor/`, ...) |
| `/opt/helm/config/` | **your** config files, copied from the templates; edit these |
| `/etc/helm/helm-proxy.env` | secrets (names only until you fill them) |
| `/var/log/helm/` | `route.jsonl` (events) and `proxy.log` (process output) |
| `/etc/systemd/system/helm-proxy.service` | the unit |

To try it without touching the system, give every path a scratch location and skip systemd:

```bash
deploy/install.sh --prefix /tmp/helm-try/helm --user "$(id -un)" --log-dir /tmp/helm-try/log \
  --env-file /tmp/helm-try/helm-proxy.env --no-systemd --no-sudoers --no-ollama-check
```

## 3. Edit the configuration

HELM reads seven files from one directory, `$HELM_CONFIG_DIR` (the installer sets it to `<prefix>/config` in the unit; the code default is `/srv/helm/config`, `lib/config_paths.py:DEFAULT_CONFIG_DIR`).

| File | Purpose | Required? |
|---|---|---|
| `helm.conf` | daemon settings, `KEY=VALUE` | needed in practice (port, Ollama address) |
| `helm-routes.yaml` | classifications, tiers, semantic model names | **required**: with no tiers every request fails |
| `helm-priorities.yaml` | per-caller priority, `never_cloud`, memory roster | optional (callers default to P6) |
| `helm-apps.yaml` | per-app cloud preference | optional (default: local only) |
| `helm-model-prices.yaml` | price map for cost caps | optional |
| `helm-state.json` | forced-model state | optional; the proxy writes it |
| `agent-flags.yaml` | which callers count as "VP-class" for forced-model scope | optional |

**The templates the installer copies are the reference deployment's files, not a starter kit.** `helm-routes.yaml` names about 20 models you do not have, defines tiers for that deployment's callers, and enables features tuned for its hardware. `helm.conf.example` ships `CLOUD_MASTER=false` and no chat id (`PRESI_CHAT_ID` is empty); it still carries thermal thresholds for one machine. Replace both files with the minimal versions below, then grow them.

### 3.1 `helm.conf`

`helm.conf` is parsed as bare `KEY=VALUE` lines. A `#` comment is allowed only on its own line. An inline comment after a value becomes part of the value (`_parse_kv_conf`, `helm-proxy-v2.py:8847`).

```ini
# /opt/helm/config/helm.conf   (replace the copied file with this)
OLLAMA_HOST=127.0.0.1
OLLAMA_PORT=11434
PROXY_PORT=18790
WAITING_ROOM_CAP=4

# Cloud stays off until you decide otherwise (the shipped example also ships it off).
CLOUD_MASTER=false

# Turn these off unless your hardware matches the reference machine, and unless you want HELM to restart Ollama itself.
HELM_PRESSURE_THERMAL_ENABLED=false
HELM_CONTIG_ENABLED=false
HELM73_RESTART_ENABLED=false
```

Notes on these keys:

- `OLLAMA_HOST` and `OLLAMA_PORT`: every path, embeddings included since 4.0 (HELM-329), reads them from `helm.conf`. Before 4.0 the embeddings handler read them from the process environment.
- `WAITING_ROOM_CAP`: slots per model. The code default is 6. Match it to your Ollama `OLLAMA_NUM_PARALLEL`. A cap above Ollama's own parallelism puts a hidden queue back inside Ollama, where priorities cannot reorder it.
- `HELM_PRESSURE_THERMAL_ENABLED=false`: with temperature sensing off, HELM reports `GREEN` and enforces no box-wide limit. If you leave it on and `/sys/class/thermal` has no readable zone (many VMs), the state is `UNKNOWN` and the box-wide limit becomes 1 (`HELM_THERMAL_LIMIT_UNKNOWN`), which serialises everything.
- `HELM_CONTIG_ENABLED=false`: skips the GB10-specific contiguous-memory gate.
- **Memory-fit gate (on by default).** Before a cold model load HELM requires `HELM_MEMFIT_RESERVE_GB` (default **10 GB**) to stay available after the load, plus swap and memory-pressure checks. On a machine with little RAM that defers most loads (`503 HELM_MEMFIT_DEFER`). Lower `HELM_MEMFIT_RESERVE_GB` to what your machine can spare, or set `HELM_MEMFIT_ENABLED=false` to admit loads blind and rely on Ollama's own limits. The gate was tuned on a 128 GB machine; I could not test it on small hardware.
- **Ollama hang monitor.** `HELM73_RESTART_ENABLED` defaults to false (HELM-329): the monitor detects and records incidents but never restarts Ollama. Set `HELM73_RESTART_ENABLED=true` only if you want HELM to restart `ollama.service` through `sudo -n` (needs a sudoers grant; without one the restart fails loudly).

### 3.2 A minimal `helm-routes.yaml`

This file was run against the proxy of this release with a stub Ollama and answers `/route`, `/v1/chat/completions`, `/api/chat`, `/api/generate`, `/v1/embeddings` and `/rationale` correctly. Replace the two model names with models you have pulled (`ollama pull <name>`).

```yaml
# /opt/helm/config/helm-routes.yaml   (replace the copied file with this)
classifications:
  triage:
    description: Short answers, classification, quick replies
    local_tier: LOCAL_SMALL
  drafting:
    description: Writing and general chat. Also the fallback for unknown task types.
    local_tier: LOCAL_MAIN
  synthesis:
    description: Multi-step reasoning and long summaries
    local_tier: LOCAL_MAIN
  coding:
    description: Code generation and review
    local_tier: LOCAL_MAIN

tiers:
  LOCAL_SMALL:
    provider: ollama
    model: llama3.2:3b
    context_window: 8192
  LOCAL_MAIN:
    provider: ollama
    model: qwen3:8b
    context_window: 16384

semantic_models:
  helm/small:
    classification: triage
    description: smallest, fastest model
  helm/large:
    classification: synthesis
    description: strongest general model
  helm/coder:
    classification: coding
    description: code model
  helm/embed:
    embed_model: nomic-embed-text      # must be an embedding model you have pulled

spark_only: true    # local-only switch. The name is historical; true = never call a cloud provider.
```

What each block does is explained in [CONFIGURATION](CONFIGURATION.md). Three details matter on day one:

- The `coding` classification in the reference file carries `prefer: claude_code`. That puts a file-based "Claude Code job" tier first in every coding chain. Unless you run a job poller for it, omit `prefer` and the `claude_code:` block, as above.
- `context_window` is injected into Ollama calls as `num_ctx`. Set it to what you want each tier to run at.
- A tier with a model that is not installed fails at request time, not at startup. Check with `GET /models`.

### 3.3 Secrets

Secrets never go in a config file. The installer created `/etc/helm/helm-proxy.env` (mode 600) listing two names with empty values, `HELM_PRESI_BOT_TOKEN` and `HELM_LOUNGE_PG_URL`. Add any other `NAME=value` lines you need with `sudoedit /etc/helm/helm-proxy.env`. systemd loads the file into HELM's process environment and **refuses to start the unit if the file is missing**.

You need none of them for a local-only install. Names HELM reads (never commit values):

| Name | Purpose |
|---|---|
| `HELM_FORCED_MODEL_TOKEN` | bearer token for `/forced-model/*` and `/isolation/activate`; with it unset those endpoints always answer 401 |
| `OPENROUTER_API_KEY` | enables OpenRouter tiers |
| `MINIMAX_CN_API_KEY` | or whatever `cloud_providers.minimax.key_env` names; enables the named cloud lane |
| `HELM_BRIDGE_TOKEN` | bearer token for the optional bridge listener |
| `HELM_LOUNGE_PG_URL` | Postgres URL for the lounge database; **process environment only**, never in `helm.conf` |
| `HELM_PRESI_BOT_TOKEN`, `HELM_PRESI_CHAT_ID` | optional chat bot for notifications (the cloud-escape approval it was built for is inactive in 3.1) |

## 4. Run it once in the foreground (optional but recommended)

Run it as the service will, so problems show up before systemd hides them. With the installer's layout:

```bash
sudo -u helm env \
  HELM_CONFIG_DIR=/opt/helm/config \
  HELM_LOG=/var/log/helm/route.jsonl \
  HELM_ISOLATION_STATE=/opt/helm/config/helm-isolation.json \
  OLLAMA_HOST=127.0.0.1 OLLAMA_PORT=11434 \
  python3 /opt/helm/helm-proxy-v2.py
```

Why those variables: `HELM_LOG` defaults to `/tmp/helm.log`, and `HELM_ISOLATION_STATE` defaults to `/srv/helm/config/helm-isolation.json`, a path that does not exist on your machine. The installed unit sets `HELM_CONFIG_DIR`, the per-file paths, `HELM_LOG` and `HELM_ISOLATION_STATE` for you. The thermal-incident and lounge-spool paths default under `/var/log/helm`, which matches the installer's log directory.

HELM prints one JSON line per event to stdout and to `HELM_LOG`. You should see `config_loaded` with your classifications and tiers, then `startup` with `"bind": "127.0.0.1"`. Stop it with Ctrl-C.

## 5. First request and verification

In a second terminal:

```bash
# 1. Liveness. Note: the path is /healthz. /health does not exist and answers 404.
curl -s http://127.0.0.1:18790/healthz

# 2. Which tier would serve a task type? No model is called.
curl -s 'http://127.0.0.1:18790/rationale?classification=triage&agent=smoke'

# 3. What HELM knows about: tiers, installed Ollama models, channels.
curl -s http://127.0.0.1:18790/models

# 4. A real request, by semantic name.
curl -s http://127.0.0.1:18790/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-HELM-Agent: smoke' \
  -d '{"model":"helm/small","messages":[{"role":"user","content":"Say hello in five words."}]}'

# 5. An embedding.
curl -s http://127.0.0.1:18790/v1/embeddings \
  -H 'Content-Type: application/json' \
  -d '{"model":"helm/embed","agent_id":"smoke","input":"hello"}'
```

Expected:

| Check | Pass looks like |
|---|---|
| `/healthz` | `{"ok": true, ..., "isolation_mode": "TRAFFIC", "forwarding": "on", ...}` |
| `/rationale` | `"primary": "LOCAL_SMALL"` and a one-entry `resolved_chain` |
| `/models` | `tiers` lists your tiers; `ollama_installed` lists your Ollama models |
| chat | an OpenAI-shaped `chat.completion` with a `_helm` object; response headers `X-HELM-Pressure-State`, `X-HELM-Isolation` |
| embeddings | an OpenAI-shaped `list` with `data[].embedding` |

Response shapes with full examples are in [API](API.md).

**If something is wrong:**

| Symptom | Cause | Fix |
|---|---|---|
| `500 {"error": "no tier resolved"}` on chat or generate, or `503 forced_model_unavailable_fail_closed` on `/route` | routes file missing or empty; no tier for the classification | check `HELM_CONFIG_DIR`; look for a `routes_missing` line in the log |
| `502 ollama_unreachable` | wrong `OLLAMA_HOST`/`OLLAMA_PORT` | fix in `helm.conf` and `GET /reload` |
| Chat works, embeddings hang about 60 s then 502 | on releases before 4.0 the embeddings handler read `OLLAMA_PORT` from the process environment | upgrade to 4.0, or export `OLLAMA_HOST` and `OLLAMA_PORT` in the service environment |
| `503 HELM_MEMFIT_DEFER` (`reason: swap_low` or `psi_high`) | memory-fit gate thinks the load will not fit | see [Operations](HELM_OPERATIONS.md#44-memory-defer); relax `HELM_MEMFIT_*` or free memory |
| requests wait a very long time, or end `504 HELM_DEADLINE` after 900 s | temperature signal on and the zone limit is 0 or 1 (a hot machine, or no readable thermal zone) | check `/v1/pressure` `thermal_state`; set `HELM_PRESSURE_THERMAL_ENABLED=false`, or tune thresholds |
| `400 unknown_semantic_model` | `helm/<name>` not in `semantic_models` | the body lists valid names |
| `403 cloud_refused` | you asked for `helm/cloud` with no provider key | expected on a local-only install |

## 6. Run it as a service

The installer already wrote and enabled the unit. Start it (the installer never does):

```bash
sudo systemctl start helm-proxy && sleep 2
systemctl is-active helm-proxy                  # active
curl -s http://127.0.0.1:18790/healthz
sudo journalctl -u helm-proxy -n 20 --no-pager
tail -n 5 /var/log/helm/route.jsonl             # the event log is being written
```

The rendered unit (`/etc/systemd/system/helm-proxy.service`, from `deploy/systemd/helm-proxy.service.in`) runs `/usr/bin/python3 /opt/helm/helm-proxy-v2.py` as the service user with `Restart=always`, `ExecReload` sending `SIGHUP` (reload config, the same as `GET /reload`), `EnvironmentFile=/etc/helm/helm-proxy.env`, and these variables: `PYTHONPATH=/opt/helm`, `HELM_CONFIG_DIR`, one `HELM_*` path per config file, and `HELM_LOG=/var/log/helm/route.jsonl`. Output goes to `/var/log/helm/proxy.log`.

**Add the isolation state path.** The unit does not set `HELM_ISOLATION_STATE`, so a restart would look for the persisted isolation override at a path under `/srv/helm` that does not exist on your machine. Add a drop-in:

```bash
sudo systemctl edit helm-proxy      # then add the two lines below and save
```

```ini
[Service]
Environment=HELM_ISOLATION_STATE=/opt/helm/config/helm-isolation.json
```

```bash
sudo systemctl restart helm-proxy
```

The `EnvironmentFile` must exist: systemd refuses to start the unit if it is missing, which is intended (a missing secrets file should not silently start a half-configured proxy). It also drops `OLLAMA_HOST` and `OLLAMA_PORT` from the environment; the defaults (`127.0.0.1`, `11434`) apply to the embeddings path, which is correct for a default Ollama. If yours differs, add them to the drop-in as well as to `helm.conf`.

**Rotate the logs.** `route.jsonl` grows without bound. Add a `logrotate` rule for `/var/log/helm/*.jsonl` and `/var/log/helm/proxy.log` with `copytruncate`. (HELM opens the log for each append, so rotation by rename also works. I did not test the logrotate rule.)

## 7. Point your applications at HELM

| Your client speaks | Base URL | Notes |
|---|---|---|
| OpenAI chat | `http://127.0.0.1:18790/v1` (path `/chat/completions`) | set `model` to `helm/small`, `helm/large`, `helm/coder` |
| OpenAI embeddings | `http://127.0.0.1:18790/v1` (path `/embeddings`) | `model: helm/embed` |
| Ollama chat or generate | `http://127.0.0.1:18790` (`/api/chat`, `/api/generate`) | `model: helm/...`; `stream: true` is accepted but ignored |
| Anything else | `POST /route` | the native interface; see [API](API.md) |

**Tell HELM who is calling.** Send `X-HELM-Agent: <name>` (or `agent_id` in the body) and, if you want a non-default priority, `X-HELM-Priority: 1..7`. An unnamed request is labelled with a fallback identity, counted as "unattributed", and given priority 6.

**Streaming is not supported.** A request with `"stream": true` is served, but HELM forces `stream: false` towards the backend (`helm-proxy-v2.py:14075`) and returns the whole reply as one JSON body.

HELM binds loopback only. To reach it from containers or other hosts, use the bridge listener (`HELM_BRIDGE_BIND`, `HELM_BRIDGE_TOKEN`, `HELM_BRIDGE_ALLOW_CIDR`, see [CONFIGURATION](CONFIGURATION.md#network-bindings)) or put a reverse proxy in front.

## 8. Optional extras

| Extra | When you want it | Where |
|---|---|---|
| Ollama pools (extra `ollama serve` processes on other ports) | you want a small fast model with many parallel slots separate from your big model | `deploy/ollama-pools/` (`ollama-pool@.service`, `pool-*.env`, README) |
| Embedding channels | one embedding model spread across several pool processes | `channels:` in routes, see [CONFIGURATION](CONFIGURATION.md#channels) |
| Postgres lounge database and checked bags | durable queue, `/v1/bags` | `sql/003_lounge.sql`, then `sql/003_lounge_role.sql` as a Postgres superuser (it also creates the reporting role `bi_ro` as `NOLOGIN` with no credential when missing; an existing `bi_ro` is left alone), [CONFIGURATION](CONFIGURATION.md#lounges-deadlines-and-bags) |
| Cloud providers | OpenRouter free tier, or a named cloud lane | [CONFIGURATION](CONFIGURATION.md#cloud-lanes-and-policy-gates) |
| Telemetry loader | route log into Postgres | `telemetry/` (reference-deployment-specific; **unsupported outside the reference deployment**) |
| Route-events table | the table the telemetry loader writes (and `status/null_events.py` reads) | `psql "$DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction -f sql/005_route_events.sql` (idempotent, creates the `helm` schema if absent; `sql/005_route_events_down.sql` drops it). `install.sh` copies the file but never runs SQL |
| Other telemetry tables | `eviction_events`, `pressure_samples`, `ingest_state`, `residency_snapshots` (loader and residency poll) | `psql "$DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction -f sql/006_telemetry_tables.sql` (idempotent; `_down` drops them) |
| Operator UI | browser status page | `status/` (reference-deployment-specific; unsupported outside the reference deployment) |

**Database files, apply order (4.0).** `sql/001` to `sql/006` are all tracked; `003` to `006` each have a `_down` file (`001` and `002` do not). Apply in numeric order; `install.sh` copies them but never runs SQL. `001_create_tables.sql` is the SQLite monitor schema, not Postgres. `002`, `003_lounge`, `005` and `006` begin with `CREATE SCHEMA IF NOT EXISTS helm;` and are idempotent, so an empty database works. `003_lounge_role.sql` runs as a Postgres superuser (no extra `-v` values) and is needed only with the lounge database. The `004_*` files are only for the optional Outbound status panel: they need the client's own `run`, `job` and `outbound_pressure` tables in the schema you pass with `-v schema=...` (and `-v ro_password=...` for the role file), so skip them otherwise. Read each file's header. The `_down` files drop tables and their data: do not run them on a database you want to keep.

**Telemetry database address (4.0).** The telemetry scripts read `POSTGRES_URL` from the environment, else the variable named by `HELM_TELEMETRY_DSN_VAR` (default `HELM_TELEMETRY_DSN`) in the file `HELM_TELEMETRY_ENV_FILE` (default `/etc/helm/telemetry.env`). A file that only has the older `POSTGRES_URL=` key still works and prints one warning naming the keys. Details: [CONFIGURATION](CONFIGURATION.md#telemetry-database-address).

**Deprecated names (4.0).** `LOCAL` in `llm_access` and `local_only` in the routes file are still accepted with a one-time warning; use `FORGE` and `spark_only` in new files.

## 9. Manual install (no installer)

Use this on a checkout of the 3.1 commit, or if you cannot use the installer. It produces the same layout.

```bash
sudo useradd --system --home /opt/helm --shell /usr/sbin/nologin helm
sudo git clone <your-helm-repo-url> /opt/helm
sudo install -d -o helm -g helm -m 750 /opt/helm/config /var/log/helm /etc/helm
sudo chown -R helm:helm /opt/helm
# On 3.1 the config files have no .example suffix; copy them (then replace helm.conf and
# helm-routes.yaml with the minimal versions in section 3):
sudo -u helm cp /opt/helm/config/helm-priorities.yaml /opt/helm/config/helm-apps.yaml \
   /opt/helm/config/helm-model-prices.yaml /opt/helm/config/helm-state.json \
   /opt/helm/config/agent-flags.yaml /opt/helm/config/
sudo install -m 600 -o helm -g helm /dev/null /etc/helm/helm-proxy.env
```

Then write `helm.conf` and `helm-routes.yaml` from section 3, run it in the foreground (section 4), and create a systemd unit modelled on the one in section 6 (`User=helm`, `ExecStart=/usr/bin/python3 /opt/helm/helm-proxy-v2.py`, the `Environment=` lines listed there including `HELM_ISOLATION_STATE`).

**Known issue on a manual install.** The proxy executes `sys.path.insert(0, "/srv/helm")` at two places (`helm-proxy-v2.py:168` and `:382` at 4.0; `:344` at 3.1). If a *different* HELM checkout exists at `/srv/helm` on your machine, its `lib/` would shadow yours. Do not create `/srv/helm`. These two literals are still present at 4.0 (the CHANGELOG lists their removal as Phase B). The alert-module path is no longer hard-coded: it is added only when you set `HELM_ALERTLIB_PATH`.

## 10. Upgrade, rollback, uninstall

- **Upgrade.** In your source checkout: `git pull`, read `CHANGELOG.md`, run `python3 -m pytest -q tests`, then `sudo deploy/install.sh` again (idempotent; it copies the new code and **keeps** your config files) and `sudo systemctl restart helm-proxy`. A restart is a short outage: requests in flight are lost (checked bags survive, because they are in Postgres). New config keys appear in the new `config/*.example`; diff them against your files.
- **Hot changes.** Config changes need no restart: `curl http://127.0.0.1:18790/reload`.
- **Rollback.** Check out the previous tag in your source checkout, run `sudo deploy/install.sh`, restart. Kill switches in `helm.conf` plus `/reload` undo most newer features without a restart; each is listed in [CONFIGURATION](CONFIGURATION.md#15-kill-switches).
- **Extra refused directories (`HELM_REFUSE_DIRS`).** `install.sh` and `uninstall.sh` refuse `/`, top-level directories, system directories, `$HOME` and a few more as a `--prefix`. Set `HELM_REFUSE_DIRS` to a colon-separated list of absolute paths to add your own (exact matches, for example a shared tree you never want HELM installed into). Default: empty, nothing extra is refused. `sudo` drops an exported variable, so `export HELM_REFUSE_DIRS=...` followed by `sudo ./deploy/install.sh` silently does nothing; pass it on the sudo line: `sudo HELM_REFUSE_DIRS=/path/a:/path/b ./deploy/install.sh ...` (same for `uninstall.sh`).
- **Uninstall.** `deploy/uninstall.sh --prefix /opt/helm` removes only what `deploy/install.sh` recorded in `/opt/helm/.helm-install-manifest`; without that manifest it refuses and touches nothing. Add `--dry-run` first. By default config, data, logs and the env file are kept; `--purge` removes them, after copying any file you edited to `<file>.helm-purged-<timestamp>` next to it. If a unit, sudoers file or helper no longer matches what the installer wrote, the run stops with exit 66; `--skip-changed` keeps those files and removes the rest.

### Existing installation

`deploy/install.sh` never overwrites a unit, drop-in, sudoers file or root helper it did not write itself. If one exists (for example a hand-maintained `helm-proxy.service`), it exits 67 before writing anything and names the files. Move them aside after keeping a copy, or run with `--no-systemd` / `--no-sudoers` to skip that step. With `--in-place` (the prefix is your checkout) the installer does not change ownership of the checkout, the config directory or `data/`; do that yourself if the service user differs. The sudoers file names the installer writes are `helm-compact` and `helm-flush`; if you already granted the same commands under other file names, you will end up with two grants, so remove the older ones.
