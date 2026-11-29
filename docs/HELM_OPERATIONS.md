# HELM Operations Runbook (OPS)

For the person who keeps HELM running. Version described: 4.0. The procedures were written and checked at 3.1; 4.0 is 3.8 plus packaging work, and sections 1 to 8 were not re-run at 4.0 except where section 9 says so. Companion documents: [INSTALL](INSTALL.md), [CONFIGURATION](CONFIGURATION.md), [API](API.md), [PRD](HELM_PRD.md), [Developer Guide](HELM_DEVELOPER_GUIDE.md).

Conventions: commands assume the layout from [INSTALL](INSTALL.md) (`/opt/helm`, config in `/opt/helm/config`, secrets in `/etc/helm/helm-proxy.env`, logs in `/var/log/helm`, service `helm-proxy`, port 18790). Adjust paths for your install. Where the repository does not establish a procedure, this runbook says **Not established** rather than inventing one.

## 1. Startup and shutdown

### 1.1 Startup order

1. Ollama (and any Ollama pools) running and answering on their ports.
2. HELM.
3. Your clients.

HELM starts without Ollama (chat then answers `502 ollama_unreachable`, embeddings `502`); order matters for your clients, not for HELM. The shipped unit declares `After=ollama.service`.

### 1.2 Pre-start checklist

| Check | Command | Pass |
|---|---|---|
| config directory readable by the service user | `sudo -u helm ls /opt/helm/config` | `helm.conf`, `helm-routes.yaml` present |
| routes file is valid YAML | `python3 -c "import yaml,sys; yaml.safe_load(open('/opt/helm/config/helm-routes.yaml'))"` | no output |
| environment file exists | `ls -l /etc/helm/helm-proxy.env` | mode 600, owned by the service user (systemd refuses to start the unit if it is missing) |
| log directory writable | `sudo -u helm touch /var/log/helm/route.jsonl` | no error |
| Ollama answers | `curl -s http://127.0.0.1:11434/api/tags` | JSON |
| every tier's model is installed | `ollama list` against `/models` after start | names match |

**Log-path failure is silent.** If `HELM_LOG` cannot be written, HELM keeps running and keeps printing events to stdout, but the log file stops growing and the views that read it (`/callers`, `/recent-activity`, `/processed-count-by-priority`) go empty (`log_line`, `helm-proxy-v2.py:8823`, swallows the write error). Check the file after every start.

### 1.3 Start, stop, restart

```bash
sudo systemctl start helm-proxy
sudo systemctl stop helm-proxy
sudo systemctl restart helm-proxy          # a short outage; prefer a reload when you can
curl -s http://127.0.0.1:18790/reload      # config reload, no outage
sudo systemctl reload helm-proxy           # same, by SIGHUP
```

What a restart costs:

- Requests in flight and requests waiting in queues are lost; clients see a closed connection and must retry.
- In-memory counters (`/metrics`, `/waiting-room`) reset to zero.
- Held requests are lost; with the lounge database on, their rows are marked `lost` and the callers retry.
- Checked bags survive (they are in Postgres) and are re-run, at least once, up to `HELM_BAGS_MAX_ATTEMPTS`.
- An isolation window in effect is restored from `helm-isolation.json` if still inside its TTL, and discarded if expired.
- HELM handles `SIGHUP` (reload) and Ctrl-C; `SIGTERM` ends the process without a graceful drain (`main`, `helm-proxy-v2.py:17412`). There is no "shutdown clean" guarantee under systemd stop.

**Prefer `/reload` to a restart.** Routing, priorities, thresholds and every kill switch change by reload. Only secrets, `HELM_LOUNGE_PG_URL`, the listen port and the bridge bind need a restart.

## 2. Health checks and status

| Check | Command | Healthy |
|---|---|---|
| process alive | `curl -s http://127.0.0.1:18790/healthz` | `"ok": true`, `"forwarding": "on"`, `"isolation_mode": "TRAFFIC"` |
| real work path | `curl -s -m 60 http://127.0.0.1:18790/v1/chat/completions -H 'X-HELM-Agent: healthcheck' -d '{"model":"helm/small","messages":[{"role":"user","content":"ok"}]}'` | a `chat.completion`. It queues like any caller (priority 6 unless you register `healthcheck`), so a probe that times out under load is itself a signal. Use a client timeout longer than your slowest tier's cold-load time. |
| pressure | `curl -s http://127.0.0.1:18790/v1/pressure \| python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["state"], d["queue_depth"], d["running"])'` | `GREEN`, queue 0 |
| tiers resolve | `curl -s 'http://127.0.0.1:18790/rationale?classification=triage&agent=healthcheck'` | `primary` is your tier |
| Ollama and models | `curl -s http://127.0.0.1:18790/models` | `ollama_installed` lists your models |
| unit state | `systemctl is-active helm-proxy` | `active` |

