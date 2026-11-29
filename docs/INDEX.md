# HELM documentation index

This index describes release 4.0 (the `VERSION` file). Most pages were written and checked at release 3.1. The core and reference pages say so at the top, and the PRD, Developer Guide, Operations, INSTALL, CONFIGURATION and API pages list what changed for 4.0. The topic pages were not reviewed for 4.0. Release history is in [../CHANGELOG.md](../CHANGELOG.md).

## The core set

| Page | What it is |
|---|---|
| [HELM_PRD.md](HELM_PRD.md) | Product requirements: what HELM is, who uses it, features, scope, dependencies. |
| [HELM_DEVELOPER_GUIDE.md](HELM_DEVELOPER_GUIDE.md) | Run HELM from source, project layout, tests, debugging, and a section on 4.0 changes for developers. |
| [HELM_OPERATIONS.md](HELM_OPERATIONS.md) | Operations runbook: start and stop, health checks, logs, troubleshooting, backup, and what 4.0 changes for operators. |

## Reference pages

| Page | What it is |
|---|---|
| [INSTALL.md](INSTALL.md) | Install on a fresh Linux box, secrets, database files and apply order, upgrade, rollback, uninstall. |
| [CONFIGURATION.md](CONFIGURATION.md) | Every setting: `helm.conf`, routes, priorities, apps, environment variables, kill switches. |
| [API.md](API.md) | Every HTTP endpoint with request and response examples (examples are from 3.1). |
| [ARCHITECTURE.md](ARCHITECTURE.md) | How a request moves through HELM and where each decision is made. |
| [ERROR_CATALOG.md](ERROR_CATALOG.md) | Stable error ids, what they mean, how to diagnose and recover. |
| [README.md](README.md) | Overview of this documentation set and its conventions. |
| [../README.md](../README.md) | Project readme: what HELM is and a quick start. |
| [FEATURE_NOTES.md](FEATURE_NOTES.md) | Long feature notes by release, from the reference deployment. |
| [../CHANGELOG.md](../CHANGELOG.md) | Release history up to 4.0. |

## Topic pages

| Page | What it is |
|---|---|
| [HELM-FORCED-MODEL.md](HELM-FORCED-MODEL.md) | Forcing every request onto one model, and the token it needs. |
| [HELM-ISOLATION.md](HELM-ISOLATION.md) | Isolation modes (TRAFFIC, TESTING, OFF) for benchmarks and tests. |
| [HELM-RESIDENCY.md](HELM-RESIDENCY.md) | Which models stay loaded in memory and why. |

## Need | Where

| Need | Where |
|---|---|
| What HELM is | [../README.md](../README.md), then [HELM_PRD.md](HELM_PRD.md) |
| Install on a fresh box | [INSTALL.md](INSTALL.md); acceptance test `../tests/install/test_fresh_box.sh` (`make install-check`) |
| Apply the database files | [INSTALL.md](INSTALL.md) section 8, [CONFIGURATION.md](CONFIGURATION.md#lounges-deadlines-and-bags) |
| Configuration files and resolution order | [CONFIGURATION.md](CONFIGURATION.md), [../config/README.md](../config/README.md) |
| Secrets (names only) | [INSTALL.md](INSTALL.md) section 3.3, [../deploy/helm-proxy.env.example](../deploy/helm-proxy.env.example) |
| Keep it running, fix a problem | [HELM_OPERATIONS.md](HELM_OPERATIONS.md), [ERROR_CATALOG.md](ERROR_CATALOG.md) |
| Call it from an app | [API.md](API.md) |
| How it works | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Change the code, run tests | [HELM_DEVELOPER_GUIDE.md](HELM_DEVELOPER_GUIDE.md); `../Makefile` (`make test lint install-check equivalence leaks privacy`) |
| Forced model | [HELM-FORCED-MODEL.md](HELM-FORCED-MODEL.md) |
| Isolation modes | [HELM-ISOLATION.md](HELM-ISOLATION.md) |
| Residency | [HELM-RESIDENCY.md](HELM-RESIDENCY.md) |
| Extra Ollama processes | [../deploy/ollama-pools/](../deploy/ollama-pools/) |
| What changed in 4.0 | [../CHANGELOG.md](../CHANGELOG.md) |
