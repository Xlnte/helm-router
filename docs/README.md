# HELM documentation

HELM is a proxy that sits in front of Ollama (and, if you allow it, cloud model providers). Applications send it requests that say what kind of work they want done and who is asking. HELM decides which model serves the request, when it may run, and whether it may leave the machine. It orders work by priority, protects the machine from overheating and running out of memory, and writes one log line for every decision.

This is the index for the documentation of release 4.0. Most pages were written and checked at 3.1 and have a short note at the top (or a 4.0 section) saying what changed since; see [INDEX.md](INDEX.md) for one line per page.

## Start here

| If you want to | Read |
|---|---|
| understand what HELM is for and when you would use it | [HELM_PRD.md](HELM_PRD.md) (sections 1 and 3) and the diagram below |
| install it and make a first request | [INSTALL.md](INSTALL.md) |
| change what model serves what, or tune the gates | [CONFIGURATION.md](CONFIGURATION.md) |
| call it from code | [API.md](API.md) |
| run it day to day, or fix it when it is slow or refusing | [HELM_OPERATIONS.md](HELM_OPERATIONS.md) |
| change the code or the tests | [HELM_DEVELOPER_GUIDE.md](HELM_DEVELOPER_GUIDE.md) |
| know how a request flows and why | [ARCHITECTURE.md](ARCHITECTURE.md) |

## The documents

| Document | Audience | Contents |
|---|---|---|
| [INSTALL.md](INSTALL.md) | whoever installs it | prerequisites, manual install, a minimal working config, systemd unit, first request, troubleshooting the first run |
| [CONFIGURATION.md](CONFIGURATION.md) | operators | every config file, tiers, classifications, semantic names, priorities, waiting room, thermal gate, memory gates, lounges and bags, isolation modes, cloud lanes and policy gates, network bindings, channels, every environment variable, every kill switch |
| [API.md](API.md) | application developers | every endpoint with request and response examples, headers, error table, client rules |
| [ARCHITECTURE.md](ARCHITECTURE.md) | everyone | the request path with a Mermaid diagram, admission control, cloud policy, threads |
| [HELM_PRD.md](HELM_PRD.md) | owners, evaluators | identity, users, features, scope, constraints, dependencies, open questions |
| [HELM_DEVELOPER_GUIDE.md](HELM_DEVELOPER_GUIDE.md) | contributors | run from source against a stub Ollama, project map, how the tests work, how to add a gate, versioning |
| [HELM_OPERATIONS.md](HELM_OPERATIONS.md) | operators | start and stop, health checks, logs and what to alert on, troubleshooting by symptom, backup, recovery, maintenance |

### Reference documents from the reference deployment

These pages were written inside the deployment where HELM was built. They are accurate about behaviour but contain that deployment's paths, user names and ticket references, which do not apply to your machine. Read them for the behaviour, ignore the paths.

| Document | Subject |
|---|---|
| [HELM-ISOLATION.md](HELM-ISOLATION.md) | the `TRAFFIC` / `TESTING` / `OFF` isolation modes in depth, the exempt roster, the bypass gap |
| [HELM-FORCED-MODEL.md](HELM-FORCED-MODEL.md) | forcing flagged callers through one model |
| [HELM-RESIDENCY.md](HELM-RESIDENCY.md) | model residency policy and the keep-alive tiers |
| [ERROR_CATALOG.md](ERROR_CATALOG.md) | error ids, bodies and operator actions for the lounge, bag and channel features |

## HELM in one picture

```mermaid
flowchart LR
    A1[Interactive app<br/>priority 3] --> H
    A2[Batch job<br/>priority 6] --> H
    A3[Memory or retrieval service<br/>embeddings, never cloud] --> H
    subgraph H[HELM :18790]
        direction TB
        I[Identity, priority,<br/>semantic name helm/small] --> R[Classification and tier chain]
        R --> G[Gates: isolation, heat,<br/>per-model slots, memory fit]
        G --> D[Dispatch with fallback]
    end
    D --> O[(Ollama and pools)]
    D -.->|only if every gate allows| C[(Cloud provider)]
    H --> L[(JSONL decision log)]
```

## What HELM is not

It does not stream, it has no user accounts or TLS, it runs as one process on one machine, and it is Linux only. See [HELM_PRD.md](HELM_PRD.md#42-out-of-scope-by-design-from-the-code-and-docs).

## Conventions in these documents

- **Evidence.** Statements are checked against the 3.1 source (4.0 additions come from the CHANGELOG and commit log and are marked) and cite a file or function. Where something could not be checked, the text says *not exercised*, *not established* or *unverified*.
- **How the examples were produced.** Responses shown in [API.md](API.md) came from a real run of this release against a stub Ollama server, not from memory.
- **Line numbers** refer to `helm-proxy-v2.py` at release 3.1, were not re-checked at 4.0, and will drift. Function names are the stable handle.
- **Placeholders.** `/opt/helm` (code), `/opt/helm/config`, `/etc/helm/helm-proxy.env`, `/var/log/helm`, and the service user `helm` are suggested defaults for your machine, not requirements.
- **Hardware.** HELM was tuned on a single 128 GB unified-memory NVIDIA GB10 machine. The temperature and contiguous-memory numbers belong to that machine. On other hardware measure and retune, or switch the gate off (see [CONFIGURATION.md](CONFIGURATION.md#6-waiting-room-and-thermal-gate)).

## Names you will meet

The code, config examples and reference pages use the reference deployment's vocabulary. What the names mean:

| Name | Meaning |
|---|---|
| `PRESI`, `HELM_PRESI_BOT_TOKEN`, `HELM_PRESIDENT_TG_CHAT_ID` | the operator's Telegram chat bot, used for cloud-call approvals and alerts. Unset = no approvals asked (cloud stays closed) and no chat alerts. |
| census | the reference deployment's application registry; `cloud_policy` and caller grants were read from it. HELM runs without it. |
| `FORGE` | the local path: requests served by Ollama on this machine. |
| `spark_only`, `USE_SPARK_LLMS_ONLY`, `/healthz` field `spark_only_mode` | local-only mode: refuse every cloud lane. "Spark" is the reference machine. |
| VP-class | the deployment's advisory agents, one set of callers with their own priority. |
| `HELM-123` | a ticket in HELM's own tracker, kept as change history. Other prefixes (`INFRA-`, `MEMSYS2-`, `EMVR-` and similar) are neighbouring trackers in the same deployment. |
| `<old-home>`, `<helm-host>`, `<secrets-dir>`, `<service-user>`, `<operator>` | values from the reference deployment, removed for publication. Read them as "your equivalent". |

## Status of the packaging

`deploy/install.sh`, the `deploy/systemd/*.in` unit templates and the `config/*.example` templates are new in release 4.0. These documents describe that layout (release 4.0), with a manual path for a plain 3.1 checkout ([INSTALL.md](INSTALL.md#9-manual-install-no-installer)). The config templates are the reference deployment's files and name models you will not have: start from the minimal files in INSTALL.