`/healthz` answers `ok: true` whenever the process is up, **including when Ollama is down**. It is a liveness check, not a readiness check. For readiness use the real work path or watch `/v1/pressure` `ollama_state` and `ollama_5xx_rate_5m`. (The path is `/healthz`; `/health` is a 404.)

If the health check fails:

| Symptom | Look at |
|---|---|
| connection refused | `systemctl status helm-proxy`, `journalctl -u helm-proxy -n 50`, port clash (`ss -ltnp \| grep 18790`) |
| `/healthz` fine, chat `502` | Ollama down or wrong `OLLAMA_HOST`/`OLLAMA_PORT` (check both `helm.conf` and the service environment) |
| chat hangs | `/waiting-room` and `/v1/pressure`: queue, thermal zone, memory gates (section 4) |
| `/healthz` slow | the host is overloaded; HELM answers from memory and does no I/O for it |

### 2.1 What to watch

| Metric | Where | Look worrying when |
|---|---|---|
| pressure `state` | `/v1/pressure`, header `X-HELM-Pressure-State` | `ORANGE` or `RED` for more than a few minutes |
| `queue_depth`, `estimated_wait_ms` | `/v1/pressure` | depth above your slot cap for long |
| `ollama_5xx_rate_5m` | `/v1/pressure` | above 0.02 |
| `timeout_rate_5m` | `/v1/pressure` | above 0.02 |
| `thermal_max_c`, `thermal_state` | `/v1/pressure`, `/thermal-history` | in a zone above GREEN |
| `memfit.deferrals_total`, `defer_by_gate` | `/v1/pressure` | rising |
| `ram_pct`, swap free, PSI | `/v1/pressure` (`memstat`), `/thermal-history` | swap near zero, PSI some above 10 |
| `by_status` | `/metrics` | any 5xx growing |
| unattributed callers | `/callers` (`unattributed.pct`) | above a few percent: callers are not naming themselves |
| held requests | `/v1/lounges` | `held` that does not drain |
| `lounge_db` | `/v1/pressure` | `enabled` but writer not alive, spool growing |

Prometheus text: `GET /metrics?format=prometheus`. The body is plain `name value` lines with no `# TYPE` or `# HELP` lines (verified), for example `helm_routes_total`, `helm_tokens_prompt_total`, `helm_latency_ms_avg`, `helm_by_tier{key="LOCAL_MAIN"}`, `helm_by_status{key="200"}`, `helm_by_agent{key="..."}`, `helm_thermal_control_severity`, `helm_thermal_cpu_pct`, `helm_thermal_ram_pct`. Scrapers that require type metadata may need a relabel or a small adapter. The full series set is generated by `_metrics_prometheus` (`helm-proxy-v2.py`).

## 3. Logs and monitoring

| What | Where | Format |
|---|---|---|
| Event log | `HELM_LOG` (for example `/var/log/helm/route.jsonl`) | JSON Lines, one event per line, UTC `ts` |
| Process output | stdout and stderr (`/var/log/helm/proxy.log` in the unit) | the same JSON lines, plus Python tracebacks |
| Thermal incident captures | `HELM_THERMAL_INCIDENT_DIR`, kept 3 days | JSON bundles around a heat event |
| Ollama hang incidents | `HELM73_INCIDENT_LOG` (default `ollama-incidents.jsonl` in the directory of `HELM_LOG`) | JSONL |
| Lounge spool (while Postgres is down) | `HELM_LOUNGE_SPOOL_PATH`, mode 0600, holds bag prompts | JSONL |

```bash
tail -f /var/log/helm/route.jsonl | grep --line-buffered -v thermal_sample | python3 -c '
import sys, json
for l in sys.stdin:
    try: e = json.loads(l)
    except ValueError: continue
    print(e["ts"][11:19], e.get("event"), e.get("agent_id"), e.get("priority"), e.get("tier") or "", e.get("status") or e.get("reason") or "")'
```

Frequent noise to filter: `thermal_sample` (every second while the zone is ORANGE or RED). Rotate the log (section 7).

Events to alert on (all are in the JSONL; wire them into whatever you use):

