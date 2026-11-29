# HELM

**An admission-controlled routing proxy for local LLMs.** HELM sits between your applications and
[Ollama](https://ollama.com) and decides, for every request, *which model runs it, when, and whether it may run at all*.
Clients keep speaking the OpenAI or Ollama HTTP API; HELM adds a priority waiting room, memory and temperature
protection, semantic model names and an opt-in, gated cloud fallback.

It was built to keep one shared GPU box (a 128 GB unified-memory workstation running many agents, pipelines and
embedding jobs at once) responsive and crash-free, and it has run that box in production since mid-2026.

- Version **4.1** (4.0 was the first public release). License **Apache-2.0**.
- Python 3.12+, one runtime dependency (`pyyaml`). Linux only (reads `/proc` and `/sys`).
- Not related to Helm, the Kubernetes package manager.

## Why you might want it

Pointing many clients straight at `ollama:11434` works until it doesn't: a burst of low-value jobs queues ahead of the
interactive one, a cold load of a large model on a full box ends in an out-of-memory kill, the box runs hot, and every
client hard-codes model names that you then cannot change without a deploy. HELM puts one decision point in front of
the models:

| Capability | What it does |
|---|---|
| Task-based routing | Map a task type or a size name to a tier (a model at a context size), with per-caller overrides, fallback chains and hot reload (`/reload`). |
| Semantic model names | Clients ask for `helm/small`, `helm/large`, `helm/coder`, `helm/embed` (or names you define); you repoint them in config. Chat and embedding names live in separate spaces. |
| Priority admission | Priorities 1 to 7 order a per-model waiting room. The most important waiter runs next; a client that disconnects is dropped. |
| Heat and pressure control | Reads the SoC/GPU temperature, maps it to zones and limits box-wide in-flight work per zone; `/v1/pressure` reports the state with `Retry-After` advice. |
| Memory protection | Checks that a cold model load fits *before* it happens; defers (`503` + `Retry-After`) or holds the request instead of crashing the box; can evict idle models. |
| Cloud policy | Cloud is **off** by default. A request reaches a cloud provider only through a stack of independent grants; every refusal is logged with a reason. |
| Isolation modes | Reserve the machine for a benchmark (`TESTING`) or stop all forwarding (`OFF`), time-bounded and restart-safe. |
| Lounges, deadlines, checked bags | Hold a request that memory says "not now" instead of failing it; deadlines; durable hand-it-over-and-collect-later jobs (`/v1/bags`, needs Postgres). |
| Protocol compatibility | Accepts OpenAI (`/v1/chat/completions`, `/v1/embeddings`, `/v1/models`) and Ollama (`/api/chat`, `/api/generate`, `/api/embed`) shapes and answers in the shape the caller used. |
| Observability | One JSON log line per decision, `X-HELM-*` response headers, `/metrics` (Prometheus text), `/rationale`, `/requests-by-priority`. |

## Quick start

```sh
git clone https://github.com/Xlnte/helm-router.git helm && cd helm

# 1. Install into a user-owned prefix: no sudo, no systemd, nothing started.
deploy/install.sh --prefix "$HOME/helm" --user "$(id -un)" --log-dir "$HOME/helm/log" \
  --env-file "$HOME/helm/helm-proxy.env" --no-systemd --no-sudoers

# 2. Edit the copied config (start from the minimal examples in docs/INSTALL.md section 3).
$EDITOR "$HOME/helm/config/helm.conf" "$HOME/helm/config/helm-routes.yaml"

# 3. Run it in the foreground: paste the "Start it yourself" command install.sh printed at the end, or:
HELM_CONFIG_DIR="$HOME/helm/config" HELM_LOG="$HOME/helm/log/route.jsonl" \
  python3 "$HOME/helm/helm-proxy-v2.py"

# 4. Talk to it.
curl -s http://127.0.0.1:18790/healthz
curl -s http://127.0.0.1:18790/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"helm/small","messages":[{"role":"user","content":"Say hello."}]}'
```

`install.sh` probes Ollama on `OLLAMA_HOST:OLLAMA_PORT` (default `127.0.0.1:11434`) before it writes anything; pass
`--no-ollama-check` if Ollama runs elsewhere or comes later. It never overwrites a config file you edited, never starts
or restarts a unit, and records everything it wrote in `PREFIX/.helm-install-manifest`, which is the only list
`deploy/uninstall.sh` will delete from. Running HELM as a systemd service, secrets, the optional database tables and
upgrades are in **[docs/INSTALL.md](docs/INSTALL.md)**.

Defaults follow these two variables: state and data go under the install directory (`$HOME/helm/data`), and
incident logs, spools and audit files go beside `HELM_LOG`. Every path can still be set on its own
([docs/CONFIGURATION.md](docs/CONFIGURATION.md)).

Point your applications at `http://127.0.0.1:18790` instead of Ollama. HELM binds to loopback by default; it has no
end-user authentication, so treat the network it listens on as the trust boundary.

## Documentation

| Page | What it covers |
|---|---|
| [docs/INDEX.md](docs/INDEX.md) | Map of every page |
| [docs/INSTALL.md](docs/INSTALL.md) | Install, configure, run as a service, upgrade, uninstall |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Every setting, environment variable and kill switch |
| [docs/API.md](docs/API.md) | Every HTTP endpoint with examples |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How a request moves through HELM |
| [docs/HELM_OPERATIONS.md](docs/HELM_OPERATIONS.md) | Health checks, logs, troubleshooting |
| [docs/ERROR_CATALOG.md](docs/ERROR_CATALOG.md) | Stable error ids and recovery |
| [docs/FEATURE_NOTES.md](docs/FEATURE_NOTES.md) | Long-form notes per feature and release, from the reference deployment |
| [CHANGELOG.md](CHANGELOG.md) | Release history |

## Development

```sh
pip install -e '.[dev]'
make test            # pytest: tests/ + telemetry/tests
make install-check   # fresh-box install + uninstall-safety tests (temp prefix, no sudo)
make lint            # ruff, silent-failure rule set (report only)
make leaks           # gitleaks over the tree
```

CI (`.github/workflows/ci.yml`) runs the tests, the install tests, ruff and gitleaks on every push and pull request.

## Status and scope

HELM 4.0 is the router as it runs in production, packaged for other machines: the proxy and its libraries are the
production code; the installer, config templates and docs are new in 4.0. Some notes for a first-time reader:

- The proxy is one large file (`helm-proxy-v2.py`). Splitting it into modules is planned, not done.
- Defaults were tuned on one machine (ARM64, 128 GB unified memory, NVIDIA GPU). Thermal and memory thresholds are
  configuration; review them for your hardware (`docs/CONFIGURATION.md`).
- `telemetry/`, `status/`, `attrib/` and `helm_monitor/` are optional add-ons (Postgres ingest, a static dashboard,
  call attribution, cloud spend metering). The proxy runs without them.
- Also from the reference deployment: `ops/` is a chat-bot command handler, `sql/` holds optional Postgres DDL,
  `scripts/` holds operator helpers, and `deploy/ollama-pools/` has example extra Ollama instances.
- `module.yaml` is the reference deployment's registry entry, not a package manifest.
- The config examples and docs use the reference deployment's names; [docs/README.md](docs/README.md) has a short
  glossary.
- Comments and docs cite internal ticket ids (`HELM-123`) from the project's tracker; they are kept as change history.

## Contributing and security

Issues and pull requests are welcome at <https://github.com/Xlnte/helm-router>. Report security problems privately as described in
[SECURITY.md](SECURITY.md).

## License

Copyright 2026 The HELM Authors. Licensed under the Apache License, Version 2.0; see [LICENSE](LICENSE) and
[NOTICE](NOTICE).
