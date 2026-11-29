# HELM configuration files

The repository ships **templates only** (`*.example`). The live files are created once by
`deploy/install.sh` (copy-if-absent, never overwritten) and then edited in place by the
operator. Live files are gitignored (`config/*.yaml`, `config/*.json`, `config/*.conf`).

| Template | Live name | Env var | Read by | Purpose |
|---|---|---|---|---|
| `helm.conf.example` | `helm.conf` | `HELM_CONF` | proxy, `scripts/helm-digest.sh`, `scripts/helm-warm.sh` | bare `KEY=VALUE` tunables: ports, Ollama host, thermal zones, memfit, lounges, bags. Hot-reload with `GET /reload`. |
| `helm-routes.yaml.example` | `helm-routes.yaml` | `HELM_ROUTES` | proxy | tiers, chains, classifications, semantic model names (`helm/small` ...), channels, residency keep-alive, agent overrides |
| `helm-priorities.yaml.example` | `helm-priorities.yaml` | `HELM_PRIORITIES` | proxy, `telemetry/helm_priorities_sync.py` | agent/app -> priority P1-P7, never_cloud memory roster. On Spark it is regenerated hourly from `the census table`. |
| `helm-apps.yaml.example` | `helm-apps.yaml` | `HELM_APPS` | proxy, `telemetry/caller_registry_check.py` | registered apps and their LLM access level (local / cloud) |
| `helm-model-prices.yaml.example` | `helm-model-prices.yaml` | `HELM_MODEL_PRICES` | proxy | per-model USD prices for the cloud budget gate |
| `helm-state.json.example` | `helm-state.json` | `HELM_FORCED_MODEL_STATE` | proxy (`lib/forced_model.py`) | forced-model state, written by the proxy |
| `agent-flags.yaml.example` | `agent-flags.yaml` | `HELM_AGENT_FLAGS` | proxy | per-agent feature flags |
| `helm-fetch-routes.yaml.example` | `helm-fetch-routes.yaml` | (staged, not read by the proxy) | none yet | staged web-fetch routing table; kept as a template |

## Resolution order (from `lib/config_paths.py`)

For every file, most specific first:

1. the file's own env var (`HELM_CONF`, `HELM_ROUTES`, ...);
2. `$HELM_CONFIG_DIR/<name>` (`HELM_CONFIG_DIR` default `/srv/helm/config`);
3. LEGACY: `<old-home>/<name>`, only if (2) does not exist and (3) does. Deprecated
   (INFRA-464, "removed in the release after 2.25"); every legacy hit is logged once. Phase B of
   HELM-320 removes it.

`deploy/install.sh --config-dir DIR` sets `HELM_CONFIG_DIR` in the rendered unit, so a non-default
prefix needs no per-file variables.

## Secrets never live in a config file

`helm.conf` is parsed as bare `KEY=VALUE` and is readable by the service user. Tokens and
database URLs go in the **process environment** only, loaded by the unit from the env file
(`deploy/helm-proxy.env.example` lists the names: `HELM_PRESI_BOT_TOKEN`, `HELM_LOUNGE_PG_URL`).
Env always wins over `helm.conf` for a key present in both.

## Editing rules

- `helm.conf`: an inline `# comment` after a value becomes part of the value. Comments on their
  own line only.
- `helm-routes.yaml`: tier names starting `TEST_` are bake-off scratch and are ignored by the
  "what ships" tests (`tests/_shipped_config.py`).
- After editing any file: `curl -s 127.0.0.1:18790/reload` (every key except `HELM_LOUNGE_PG_URL`
  is hot).