| Event or field | Meaning | Action |
|---|---|---|
| `status` 5xx in `route` events, `tier_failed` | a tier failed | check Ollama, model files |
| `cloud_gate_refused` | a cloud tier was refused | expected on local-only installs; investigate if you expected cloud |
| `helm_conf_bad_value` (`HELM-CONF-BAD-VALUE`) | a typo in `helm.conf`; the default is in force | fix the value |
| `routes_missing` | a config file was not found | fix the path |
| `channels_config_invalid` (`HELM-CHANNELS-CONFIG`) | a `channels:` entry is wrong; the model runs on one channel | fix the entry |
| `memfit_*`, `contig_*` | memory gate decisions | see section 4 |
| `helm_memory_roster_degraded` | the memory roster is missing or too small; built-in roster in use | define `memory_roster:` |
| `helm_isolation_*` | isolation windows opened, closed, expired | confirm they match intent |
| `bag_parked`, `lounge_db_down`, `lounge_queue_dropped` | durability problems | see section 4.7 |
| `reply_write_failed` | the caller hung up before the reply | usually benign |
| `startup` / `shutdown_*` | restarts | match against your own changes |

HELM can raise alerts through an optional `alertlib` module (isolation `OFF`, contiguous-memory shortage, lounge alarms). That module is not part of this repository. If it is missing HELM falls back to the optional chat bot, and with neither it logs the failed attempt and continues, so **do not rely on built-in alerting**; alert on the log events above.

Dashboards: the optional `status/` page and `scripts/thermal_collector.py` are integrated with the reference deployment and are unsupported elsewhere. Use `/metrics?format=prometheus` and the JSONL log with your own tooling.

## 4. Troubleshooting

### 4.1 API not responding

1. `systemctl status helm-proxy`; if failed, `journalctl -u helm-proxy -n 100`.
2. A start failure that mentions `[HELM Phase2] REFUSING` is a bridge setting: `HELM_BRIDGE_BIND` set to `0.0.0.0`, or to an address that does not exist on this machine, or set without `HELM_BRIDGE_TOKEN`.
3. `Address already in use`: another process owns the port; change `PROXY_PORT` or stop the other process.
4. `EnvironmentFile` missing: systemd refuses to start the unit by design; create the file.

### 4.2 Ollama failures

| Symptom | Likely cause | Action |
|---|---|---|
| `502 ollama_unreachable` | Ollama down, or wrong host and port | `curl <ollama>/api/tags`; check `OLLAMA_HOST`/`OLLAMA_PORT` in `helm.conf` **and** the service environment |
| `404` from Ollama passed through | tier names a model you have not pulled | `ollama pull`; compare `/models` |
| calls hang then fail, resident models answer but new loads hang | Ollama scheduler wedged (the HELM-73 monitor watches for it) | check `ollama-incidents.jsonl`; restart Ollama |
| repeated cold-load failures on GB10 hardware | contiguous memory (section 4.5) | see below |

HELM's Ollama hang monitor can restart Ollama itself (`HELM73_RESTART_ENABLED`, default false since HELM-329; when true it runs `sudo -n systemctl restart ollama.service` and fails loudly without a sudoers grant). Decide deliberately whether you want that, and set `HELM73_RESTART_ENABLED=true` only if you do.

### 4.3 Requests are slow or queueing

1. `curl -s localhost:18790/waiting-room`: `inflight` per model, `waiting`.
2. `curl -s localhost:18790/v1/pressure`: is `state` above GREEN? `thermal_state`? `thermal_global_limit`?
3. `curl -s 'localhost:18790/requests-by-priority?window_s=60'`: who is occupying slots, at what priority.
4. If a batch caller is hogging, lower its priority number's importance (raise the number) in `helm-priorities.yaml`, then `/reload`.
5. If `WAITING_ROOM_CAP` is above Ollama's `OLLAMA_NUM_PARALLEL`, requests queue inside Ollama where HELM cannot order them. Make them equal.

### 4.4 Memory defer

*Symptom:* `503` with `"error": "HELM_MEMFIT_DEFER"` and `Retry-After`. Observed example body (shortened):

```json
{"error": "HELM_MEMFIT_DEFER", "error_id": "HELM-MEMFIT-DEFER", "status": "deferred",
 "model": "...", "agent_id": "demo", "priority": 4,
 "reason": "swap_low", "gate": "swap_low", "gates": ["swap_low", "psi_high"],
 "layer": "ollama", "need_gb": 16.5, "kv_gb": 2.2, "kv_source": "fallback"}
```

*Meaning:* the model is not loaded and HELM judged that loading it would not fit. The `gate` says which test failed:

| `gate` | Test | Typical remedy |
|---|---|---|
| `no_fit` | load plus reserve exceeds `MemAvailable` even after evicting idle models | free memory, use a smaller model, or lower `HELM_MEMFIT_RESERVE_GB` |
| `swap_low` | free swap below `HELM_MEMFIT_SWAP_FLOOR_GB` **and** `MemAvailable - need` below `HELM_MEMFIT_SWAP_HEADROOM_GB` | free memory or swap; on a box that runs without swap set both thresholds to match your risk |
| `psi_high` | `/proc/pressure/memory` above `HELM_MEMFIT_PSI_SOME_PCT` or `_FULL_PCT` | wait for pressure to drop |
| `relief_hold` | automatic memory relief is active and the load is at least `HELM_MEMFIT_RELIEF_LARGE_GB` | wait for the hold to end (`HELM_MEMRELIEF_HOLD_MAX_S`) |
| `layer_budget` | a pool layer's resident models plus the new one exceed its budget | raise `HELM_MEMFIT_LAYER_BUDGET_GB` or unload |

Then: `curl -s localhost:18790/v1/pressure | python3 -m json.tool | less` and read `memfit` (`defer_by_gate`, `last_decision`) and `memstat`. With the lounge feature on (default), a request on the *last* local tier of its chain is **held** and retried in order instead of failing at once; it ends in this 503 after `HELM_LOUNGE_HOLD_IMPLICIT_MAX_S` (120 s).

*Emergency off:* `HELM_MEMFIT_ENABLED=false` then `/reload` admits loads blind (v2.14 behaviour). You then rely on Ollama's own behaviour and risk an out-of-memory event.

### 4.5 Heat

`thermal_state` above GREEN lowers the box-wide limit (section 6 of CONFIGURATION). At RED the limit is 0: running jobs finish and nothing new starts except the memory roster's reserve. Requests wait for a slot with no hold timeout in 3.1 (the `503 THERMAL_HOLD` timer is switched off in the code); a waiter leaves when it gets a slot, its client disconnects (`499`), or its deadline passes (`504 HELM_DEADLINE`, default 900 s for non-memory callers, none for the memory roster). In RED with a long heat episode that means long waits: watch `queue_depth` and `thermal_state`.

- *HELM says RED but your hardware is fine:* the thresholds are those of the reference machine. Edit `HELM_PRESSURE_THERMAL_*_C`, or `HELM_PRESSURE_THERMAL_ENABLED=false`, then `/reload`.
- *HELM says UNKNOWN:* no `/sys/class/thermal/thermal_zone*/temp` is readable and the limit is 1. Disable the signal, or fix access.
- *Genuinely hot:* check cooling first. Incident bundles are in `HELM_THERMAL_INCIDENT_DIR`.

### 4.6 Isolation stuck or unexpected

`curl -s localhost:18790/isolation`: `mode`, `owner`, `run_id`, `expires_in_s`. A `TESTING` or `OFF` window ends by itself at its TTL. To end it early, use the token the activation returned:

```bash
curl -s -X POST localhost:18790/isolation/deactivate -H "Authorization: Bearer $HELM_FORCED_MODEL_TOKEN" -d '{"token":"isol-..."}'
# if the owning process is dead and the token is lost:
curl -s -X POST localhost:18790/isolation/deactivate -H "Authorization: Bearer $HELM_FORCED_MODEL_TOKEN" -d '{"stale": true}'
```

Callers refused during isolation get `503 helm_isolation_active` (or `helm_forwarding_off` under `OFF`). Both mean *wait*, not *HELM is broken*. The kill switch for the whole feature is `HELM_ISOLATION_ENABLED=false`. Detail: [HELM-ISOLATION.md](HELM-ISOLATION.md).

### 4.7 Lounge database, spool and bags

- *Postgres down:* HELM keeps serving. Rows spool to `HELM_LOUNGE_SPOOL_PATH` (capped by `HELM_LOUNGE_SPOOL_MAX_MB`, 256) and replay in order when the database returns. Past the cap, live rows are dropped and counted (`lounge_queue_dropped`); bag rows still spool. Bag endpoints answer `503 HELM_LOUNGE_DB_DOWN` only if neither Postgres nor the spool can take the row.
- *A bag is `parked`:* it exceeded `HELM_BAGS_MAX_ATTEMPTS` (restarts) or `HELM_BAGS_MAX_RETRIES` (retryable outcomes); look at the bag's `left_reason` and the `bag_parked` event.
- *Switch it all off:* `HELM_BAGS_ENABLED=false`, `HELM_LOUNGE_DB_ENABLED=false`, `/reload`. To remove the tables, see the SQL rollback in [CONFIGURATION](CONFIGURATION.md#lounges-deadlines-and-bags).

### 4.8 Config change did nothing

1. Did you call `/reload`? 2. Did you put an inline `#` comment after a value in `helm.conf`? It is part of the value. 3. Is the same key also set in the **process environment**? The environment wins. 4. For a routing change, check `/rationale?classification=...&agent=...`: an `agent_overrides` entry for that exact `agent_id` wins over the classification.

### 4.9 Cloud refused unexpectedly

`grep cloud_gate_refused /var/log/helm/route.jsonl | tail`: the `reason` field names the first failing condition (`spark_only`, `panic_gate_closed`, `embedder`, `no_agent_id`, `blocked_caller`, `never_cloud_registered`, `never_cloud_request`, `priority_not_registered`, `priority_not_p1_p2`, `no_cloud_grant`, `escape_token_not_free_tier`). The order of those checks is the order of the gate stack in [CONFIGURATION](CONFIGURATION.md#cloud-lanes-and-policy-gates).

### 4.10 Disk full

The JSONL log grows without bound (about one line per request plus gate events). If the disk fills, HELM keeps serving but cannot write the log. Rotate (section 7) and prune `HELM_THERMAL_INCIDENT_DIR` (HELM keeps 3 days itself).

## 5. Backup and restore

| What | Why | How |
|---|---|---|
| `/opt/helm/config/` (all config files) | the whole behaviour of your install | copy it; keep it in version control without secrets |
| `/etc/helm/helm-proxy.env` | secrets | back up with your secrets tooling, never in a repository |
| `helm-state.json`, `helm-isolation.json` | runtime state; losing them resets forced-model and isolation to off | optional |
| `route.jsonl` | the audit trail | per your retention policy |
| Postgres `helm` schema (`lounge_passengers`, `lounge_minutes`, `lounge_boots`) | **checked bags and lounge history; the only durable HELM data** | `pg_dump -n helm`; only if you enabled the database |

Restore: put the config back, start HELM, run the health checks. A restored Postgres makes bags resume (queued bags are re-run).

RPO and RTO targets: **Not established.** HELM holds no durable state beyond the above; everything else is in-flight requests that clients retry.

## 6. Recovery and escalation

| Situation | Action |
|---|---|
| a config edit broke routing | restore the previous file from your copy, `/reload`, check `/rationale` |
| a new feature misbehaves | use its kill switch (CONFIGURATION, section 15), `/reload` |
| a new release misbehaves | `git checkout <previous tag>`, `systemctl restart helm-proxy`; config files are compatible across 3.x |
| HELM is wedged | `systemctl restart helm-proxy` (accepting the costs in 1.3) |
| GPU must be free for a job, now | `POST /isolation/activate` with a TTL, or stop sending traffic |
| memory exhausted by loaded models | `HELM_MEMRELIEF_ENABLED` (default on) unloads idle ones; or `curl -X POST <ollama>/api/generate -d '{"model":"<name>","keep_alive":0}'` for one model |
| Postgres lost | the spool buffers; restore the database; bags resume |
| a secret leaked | rotate it, restart (secrets need a restart) |

Escalation and ownership: **Not established** for a public install; open an issue in the project's repository with the log lines around the incident (remove secrets and caller names first). The reference deployment's own on-call arrangement is not part of this repository.

## 7. Scheduled maintenance

| Task | Frequency | How |
|---|---|---|
| Log rotation | daily or by size | `logrotate` with `copytruncate` on `/var/log/helm/*.jsonl` and `proxy.log` |
| Thermal incident pruning | automatic | HELM deletes captures older than `HELM_THERMAL_INCIDENT_RETENTION_DAYS` (3) |
| Lounge row retention | automatic | the writer deletes live rows after `HELM_LOUNGE_RETENTION_DAYS` (90) and finished bags after `HELM_BAGS_RETENTION_DAYS` (30) |
| Review `cloud_gate_refused` and unattributed callers | weekly | section 2.1 |
| Re-measure model residency and sizes | when you change a model | `/models`, `ollama ps`; update `HELM_MEMFIT_KV_OVERRIDE_GB` if a model's KV estimate is wrong |
| Updates | when a release is announced | [INSTALL](INSTALL.md#10-upgrade-rollback-uninstall) section 10; read `CHANGELOG.md`; run the test suite |
| Ollama upgrades | as you do them | re-run the health checks; note that the channel and embedding behaviour documented here assumes Ollama loads embedding models with one parallel slot per process |

Optional jobs from the reference deployment, usable but unsupported elsewhere: the nightly status digest (`scripts/helm-digest.sh` plus the `deploy/systemd/helm-digest.*.in` templates; it needs the monitor package and a chat bot), the model keep-warm timer (`scripts/helm-warm.sh`, which pins an embedder resident through HELM), and the thermal chart collector (`scripts/thermal_collector.py`).

## 8. Operator quick reference

```bash
curl -s localhost:18790/healthz                                  # alive?
curl -s localhost:18790/v1/pressure | python3 -m json.tool       # how loaded?
curl -s localhost:18790/waiting-room                             # who is queued?
curl -s 'localhost:18790/rationale?classification=triage&agent=x' # where would it go?
curl -s localhost:18790/reload                                   # apply config
curl -s localhost:18790/isolation                                # reserved for a benchmark?
curl -s 'localhost:18790/callers?window_s=3600'                  # who calls?
tail -f /var/log/helm/route.jsonl | grep -v thermal_sample       # what is happening?
```

## 9. What 4.0 changes for operators

From `CHANGELOG.md` and the commit log; not re-run at 4.0 unless stated.

| Change | What to do |
|---|---|
| Database files `sql/001` to `sql/006` | Apply `002`, `003_lounge`, `005` and `006` in numeric order with `psql "$DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction -f <file>`. Files `002`, `003_lounge`, `005` and `006` start with `CREATE SCHEMA IF NOT EXISTS helm;`, so an empty database works. `001` is the SQLite monitor schema, not Postgres. `003_lounge_role.sql` runs as a Postgres superuser (no extra `-v` values) and is needed only with the lounge database. The `004_*` files are only for the optional Outbound status panel: they need the client's own `run`, `job` and `outbound_pressure` tables in the schema you pass with `-v schema=...` (and `-v ro_password=...` for the role file), so skip them otherwise. Read each file's header. `install.sh` copies the files and never runs SQL. See [INSTALL](INSTALL.md#8-optional-extras) and [CONFIGURATION](CONFIGURATION.md#lounges-deadlines-and-bags). |
| Reporting role `bi_ro` | `sql/003_lounge_role.sql` creates it as `NOLOGIN` with no credential when it is missing and leaves an existing one alone. If a reporting tool needs to log in, you `ALTER ROLE bi_ro LOGIN PASSWORD ...` yourself. |
| Telemetry scripts find the database address in one place | Order: environment `POSTGRES_URL`; else the variable named by `HELM_TELEMETRY_DSN_VAR` (default `HELM_TELEMETRY_DSN`) in the file named by `HELM_TELEMETRY_ENV_FILE` (default `/etc/helm/telemetry.env`); else a legacy `POSTGRES_URL=` line in that file. The last step prints one warning on stderr naming the two keys (never the value). If you see it, rename the key in the file. |
| `HELM_REFUSE_DIRS` | Extra directories `install.sh` and `uninstall.sh` refuse as a prefix. `sudo` drops exported variables, so write it on the sudo line: `sudo HELM_REFUSE_DIRS=/path/a:/path/b ./deploy/install.sh ...` ([INSTALL](INSTALL.md#10-upgrade-rollback-uninstall)). |
| Deprecated config names | `LOCAL` in `llm_access` and `local_only` in routes still work. Search the log for `helm_config_alias_deprecated` and change the config to `FORGE` and `spark_only`. |
| Renamed reason strings | `no_operator_approval` is now the `reason` in `cloud_gate_refused` events (stage `escape`); `operator_escape_approval` is now the `grant` in `cloud_gate_allowed` events. Both replace older names; update any dashboard filter that matched the old ones. |
| `OLLAMA_HOST` / `OLLAMA_PORT` for embeddings | Since HELM-329 the embeddings path reads them from `helm.conf` like every other call site; the environment variables no longer apply there. Set them in `helm.conf`. |
| `/isolation` | Gains `pinned_local_tokens_n`. |
| Safer defaults | Ollama restart by HELM is off unless `HELM73_RESTART_ENABLED` is true; the approval chat id has no built-in value. Both from the 4.0 CHANGELOG (HELM-329). |
